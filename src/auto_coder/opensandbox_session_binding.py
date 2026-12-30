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


@dataclass(frozen=True)
class RepairSource:
    publication: SessionPublication
    head: str
    successor_tree: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.head, str) or not re.fullmatch("[0-9a-f]{40}", self.head) or self.head == self.publication.source:
            raise ValueError("Invalid OpenSandbox repair revision")
        if self.head == self.publication.head:
            if self.successor_tree != "":
                raise ValueError("Unexpected successor on the original publication")
        elif not isinstance(self.successor_tree, str) or not re.fullmatch("[0-9a-f]{40}", self.successor_tree):
            raise ValueError("Missing OpenSandbox successor tree")


@dataclass(frozen=True)
class RepairPublication:
    repository: str
    pr: int
    ref: str
    job: str
    incarnation: str
    admitted_head: str
    resulting_head: str

    @classmethod
    def parse(cls, value: object) -> RepairPublication:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid repair publication identity")
        result = cls(**value)
        if type(result.pr) is not int or result.pr < 1 or result.admitted_head == result.resulting_head:
            raise ValueError("Invalid repair publication target")
        for field, pattern in (
            (result.repository, r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+"),
            (result.ref, r"issue-[1-9][0-9]*-attempt-(?:0|[1-9][0-9]{0,8})"),
            (result.job, r"[0-9a-f]{64}"),
            (result.incarnation, r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
            (result.admitted_head, r"[0-9a-f]{40}"),
            (result.resulting_head, r"[0-9a-f]{40}"),
        ):
            if not isinstance(field, str) or not re.fullmatch(pattern, field):
                raise ValueError("Invalid repair publication field")
        return result
