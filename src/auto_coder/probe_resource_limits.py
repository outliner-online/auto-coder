"""Verified aggregate limits for one already-owned, isolated Python probe."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from .probe_input_runtime import InputReceipt, InputsUnavailable, NetworkReceipt, ProbeInputs
from .probe_process_owner import OwnershipReceipt, OwnershipUnavailable, PreparedOwnedProbe
from .probe_process_owner import ProbeExecution as OwnedExecution
from .probe_process_owner import _ProbeGroup, _valid_budget, prepare_owned_probe
from .verification_probes import MAX_PROBE_OUTPUT_BYTES


class LimitsUnavailable(InputsUnavailable):
    """This invocation lacks a verified, finite execution profile."""


@dataclass(frozen=True)
class ProbeLimits:
    memory_bytes: int
    swap_bytes: int
    pids: int
    timeout_seconds: float
    max_output_bytes: int = MAX_PROBE_OUTPUT_BYTES


@dataclass(frozen=True)
class LimitReceipt:
    ownership: OwnershipReceipt
    configured: ProbeLimits
    effective: ProbeLimits
    profile: str = "aggregate-memory-pids-v1"


@dataclass(frozen=True)
class LimitEvents:
    """Deltas of the invocation's kernel event counters."""

    memory_max: int
    memory_oom: int
    memory_oom_kill: int
    swap_max: int
    swap_fail: int
    pids_max: int

    @property
    def denied(self) -> bool:
        # A successful memory reclaim can increment "max" without a denial.
        return bool(self.memory_oom or self.memory_oom_kill or self.swap_max or self.swap_fail or self.pids_max)

    def since(self, baseline: LimitEvents) -> LimitEvents:
        original = asdict(baseline)
        changes = {key: value - original[key] for key, value in asdict(self).items()}
        if min(changes.values()) < 0:
            raise LimitsUnavailable("probe event counters moved backwards")
        return LimitEvents(**changes)


@dataclass(frozen=True)
class ProbeExecution(OwnedExecution):
    limits: LimitReceipt
    events: LimitEvents | None
    limits_verified: bool

    @property
    def usable(self) -> bool:
        return super().usable and self.limits_verified and self.events is not None and not self.events.denied


def _validate(profile: ProbeLimits) -> None:
    if type(profile) is not ProbeLimits:
        raise LimitsUnavailable("an operator-supplied resource profile is required")
    for value, lower in ((profile.memory_bytes, 1), (profile.swap_bytes, 0), (profile.pids, 1)):
        if type(value) is not int or not lower <= value < 2**63:
            raise LimitsUnavailable("invalid finite memory, swap or process limit")
    if not _valid_budget(profile.timeout_seconds, profile.max_output_bytes):
        raise LimitsUnavailable("invalid finite elapsed or output limit")


def _number(text: str) -> int:
    if not re.fullmatch(r"[0-9]{1,20}", text):
        raise LimitsUnavailable("missing or non-numeric kernel limit evidence")
    return int(text)


def _counters(group: _ProbeGroup, name: str) -> dict[str, int]:
    result: dict[str, int] = {}
    for line in group.read(name).splitlines():
        key, value = line.split()
        if key in result:
            raise LimitsUnavailable("duplicate probe limit counter")
        result[key] = _number(value)
    return result


def _events(group: _ProbeGroup) -> LimitEvents:
    try:
        memory = _counters(group, "memory.events")
        swap = _counters(group, "memory.swap.events")
        pids = _counters(group, "pids.events")
        return LimitEvents(memory["max"], memory["oom"], memory["oom_kill"], swap["max"], swap["fail"], pids["max"])
    except (OSError, KeyError, ValueError) as exc:
        raise LimitsUnavailable("cannot establish kernel limit events") from exc


def _readback(group: _ProbeGroup, expected: ProbeLimits) -> ProbeLimits:
    try:
        memory, swap, pids = (_number(group.read(control).strip()) for control in ("memory.max", "memory.swap.max", "pids.max"))
    except (OSError, ValueError) as exc:
        raise LimitsUnavailable("cannot verify aggregate kernel limits") from exc
    effective = replace(expected, memory_bytes=memory, swap_bytes=swap, pids=pids)
    if effective != expected:
        raise LimitsUnavailable("effective limits differ from the declared finite profile")
    return effective


class PreparedLimitedProbe:
    """Bind a limit receipt to the same launch and single-use release fence."""

    def __init__(self, owned: PreparedOwnedProbe, group: _ProbeGroup, configured: ProbeLimits, original: ProbeLimits, baseline: LimitEvents):
        self._owned = owned
        self._group = group
        self._original = original
        self._configured = configured
        self._baseline = baseline
        self._limits = self._verify_controls()

    @property
    def receipt(self) -> InputReceipt:
        return self._owned.receipt

    @property
    def network(self) -> NetworkReceipt:
        return self._owned.network

    @property
    def ownership(self) -> OwnershipReceipt:
        return self._owned.ownership

    @property
    def limits(self) -> LimitReceipt:
        return self._limits

    def _verify_controls(self) -> LimitReceipt:
        _validate(self._original)
        if self._group.identity != self.ownership.group_id or self._original != self._configured:
            raise LimitsUnavailable("owned group or configured profile changed")
        return LimitReceipt(self.ownership, replace(self._configured), _readback(self._group, self._configured))

    def execute(
        self,
        expected: InputReceipt,
        network: NetworkReceipt,
        ownership: OwnershipReceipt,
        limits: LimitReceipt,
        *,
        cancel: threading.Event | None = None,
        before_release: Callable[[], None] | None = None,
    ) -> ProbeExecution:
        def check() -> None:
            if limits != self._limits or limits != self._verify_controls() or _events(self._group).since(self._baseline).denied:
                raise LimitsUnavailable("limit readiness no longer matches this prepared probe")

        def authorize() -> None:
            check()
            if before_release is not None:
                before_release()
                # A controller's final admission callback may need external
                # reads. Recheck the actual controls after it returns.
                check()

        execution = self._owned.execute(expected, network, ownership, timeout_seconds=self._configured.timeout_seconds, max_output_bytes=self._configured.max_output_bytes, cancel=cancel, before_release=authorize)
        events = None
        verified = False
        try:
            events = _events(self._group).since(self._baseline)
            verified = self._verify_controls() == self._limits
        except LimitsUnavailable:
            # Preserve real start, exit and settlement facts independently.
            pass
        return ProbeExecution(**asdict(execution), limits=self._limits, events=events, limits_verified=verified)


@contextmanager
def prepare_limited_probe(inputs: ProbeInputs, *, repository: Path, runtime: Path, delegation: Path, limits: ProbeLimits) -> Iterator[PreparedLimitedProbe]:
    """Install on the owner's handle before even the trusted trampoline joins."""
    _validate(limits)
    configured = replace(limits)
    installed: tuple[_ProbeGroup, LimitEvents] | None = None

    def install(group: _ProbeGroup) -> None:
        nonlocal installed
        try:
            group.write("memory.max", str(configured.memory_bytes))
            group.write("memory.swap.max", str(configured.swap_bytes))
            group.write("pids.max", str(configured.pids))
        except (OSError, OwnershipUnavailable) as exc:
            raise LimitsUnavailable("cannot install delegated aggregate limits") from exc
        _readback(group, configured)
        installed = group, _events(group)

    with prepare_owned_probe(inputs, repository=repository, runtime=runtime, delegation=delegation, configure=install) as owned:
        if installed is None:
            raise LimitsUnavailable("missing owned control installation")
        controls, baseline = installed
        yield PreparedLimitedProbe(owned, controls, configured, limits, baseline)
