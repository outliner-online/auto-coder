"""Exact opaque OpenSandbox publication identity shared across the broker socket."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .llm_backend_config import OPENSANDBOX_PROVIDER

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord

from typing import TypeGuard


def valid_issue_work_branch(branch: object, issue: int | None = None) -> TypeGuard[str]:
    """Accept existing numbered attempts and generated ordinary retry IDs."""
    number = r"[1-9][0-9]*" if issue is None else str(issue)
    return isinstance(branch, str) and re.fullmatch(rf"issue-{number}-attempt-(?:0|[1-9][0-9]{{0,8}}|[0-9a-f]{{32}})", branch) is not None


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
        ):
            if not isinstance(field, str) or not re.fullmatch(pattern, field):
                raise ValueError("Invalid OpenSandbox publication identity field")
        if not valid_issue_work_branch(result.ref, result.issue):
            raise ValueError("Invalid OpenSandbox publication work branch")
        if result.head == result.source:
            raise ValueError("OpenSandbox publication must change the source head")
        return result


@dataclass(frozen=True)
class RepairSource:
    publication: SessionPublication
    head: str
    successor_tree: str = ""
    history: tuple[RepairPublication, ...] = ()
    followup_job: str = ""

    @property
    def parent(self) -> str:
        return self.history[-1].resulting_head if self.history else self.publication.head

    @staticmethod
    def validate_head(publication: SessionPublication, head: str, history: tuple[RepairPublication, ...]) -> None:
        if not isinstance(head, str) or not re.fullmatch("[0-9a-f]{40}", head) or head == publication.source:
            raise ValueError("Invalid OpenSandbox repair revision")
        if history and head != history[-1].resulting_head and (head == publication.head or any(head in (item.admitted_head, item.resulting_head) for item in history)):
            raise ValueError("Obsolete OpenSandbox repair revision")

    def __post_init__(self) -> None:
        self.validate_head(self.publication, self.head, self.history)
        latest = self.history[-1] if self.history else None
        if self.followup_job:
            if latest is None or (self.followup_job, self.head) != (latest.job, latest.resulting_head):
                raise ValueError("OpenSandbox follow-up does not match the latest retained repair and head")
        if self.head == self.parent:
            if self.successor_tree != "":
                raise ValueError("Unexpected successor on the published revision")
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
    def parse(cls, value: object, *, allow_no_change: bool = False) -> RepairPublication:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise ValueError("Invalid repair publication identity")
        result = cls(**value)
        if not valid_issue_work_branch(result.ref) or type(result.pr) is not int or result.pr < 1 or (result.no_change and not allow_no_change):
            raise ValueError("Invalid repair publication target")
        for field, pattern in (
            (result.repository, r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+"),
            (result.job, r"[0-9a-f]{64}"),
            (result.incarnation, r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
            (result.admitted_head, r"[0-9a-f]{40}"),
            (result.resulting_head, r"[0-9a-f]{40}"),
        ):
            if not isinstance(field, str) or not re.fullmatch(pattern, field):
                raise ValueError("Invalid repair publication field")
        return result

    @property
    def no_change(self) -> bool:
        return self.admitted_head == self.resulting_head


@dataclass(frozen=True)
class Admission:
    """Worker attestation from the current durable job, never from model output."""

    kind: str
    provider: str
    adoption: str
    attempt: str
    upstream_incarnation: str
    execution: str
    input_identity: str
    pair: str
    destination: str
    explicit: bool
    backend: str = OPENSANDBOX_PROVIDER

    @classmethod
    def from_job(cls, job: LocalJobRecord, repair: RepairSource | None) -> Admission:
        from .local_job_handoff import LocalJobState

        result = cls(job.kind.value, OPENSANDBOX_PROVIDER, job.adopted_specification_id, job.upstream_attempt, job.upstream_incarnation, job.implementation_execution_id, job.input_identity, job.specification_pair_identity, job.implementation_target_branch, job.explicit_destination, job.backend_name)
        if not job.provider_entered or job.state != LocalJobState.RUNNING or not job.runner_owner or job.cloud_predecessor or job.input_identity != hashlib.sha256(job.invocation_input.encode()).hexdigest() or (not repair and job.source_ref != f"refs/remotes/origin/{result.destination}"):
            raise ValueError("Missing exact running OpenSandbox assignment")
        result.validate(job.repository, job.target_number, job.job_id, repair, repair.publication.ref if repair else job.work_branch, staged_conflict=job.kind.value == "pr_merge_conflict")
        return result

    def validate(self, repository: str, number: int, job_id: str, repair: RepairSource | None, branch: str, *, staged_conflict: bool = False) -> None:
        from .local_job_handoff import LocalJobKind, LocalJobOffer

        kind = LocalJobKind(self.kind)
        if (
            self.provider != OPENSANDBOX_PROVIDER
            or type(self.explicit) is not bool
            or any(not isinstance(field, str) or not field.strip() for field in (self.adoption, self.attempt, self.upstream_incarnation, self.input_identity, self.backend))
            or not re.fullmatch("[0-9a-f]{64}", self.input_identity)
            or not all(isinstance(field, str) for field in (self.execution, self.pair, self.destination))
            or (kind != LocalJobKind.PR_REVIEW_CORRECTION and not self.execution)
        ):
            raise ValueError("Incomplete OpenSandbox admission")
        spec_repo = spec_branch = ""
        if repair:
            allowed_kinds = (LocalJobKind.PR_MERGE_CONFLICT,) if staged_conflict else (LocalJobKind.PR_CI_FAILURE, LocalJobKind.PR_REVIEW_CORRECTION)
            if kind not in allowed_kinds or self.pair or self.explicit or number != repair.publication.pr:
                raise ValueError("Invalid repair admission")
        else:
            if kind != LocalJobKind.ISSUE_IMPLEMENTATION or not self.destination or branch != f"issue-{number}-attempt-{self.attempt}":
                raise ValueError("Invalid Issue admission")
            pair = json.loads(self.pair)
            if not isinstance(pair, dict) or not isinstance(pair.get("implementation"), list) or not isinstance(pair.get("specification"), list):
                raise ValueError("Missing repository pair")
            product, product_id, target = pair["implementation"]
            spec_repo, spec_id, spec_branch = pair["specification"]
            if (
                product != repository
                or not isinstance(spec_repo, str)
                or not spec_repo
                or spec_repo.casefold() == repository.casefold()
                or not isinstance(spec_branch, str)
                or not spec_branch
                or not isinstance(target, str)
                or not target
                or any(type(number) is not int or number <= 0 for number in (product_id, spec_id))
                or product_id == spec_id
                or (not self.explicit and target != self.destination)
            ):
                raise ValueError("Contradictory repository pair")
        offer = LocalJobOffer(kind, repository, number, self.attempt, self.backend, "", self.execution, spec_repo, spec_branch, self.destination, self.pair, self.adoption, explicit_destination=self.explicit)
        if offer.job_id_for_input(self.input_identity) != job_id:
            raise ValueError("OpenSandbox assignment does not match the admitted job")


def admission_digest(header: dict[str, object]) -> str:
    """Correlate the complete authenticated request with both handoff frames."""
    content = {key: value for key, value in header.items() if key != "admission_digest"}
    return hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
