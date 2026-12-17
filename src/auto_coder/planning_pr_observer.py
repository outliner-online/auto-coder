"""Bounded observation handoff for registered specification-repository PRs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, cast

from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .workflow_pr_binding import WorkflowPrBinding


@dataclass(frozen=True)
class PlanningPrObservation:
    binding_id: str
    role: str
    implementation_repository: str
    repository: str
    pr_number: int
    head_sha: str
    head_repository: str
    head_ref: str
    base_repository: str
    base_branch: str
    state: str
    merged: bool
    reviews: tuple[dict[str, object], ...]
    checks: tuple[dict[str, object], ...]
    revision: str
    delivery_id: str = ""
    conversation: tuple[dict[str, object], ...] = ()


class PlanningPrObservationStore:
    """Durably retain current observations until their role consumer acknowledges."""

    def __init__(self, repository: str, path: Optional[Path] = None) -> None:
        digest = hashlib.sha256(repository.casefold().encode()).hexdigest()
        self.path = path or Path.home() / ".auto-coder" / "repositories" / digest / "planning_pr_observations.json"
        self._lock_path = lock_path(repository, self.path, "planning-pr-observation-store")
        ensure_lock_directory(self._lock_path)

    def _read(self) -> dict[str, object]:
        if not self.path.exists():
            return {"observations": {}, "acknowledgements": {}}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("observations"), dict) or not isinstance(value.get("acknowledgements", {}), dict):
            raise ValueError("invalid planning PR observation store")
        value.setdefault("acknowledgements", {})
        return value

    def put(self, observation: PlanningPrObservation) -> Optional[PlanningPrObservation]:
        """Retain and return an occurrence, or none when already acknowledged."""
        with file_lock(self._lock_path):
            value = self._read()
            observations = value["observations"]
            acknowledgements = value["acknowledgements"]
            assert isinstance(observations, dict)
            assert isinstance(acknowledgements, dict)
            acknowledged = acknowledgements.get(observation.binding_id)
            acknowledged_revision = acknowledged.get("revision") if isinstance(acknowledged, dict) else acknowledged
            if acknowledged_revision == observation.revision:
                return None
            current = observations.get(observation.binding_id)
            if isinstance(current, dict) and current.get("revision") == observation.revision:
                if not current.get("delivery_id"):
                    current["delivery_id"] = uuid.uuid4().hex
                    self._write(value)
                return self._observation(current)
            # An acknowledgement fences only an uninterrupted occurrence of
            # that revision. Once another authoritative revision is observed,
            # a later return is a new state transition which must be offered
            # for reevaluation rather than mistaken for duplicate delivery.
            acknowledgements.pop(observation.binding_id, None)
            retained = PlanningPrObservation(
                **{
                    **asdict(observation),
                    "delivery_id": observation.delivery_id or uuid.uuid4().hex,
                }
            )
            observations[observation.binding_id] = asdict(retained)
            self._write(value)
            return retained

    def _write(self, value: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temporary, self.path)

    def pending(self) -> tuple[PlanningPrObservation, ...]:
        with file_lock(self._lock_path):
            observations = self._read()["observations"]
            assert isinstance(observations, dict)
            return tuple(self._observation(raw) for raw in observations.values() if isinstance(raw, dict))

    @staticmethod
    def _observation(raw: dict[str, object]) -> PlanningPrObservation:
        return PlanningPrObservation(
            binding_id=cast(str, raw["binding_id"]),
            role=cast(str, raw["role"]),
            implementation_repository=cast(str, raw["implementation_repository"]),
            repository=cast(str, raw["repository"]),
            pr_number=cast(int, raw["pr_number"]),
            head_sha=cast(str, raw["head_sha"]),
            head_repository=cast(str, raw["head_repository"]),
            head_ref=cast(str, raw["head_ref"]),
            base_repository=cast(str, raw["base_repository"]),
            base_branch=cast(str, raw["base_branch"]),
            state=cast(str, raw["state"]),
            merged=cast(bool, raw["merged"]),
            reviews=tuple(cast(Iterable[dict[str, object]], raw.get("reviews", ()))),
            checks=tuple(cast(Iterable[dict[str, object]], raw.get("checks", ()))),
            revision=cast(str, raw["revision"]),
            delivery_id=cast(str, raw.get("delivery_id", "")),
            conversation=tuple(cast(Iterable[dict[str, object]], raw.get("conversation", ()))),
        )

    def acknowledge(self, binding_id: str, revision: str, delivery_id: str) -> bool:
        with file_lock(self._lock_path):
            value = self._read()
            observations = value["observations"]
            acknowledgements = value["acknowledgements"]
            assert isinstance(observations, dict)
            assert isinstance(acknowledgements, dict)
            current = observations.get(binding_id)
            if not isinstance(current, dict) or current.get("revision") != revision or not delivery_id or current.get("delivery_id") != delivery_id:
                return False
            del observations[binding_id]
            acknowledgements[binding_id] = {"revision": revision, "delivery_id": delivery_id}
            self._write(value)
            return True


class PlanningPrRoleHandoffStore(PlanningPrObservationStore):
    """Durable role-consumer inbox, separate from producer retry staging."""

    def __init__(self, repository: str, path: Optional[Path] = None) -> None:
        digest = hashlib.sha256(repository.casefold().encode()).hexdigest()
        super().__init__(
            repository,
            path or Path.home() / ".auto-coder" / "repositories" / digest / "planning_pr_role_handoffs.json",
        )

    def accept(self, observation: PlanningPrObservation) -> bool:
        """Confirm durable role delivery, including idempotent redelivery."""
        if observation.role not in {"specification", "cancellation_cleanup"}:
            raise ValueError("unsupported planning PR role")
        self.put(observation)
        return True

    def pending_for_role(self, role: str) -> tuple[PlanningPrObservation, ...]:
        return tuple(observation for observation in self.pending() if observation.role == role)


class PlanningPrRoleConsumer:
    """Production role consumer backed by the durable handoff inbox."""

    def __init__(self, store: PlanningPrRoleHandoffStore) -> None:
        self.store = store
        self._queues: dict[str, asyncio.Queue[PlanningPrObservation]] = {
            "specification": asyncio.Queue(),
            "cancellation_cleanup": asyncio.Queue(),
        }
        self._current: dict[tuple[str, str], PlanningPrObservation] = {}
        self._offered: set[tuple[str, str]] = set()

    def refresh(self, authoritative: tuple[PlanningPrObservation, ...], *, binding_id: str | None = None) -> None:
        """Offer only revisions authoritatively refreshed in the current pass."""
        if binding_id is not None and any(item.binding_id != binding_id for item in authoritative):
            raise ValueError("Targeted refresh includes a different planning PR")
        if not authoritative and binding_id is None:
            self._withdraw_offers()
            return
        try:
            durable = {(item.binding_id, item.revision): item for item in self.store.pending()}
        except Exception:
            # A failed inbox read cannot leave an offer from an earlier pass
            # represented as current. The durable file itself is untouched.
            self._withdraw_offers()
            raise
        pending = tuple(durable[(item.binding_id, item.revision)] for item in authoritative if (item.binding_id, item.revision) in durable)
        current_identities = {(item.role, item.binding_id) for item in pending}
        for identity in tuple(self._current):
            if (binding_id is None or identity[1] == binding_id) and identity not in current_identities:
                self._withdraw_identity(identity)
        for observation in pending:
            identity = (observation.role, observation.binding_id)
            self._current[identity] = observation
            offered = (observation.binding_id, observation.delivery_id)
            if offered not in self._offered:
                self._offered.add(offered)
                self._queues[observation.role].put_nowait(observation)

    def _withdraw_identity(self, identity: tuple[str, str]) -> None:
        """Withdraw one unavailable binding without disturbing other role work."""
        role, binding_id = identity
        self._current.pop(identity, None)
        queue = self._queues[role]
        retained: list[PlanningPrObservation] = []
        while not queue.empty():
            observation = queue.get_nowait()
            if observation.binding_id == binding_id:
                self._offered.discard((observation.binding_id, observation.delivery_id))
            else:
                retained.append(observation)
        for observation in retained:
            queue.put_nowait(observation)

        # The role stage may already have consumed this occurrence without
        # acknowledging it, leaving no queue entry to remove. Clear that offer
        # too so the durable occurrence is queued again after a successful read.
        self._offered = {offered for offered in self._offered if offered[0] != binding_id}

    def _withdraw_offers(self) -> None:
        self._current.clear()
        self._offered.clear()
        for queue in self._queues.values():
            while not queue.empty():
                queue.get_nowait()

    def current(self, role: str) -> tuple[PlanningPrObservation, ...]:
        if role not in self._queues:
            raise ValueError("unsupported planning PR role")
        return tuple(item for (item_role, _), item in self._current.items() if item_role == role)

    async def receive(self, role: str) -> PlanningPrObservation:
        """Return only a revision that remains current in the durable inbox."""
        if role not in self._queues:
            raise ValueError("unsupported planning PR role")
        while True:
            observation = await self._queues[role].get()
            current = self._current.get((role, observation.binding_id))
            if current is not None and current.revision == observation.revision and current.delivery_id == observation.delivery_id:
                return observation
            self._offered.discard((observation.binding_id, observation.delivery_id))

    def acknowledge(self, observation: PlanningPrObservation) -> bool:
        """Acknowledge only the exact revision accepted by the role stage."""
        acknowledged = self.store.acknowledge(observation.binding_id, observation.revision, observation.delivery_id)
        self._offered.discard((observation.binding_id, observation.delivery_id))
        if acknowledged:
            self._current.pop((observation.role, observation.binding_id), None)
        return acknowledged


class PlanningPrObserver:
    """Read exact registered PR identities and hand snapshots to role consumers."""

    def __init__(
        self,
        github: Any,
        store: PlanningPrObservationStore,
        consumer: Optional[Callable[[PlanningPrObservation], bool]] = None,
    ) -> None:
        self.github = github
        self.store = store
        self.consumer = consumer

    @staticmethod
    def _snapshot(binding: WorkflowPrBinding, payload: dict[str, Any], reviews: list[dict[str, Any]], checks_raw: list[dict[str, Any]], conversation: tuple[dict[str, object], ...]) -> PlanningPrObservation:
        head = payload.get("head")
        base = payload.get("base")
        if not isinstance(head, dict) or not isinstance(base, dict):
            raise RuntimeError("GitHub returned incomplete planning PR identity")
        head_repo, base_repo = head.get("repo"), base.get("repo")
        values = (head.get("sha"), head.get("ref"), base.get("ref"), payload.get("state"))
        if not all(isinstance(value, str) and value for value in values) or not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
            raise RuntimeError("GitHub returned incomplete planning PR identity")
        if head_repo.get("full_name") != binding.head_repository or head.get("ref") != binding.head_ref or base_repo.get("full_name") != binding.repository or base.get("ref") != binding.target_branch:
            raise RuntimeError("registered planning PR identity contradicts GitHub")
        checks = tuple(checks_raw)
        revision_payload = {
            "head": head.get("sha"),
            "state": payload.get("state"),
            "merged": payload.get("merged") is True,
            "reviews": reviews,
            "checks": checks,
        }
        if conversation:
            revision_payload["conversation"] = conversation
        revision = hashlib.sha256(json.dumps(revision_payload, sort_keys=True, default=str).encode()).hexdigest()
        return PlanningPrObservation(
            binding.binding_id,
            binding.purpose,
            binding.implementation_repository,
            binding.repository,
            int(binding.pr_number or 0),
            str(head["sha"]),
            str(head_repo["full_name"]),
            str(head["ref"]),
            str(base_repo["full_name"]),
            str(base["ref"]),
            str(payload["state"]),
            payload.get("merged") is True,
            tuple(reviews),
            checks,
            revision,
            conversation=conversation,
        )

    def observe(self, binding: WorkflowPrBinding) -> PlanningPrObservation:
        if binding.pr_number is None:
            raise ValueError("confirmed planning binding has no PR number")
        payload = self.github.get_pull_request_metadata_strict(binding.repository, binding.pr_number)
        reviews = self.github.get_pr_reviews_strict(binding.repository, binding.pr_number, require_complete=True)
        head = payload.get("head") if isinstance(payload, dict) else None
        head_sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(head_sha, str) or not head_sha:
            raise RuntimeError("GitHub returned incomplete planning PR head")
        checks = self.github.get_check_runs_for_ref_strict(binding.repository, head_sha)
        conversation = tuple(self.github.get_pr_comments_strict(binding.repository, binding.pr_number)) if binding.purpose == "specification" else ()
        confirmed_payload = self.github.get_pull_request_metadata_strict(binding.repository, binding.pr_number)
        if self._authoritative_identity(payload) != self._authoritative_identity(confirmed_payload):
            raise RuntimeError("planning PR changed while its observation was being assembled")
        observation = self._snapshot(binding, payload, reviews, checks, conversation)
        pending = self.store.put(observation)
        if pending is not None and self.consumer is not None and self.consumer(pending):
            self.store.acknowledge(pending.binding_id, pending.revision, pending.delivery_id)
        return pending or observation

    @staticmethod
    def _authoritative_identity(payload: dict[str, Any]) -> tuple[object, ...]:
        """Identify every live PR field represented as current in a snapshot."""
        head = payload.get("head") if isinstance(payload, dict) else None
        base = payload.get("base") if isinstance(payload, dict) else None
        head_repository = head.get("repo") if isinstance(head, dict) else None
        base_repository = base.get("repo") if isinstance(base, dict) else None
        return (
            head.get("sha") if isinstance(head, dict) else None,
            head.get("ref") if isinstance(head, dict) else None,
            head_repository.get("full_name") if isinstance(head_repository, dict) else None,
            base.get("ref") if isinstance(base, dict) else None,
            base_repository.get("full_name") if isinstance(base_repository, dict) else None,
            payload.get("state") if isinstance(payload, dict) else None,
            payload.get("merged") is True if isinstance(payload, dict) else None,
        )
