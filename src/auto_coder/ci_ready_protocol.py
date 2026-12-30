"""Closed v1 CI readiness records shared by the private UDS and signed relay."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import datetime
from urllib.parse import parse_qsl, urlencode

from .ci_ready import ReadyEvent, ReadyPage, SpecificationEvent
from .worker_network_protocol import valid_token

READY_PATH = "/v1/ci-ready"
READY_BIND = "/v1/supervisor?projection=ci-ready"
MAX_WAIT_MS = 1000
MAX_PAGE = 50
_MAX_INT = 2**63 - 1
_EVENT_KEYS = {"sequence", "event_id", "occurred_at", "repository", "pr_number", "head_sha"}
_SPEC_KEYS = {"kind", "specification_repository", "issues"}
_IDENTITY_KEYS = {"schema_version", "request_id", "operation", "repository", "channel", "process_run_id", "deployment_generation", "source_id"}


def _number(value: object, low: int = 0, high: int = _MAX_INT) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid readiness integer")
    return value


def _event(value: object, repository: str) -> ReadyEvent:
    if not isinstance(value, dict) or set(value) not in (_EVENT_KEYS, _EVENT_KEYS | _SPEC_KEYS) or value["repository"] != repository:
        raise ValueError("invalid readiness event")
    event: ReadyEvent
    if "kind" in value:
        if not isinstance(value["issues"], (list, tuple)):
            raise ValueError("Invalid specification members")
        event = SpecificationEvent(**dict(value, issues=tuple(value["issues"])))
    else:
        event = ReadyEvent(**value)
    _number(event.sequence, 1)
    _number(event.pr_number, 1)
    if not isinstance(event.event_id, str) or not re.fullmatch(r"evt_[0-9a-f]{32}", event.event_id):
        raise ValueError("invalid readiness event ID")
    if not isinstance(event.head_sha, str) or not re.fullmatch(r"[a-f0-9]{40}", event.head_sha):
        raise ValueError("invalid readiness revision")
    if not isinstance(event.occurred_at, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", event.occurred_at):
        raise ValueError("invalid readiness timestamp")
    datetime.fromisoformat(event.occurred_at)
    return event


@dataclass(frozen=True)
class ReadyQuery:
    operation: str
    source_id: str = ""
    after: int = 0
    limit: int = MAX_PAGE
    wait_ms: int = 0
    event: ReadyEvent | None = None

    def path(self, repository: str) -> str:
        """Generate the only accepted spelling of each private GET."""
        fields: dict[str, object] = {"operation": self.operation}
        if self.operation != "bind":
            if not valid_token(self.source_id):
                raise ValueError("invalid readiness source")
            fields["source_id"] = self.source_id
        if self.operation == "read":
            fields.update(after=_number(self.after), limit=_number(self.limit, 1, MAX_PAGE), wait_ms=_number(self.wait_ms, 0, MAX_WAIT_MS))
        elif self.operation == "current":
            if not isinstance(self.event, ReadyEvent):
                raise ValueError("missing readiness event")
            event = _event(asdict(self.event), repository)
            fields.update(sequence=event.sequence, event_id=event.event_id, occurred_at=event.occurred_at, pr_number=event.pr_number, head_sha=event.head_sha)
            if isinstance(event, SpecificationEvent):
                fields.update(kind=event.kind, specification_repository=event.specification_repository, issues=".".join(map(str, event.issues)))
        elif self.operation not in {"watermark", "bind"}:
            raise ValueError("invalid readiness operation")
        return READY_PATH + "?" + urlencode(fields)

    @classmethod
    def parse(cls, query: str, repository: str) -> ReadyQuery:
        if not query or len(query) > 1024:
            raise ValueError("invalid readiness query")
        values = dict(parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=10))
        try:
            operation = values["operation"]
            source = values.get("source_id", "")
            if operation == "read":
                request = cls(operation, source, int(values["after"]), int(values["limit"]), int(values["wait_ms"]))
            elif operation == "current":
                event = ReadyEvent(int(values["sequence"]), values["event_id"], values["occurred_at"], repository, int(values["pr_number"]), values["head_sha"])
                if "kind" in values:
                    event = SpecificationEvent(**asdict(event), kind=values["kind"], specification_repository=values["specification_repository"], issues=tuple(int(n) for n in values["issues"].split(".")))
                request = cls(operation, source, event=event)
            else:
                request = cls(operation, source)
        except KeyError:
            raise ValueError("missing readiness query field") from None
        if request.path(repository) != READY_PATH + "?" + query:
            raise ValueError("noncanonical readiness query")
        return request


@dataclass(frozen=True)
class ReadyReply:
    process_run_id: str
    deployment_generation: str
    source_id: str
    result: ReadyPage | bool | None


def decode_reply(
    data: object,
    query: ReadyQuery,
    *,
    request_id: str,
    repository: str,
    channel: str,
    process_run_id: str | None = None,
    deployment_generation: str | None = None,
) -> ReadyReply:
    """Verify even empty results against the exact query at each trust boundary."""
    if not isinstance(data, dict) or not _IDENTITY_KEYS <= data.keys():
        raise ValueError("missing readiness identity")
    run, generation, source = data["process_run_id"], data["deployment_generation"], data["source_id"]
    if (
        type(data["schema_version"]) is not int
        or data["schema_version"] != 1
        or data["operation"] != query.operation
        or data["request_id"] != request_id
        or not valid_token(request_id)
        or data["repository"] != repository
        or data["channel"] != channel
        or not all(isinstance(value, str) and re.fullmatch(r"[!-~]{1,128}", value) and value not in {"unavailable", "-"} for value in (run, generation))
        or (process_run_id is not None and run != process_run_id)
        or (deployment_generation is not None and generation != deployment_generation)
        or not valid_token(source)
        or (query.operation != "bind" and source != query.source_id)
    ):
        raise ValueError("unbound readiness result")
    fields = data.keys() - _IDENTITY_KEYS
    if query.operation == "bind" and not fields:
        return ReadyReply(run, generation, source, None)
    if query.operation == "current" and fields == {"event", "current"}:
        if _event(data["event"], repository) != query.event or type(data["current"]) is not bool:
            raise ValueError("mismatched readiness confirmation")
        return ReadyReply(run, generation, source, data["current"])
    if query.operation not in {"read", "watermark"} or fields != {"watermark", "events"}:
        raise ValueError("unexpected readiness response")
    watermark = _number(data["watermark"], query.after)
    expected = min(query.limit, watermark - query.after) if query.operation == "read" else 0
    if not isinstance(data["events"], list) or len(data["events"]) != expected:
        raise ValueError("incomplete readiness page")
    events = tuple(_event(item, repository) for item in data["events"])
    ci = [event for event in events if not isinstance(event, SpecificationEvent)]
    if any(event.sequence != sequence for sequence, event in enumerate(events, query.after + 1)) or len({event.event_id for event in events}) != expected or len({(event.pr_number, event.head_sha) for event in ci}) != len(ci):
        raise ValueError("discontinuous readiness page")
    return ReadyReply(run, generation, source, ReadyPage(source, watermark, events))
