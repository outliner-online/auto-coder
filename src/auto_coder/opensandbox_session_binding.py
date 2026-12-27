"""Exact opaque OpenSandbox publication identity shared across the broker socket."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SessionPublication:
    repository: str
    issue: int
    job: str
    incarnation: str
    source: str
    pr: int
    ref: str
    head: str

    @classmethod
    def parse(cls, value: object) -> SessionPublication:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid OpenSandbox publication identity")
        result = cls(**value)
        if any(type(number) is not int or number < 1 for number in (result.issue, result.pr)):
            raise ValueError("Invalid OpenSandbox Issue or PR number")
        for field, pattern in (
            (result.repository, r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+"),
            (result.job, r"[0-9a-f]{64}"),
            (result.incarnation, r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
            (result.source, r"[0-9a-f]{40}"),
            (result.head, r"[0-9a-f]{40}"),
            (result.ref, rf"issue-{result.issue}-attempt-(?:0|[1-9][0-9]{{0,8}})"),
        ):
            if not isinstance(field, str) or not re.fullmatch(pattern, field):
                raise ValueError("Invalid OpenSandbox publication identity field")
        if result.head == result.source:
            raise ValueError("OpenSandbox publication must change the source head")
        return result
