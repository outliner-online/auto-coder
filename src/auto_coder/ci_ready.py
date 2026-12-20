"""Delivery-only view of positive, exact-head worker CI decisions."""

from __future__ import annotations

import os
from dataclasses import dataclass


def ci_ready_enabled() -> bool:
    """A worker must explicitly opt in, independently of any subscriptions."""
    return os.environ.get("AUTO_CODER_CI_READY_ENABLED") == "1"


class ReadyUnavailable(RuntimeError):
    """The caller cannot establish continuity and must retain its cursor."""


@dataclass(frozen=True)
class ReadyEvent:
    sequence: int
    event_id: str
    occurred_at: str
    repository: str
    pr_number: int
    head_sha: str


@dataclass(frozen=True)
class ReadyPage:
    source_id: str
    watermark: int
    events: tuple[ReadyEvent, ...]
