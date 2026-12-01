#!/usr/bin/env python3
"""Summarize short-lived GitHub access logs offline without spending API quota."""

from __future__ import annotations

import argparse
import gzip
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

NETWORK_EVENTS = {"wire_start", "wire_response", "wire_failure", "wire_detail"}
GROUP_FIELDS = {"instance": "instance", "endpoint": "endpoint_template", "subsystem": "subsystem"}
IDENTITY_FIELDS = ("quota_key", "auth_kind", "attribution", "app_id", "installation_id", "account_id")


@dataclass
class Attempt:
    start: dict[str, object] | None = None
    terminal: dict[str, object] | None = None
    detail: dict[str, object] | None = None


@dataclass
class Group:
    api_origin: str = ""
    quota_key: str = ""
    rate_limit_resource: str = ""
    dimensions: dict[str, str] = field(default_factory=dict)
    attempts: int = 0
    http_responses: int = 0
    transport_failures: int = 0
    incomplete: int = 0
    statuses: dict[str, int] = field(default_factory=dict)
    classifications: dict[str, int] = field(default_factory=dict)
    minimum_remaining: int | None = None
    latest_snapshot: dict[str, object] | None = None


@dataclass
class Summary:
    files: int = 0
    malformed_lines: int = 0
    file_errors: list[str] = field(default_factory=list)
    ignored_events: int = 0
    orphan_details: int = 0
    total_attempts: int = 0
    groups: list[Group] = field(default_factory=list)


def _timestamp(row: dict[str, object]) -> float:
    value = row.get("timestamp")
    if not isinstance(value, str):
        raise ValueError("Missing timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include a timezone")
    return parsed.astimezone(timezone.utc).timestamp()


def _text(row: dict[str, object], key: str, fallback: str = "unknown") -> str:
    value = row.get(key)
    return value if isinstance(value, str) and value else fallback


def _number(row: dict[str, object], key: str) -> int | float | None:
    value = row.get(key)
    return value if type(value) in (int, float) and value >= 0 else None


def _known_identity(row: dict[str, object]) -> bool:
    key = _text(row, "quota_key")
    return key != "unknown" and not key.startswith("unknown:")


def _paths(paths: Iterable[Path]) -> list[Path]:
    files: set[Path] = set()
    for path in paths:
        path = Path(path)
        if path.is_dir():
            files.update(item.resolve() for item in path.rglob("*.jsonl") if item.is_file())
            files.update(item.resolve() for item in path.rglob("*.jsonl.gz") if item.is_file())
        else:
            files.add(path.resolve())
    return sorted(files)


def _load(files: list[Path], summary: Summary) -> dict[tuple[str, str], Attempt]:
    attempts: dict[tuple[str, str], Attempt] = {}
    for path in files:
        summary.files += 1
        opener = gzip.open if path.name.endswith(".gz") else open
        try:
            with opener(path, "rt", encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                        if not isinstance(row, dict) or row.get("schema_version") != 1:
                            raise ValueError("Unsupported log record")
                        event = row.get("event")
                        if event not in NETWORK_EVENTS:
                            summary.ignored_events += 1
                            continue
                        if not isinstance(row.get("attempt_id"), str) or not row["attempt_id"]:
                            raise ValueError("Missing attempt identity")
                        _timestamp(row)
                    except (ValueError, TypeError, OverflowError):
                        summary.malformed_lines += 1
                        continue
                    run = _text(row, "process_run_id", "")
                    if not run:
                        run = f"{_text(row, 'instance')}:{row.get('process_id', 'unknown')}"
                    attempt = attempts.setdefault((run, row["attempt_id"]), Attempt())
                    if event == "wire_start":
                        if attempt.start is None or _timestamp(row) < _timestamp(attempt.start):
                            attempt.start = row
                    elif event == "wire_detail":
                        if attempt.detail is None or _timestamp(row) >= _timestamp(attempt.detail):
                            attempt.detail = row
                    elif attempt.terminal is None or (event == "wire_response" and attempt.terminal["event"] != "wire_response") or (event == attempt.terminal["event"] and _timestamp(row) >= _timestamp(attempt.terminal)):
                        attempt.terminal = row
        except (OSError, EOFError, UnicodeError) as error:
            summary.file_errors.append(f"{path}: {type(error).__name__}")
    return attempts


def summarize(paths: Iterable[Path], group_by: tuple[str, ...] = ()) -> Summary:
    """Count each observed send once; details never replace wire headers/status."""
    if any(dimension not in GROUP_FIELDS for dimension in group_by):
        raise ValueError("Unsupported grouping dimension")
    dimensions = tuple(dict.fromkeys(group_by))
    summary = Summary()
    attempts = _load(_paths(paths), summary)
    groups: dict[tuple[str, ...], Group] = {}
    for attempt in attempts.values():
        source = attempt.terminal or attempt.start
        if source is None:
            summary.orphan_details += 1
            continue
        row = {**(attempt.start or {}), **source}
        detail = attempt.detail
        if detail is not None:
            if not _known_identity(row) and _known_identity(detail):
                for name in IDENTITY_FIELDS:
                    if name in detail:
                        row[name] = detail[name]
            if isinstance(detail.get("classification"), str):
                row["classification"] = detail["classification"]
        origin = _text(row, "api_origin")
        quota = _text(row, "quota_key")
        resource = _text(row, "rate_limit_resource")
        labels = {dimension: _text(row, GROUP_FIELDS[dimension]) for dimension in dimensions}
        key = (origin, quota, resource, *labels.values())
        group = groups.setdefault(key, Group(origin, quota, resource, labels))
        summary.total_attempts += 1
        group.attempts += 1
        if attempt.terminal is None:
            group.incomplete += 1
            classification = "incomplete"
        else:
            event = attempt.terminal["event"]
            group.http_responses += int(event == "wire_response")
            group.transport_failures += int(event == "wire_failure")
            classification = _text(row, "classification")
            status = source.get("status")
            if type(status) is int:
                group.statuses[str(status)] = group.statuses.get(str(status), 0) + 1
            if event == "wire_response":
                # These are snapshots, not additive consumption measurements.
                remaining = _number(source, "rate_limit_remaining")
                if type(remaining) is int:
                    group.minimum_remaining = remaining if group.minimum_remaining is None else min(group.minimum_remaining, remaining)
                if any(_number(source, name) is not None for name in ("rate_limit_limit", "rate_limit_remaining", "rate_limit_used", "rate_limit_reset")):
                    if group.latest_snapshot is None or _timestamp(source) > _timestamp(group.latest_snapshot):
                        group.latest_snapshot = {name: source.get(name) for name in ("timestamp", "rate_limit_limit", "rate_limit_remaining", "rate_limit_used", "rate_limit_reset")}
        group.classifications[classification] = group.classifications.get(classification, 0) + 1
    summary.groups = [groups[key] for key in sorted(groups)]
    for group in summary.groups:
        group.statuses = dict(sorted(group.statuses.items()))
        group.classifications = dict(sorted(group.classifications.items()))
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path, help="JSONL/gzip files or directories to read recursively")
    parser.add_argument("--group-by", action="append", choices=tuple(GROUP_FIELDS), default=[], help="Add a grouping dimension (repeatable)")
    parser.add_argument("--json", action="store_true", help="Print a machine-readable summary")
    args = parser.parse_args(argv)
    summary = summarize(args.paths, tuple(args.group_by))
    if args.json:
        print(json.dumps(asdict(summary), indent=2, sort_keys=True))
    else:
        print(f"Files: {summary.files}; attempts: {summary.total_attempts}; malformed lines: {summary.malformed_lines}; ignored events: {summary.ignored_events}; orphan details: {summary.orphan_details}")
        for group in summary.groups:
            labels = " ".join(f"{name}={value}" for name, value in group.dimensions.items())
            print(f"{group.api_origin} {group.quota_key} {group.rate_limit_resource} {labels}".rstrip())
            print(f"  attempts={group.attempts} responses={group.http_responses} transport_failures={group.transport_failures} incomplete={group.incomplete} min_remaining={group.minimum_remaining}")
            print(f"  statuses={json.dumps(group.statuses, sort_keys=True)} classifications={json.dumps(group.classifications, sort_keys=True)}")
        if summary.malformed_lines:
            print("Warning: malformed/truncated records were excluded; this report is incomplete.")
        for error in summary.file_errors:
            print(f"Warning: could not completely read {error}")
        print("Attempt counts are observed sends, not primary quota units. Quota snapshots are never summed.")
    return int(bool(summary.file_errors))


if __name__ == "__main__":
    raise SystemExit(main())
