"""Strict reviewer protocol and operator-selected isolated Python capability."""

from __future__ import annotations

import json
import os
import platform
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .security_utils import redact_string

if TYPE_CHECKING:
    from .automation_config import AutomationConfig
    from .probe_safety_classifier import DecisionPolicy
    from .validation_runners import DynamicCheckExecution

MAX_PROBE_SOURCE_BYTES = 16384
MAX_PROBE_PURPOSE_BYTES = 1024
MAX_PROBE_REQUIREMENTS = 32
MAX_PROBE_OUTPUT_BYTES = 65536
MAX_PROBE_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class VerificationProbeConfiguration:
    # An absent policy cannot enable this capability. Distinguish absence from
    # the explicit disablement required by the development review supervisor.
    enabled: bool | None = None
    timeout_seconds: float = 30.0
    max_output_bytes: int = MAX_PROBE_OUTPUT_BYTES
    memory_bytes: int = 0
    swap_bytes: int = -1
    pids: int = 0
    runtime_directory: str = ""
    runtime_digest: str = ""
    delegation: str = ""
    policy: DecisionPolicy | None = None
    corpus: str = ""
    report: str = ""
    report_digest: str = ""


@dataclass(frozen=True)
class VerificationProbeRequest:
    runtime: str
    purpose: str
    requirement_ids: tuple[str, ...]
    source: str
    target_code: str
    intended_behavior: str
    expected_observation: str


@dataclass(frozen=True)
class VerificationProbeSubject:
    repository: str
    pr_number: int
    head_sha: str
    base_sha: str
    validation_snapshot: str
    requirement_ids: tuple[str, ...]


@dataclass(frozen=True)
class ProbeContext:
    requirements: tuple[tuple[str, str], ...]
    pr_title: str
    pr_body: str
    attempt_id: str | None = None
    review_id: str | None = None


class VerificationProbeProtocolError(ValueError):
    """A temporary request cannot be admitted under the declared protocol."""


def parse_verification_probe_configuration(value: object) -> VerificationProbeConfiguration:
    if value is None:
        return VerificationProbeConfiguration()
    if not isinstance(value, dict) or set(value) - set(VerificationProbeConfiguration.__dataclass_fields__):
        raise ValueError("verification_probes must be a table with only supported configuration fields")
    enabled = value.get("enabled")
    if "enabled" in value and type(enabled) is not bool:
        raise ValueError("verification_probes.enabled must be a boolean")
    timeout = value.get("timeout_seconds", 30.0)
    if type(timeout) not in (int, float) or not 0 < timeout <= MAX_PROBE_TIMEOUT_SECONDS:
        raise ValueError(f"verification_probes.timeout_seconds must be positive and at most {MAX_PROBE_TIMEOUT_SECONDS}")
    for name in ("memory_bytes", "swap_bytes", "pids", "max_output_bytes"):
        if name in value:
            limit = value[name]
            if type(limit) is not int or not (0 if name == "swap_bytes" else 1) <= limit <= (MAX_PROBE_OUTPUT_BYTES if name == "max_output_bytes" else 2**63 - 1):
                raise ValueError(f"Invalid verification_probes.{name}")
    for name in ("runtime_directory", "delegation", "report", "corpus"):
        if name in value:
            path = value[name]
            if not isinstance(path, str) or not path.isprintable() or not Path(path).is_absolute() or ".." in Path(path).parts:
                raise ValueError(f"verification_probes.{name} requires an absolute operator-owned path")
    for name in ("runtime_digest", "report_digest"):
        if name in value and (not isinstance(value[name], str) or not re.fullmatch("[a-f0-9]{64}", value[name])):
            raise ValueError(f"verification_probes.{name} requires an exact SHA-256 digest")
    if enabled and not {"memory_bytes", "swap_bytes", "pids", "runtime_directory", "runtime_digest", "delegation", "policy", "report", "report_digest", "corpus"} <= value.keys():
        raise ValueError("Explicit runtime, delegation, resource limits, policy and a pinned Decisions report and corpus are required")
    options = dict(value, timeout_seconds=float(timeout))
    if "policy" in value:
        from .probe_safety_classifier import parse_policy

        options["policy"] = parse_policy(value["policy"])
    return VerificationProbeConfiguration(**options)


def parse_verification_probe_request(value: object) -> VerificationProbeRequest:
    if not isinstance(value, dict) or set(value) != set(VerificationProbeRequest.__dataclass_fields__) or bool(getattr(value, "duplicate_keys", ())):
        raise VerificationProbeProtocolError("verification_probe requires exactly runtime, purpose, requirement_ids, source, target_code, intended_behavior and expected_observation")
    if value["runtime"] != "python":
        raise VerificationProbeProtocolError("verification_probe runtime must be the supported fixed ID 'python'")
    for field in ("purpose", "source", "target_code", "intended_behavior", "expected_observation"):
        text = value[field]
        if not isinstance(text, str) or not text.strip() or "\x00" in text:
            raise VerificationProbeProtocolError(f"verification_probe {field} must be nonempty UTF-8 text")
        try:
            if len(text.encode("utf-8")) > (MAX_PROBE_SOURCE_BYTES if field == "source" else MAX_PROBE_PURPOSE_BYTES):
                raise VerificationProbeProtocolError(f"verification_probe {field} exceeds the advertised byte limit")
        except UnicodeEncodeError as exc:
            raise VerificationProbeProtocolError("verification_probe text must be valid UTF-8") from exc
    requirements = value["requirement_ids"]
    if not isinstance(requirements, (list, tuple)) or not 0 < len(requirements) <= MAX_PROBE_REQUIREMENTS:
        raise VerificationProbeProtocolError("verification_probe requires a bounded nonempty Requirement ID list")
    if any(not isinstance(item, str) or not item or item != item.strip() or len(item) > 128 or not item.isprintable() for item in requirements) or len(set(requirements)) != len(requirements):
        raise VerificationProbeProtocolError("verification_probe Requirement IDs must be distinct exact strings")
    return VerificationProbeRequest(**dict(value, requirement_ids=tuple(requirements)))


def execution_profile(profile: VerificationProbeConfiguration) -> str:
    """Canonical effective policy used by the evaluation and every live candidate."""
    return json.dumps(
        {
            "input": "rootless-python-inputs-v1",
            "runtime_digest": profile.runtime_digest,
            "read_only": ["/repo", "/input", "/usr"],
            "writable": ["/tmp"],
            "network": "private-loopback-v1",
            "ownership": "delegated-cgroup-v2-v1",
            "limits": "aggregate-memory-pids-v1",
            "memory_bytes": profile.memory_bytes,
            "swap_bytes": profile.swap_bytes,
            "pids": profile.pids,
            "timeout_seconds": profile.timeout_seconds,
            "max_output_bytes_per_stream": profile.max_output_bytes,
            "controller_credentials": False,
            "management_sockets": False,
            "external_communication": False,
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def format_verification_probe_capabilities(config: AutomationConfig, root: Path) -> str:
    profile = config.VERIFICATION_PROBE_CONFIGURATION
    enabled = profile.enabled is True and not config.VERIFICATION_PROBE_CONFIGURATION_ERROR
    return redact_string(
        json.dumps(
            {
                "supported_runtimes": ["python"] if enabled else [],
                "configuration_error": config.VERIFICATION_PROBE_CONFIGURATION_ERROR,
                "platform_candidate": platform.system() == "Linux" and os.geteuid() != 0,
                "policy": "Requires independent classification and private inputs, loopback, descendant ownership and verified finite limits at launch",
                "max_source_bytes": MAX_PROBE_SOURCE_BYTES,
                "max_declaration_field_bytes": MAX_PROBE_PURPOSE_BYTES,
                "max_requirement_ids": MAX_PROBE_REQUIREMENTS,
                "max_stdout_bytes": profile.max_output_bytes,
                "max_stderr_bytes": profile.max_output_bytes,
                "elapsed_timeout_seconds": profile.timeout_seconds,
                "max_executions_per_attempt": 1,
            },
            sort_keys=True,
        )
    )


def run_verification_probe(
    request: VerificationProbeRequest,
    subject: VerificationProbeSubject,
    config: AutomationConfig,
    execution_cwd: str,
    *,
    read_context: Callable[[], ProbeContext],
    snapshot_current: Callable[[], bool],
    cancellation: threading.Event | None = None,
) -> DynamicCheckExecution:
    """Run one fresh candidate. No API accepts a previous permit or a saved receipt."""
    from .probe_admission import admit_and_execute

    return admit_and_execute(request, subject, config, Path(execution_cwd).resolve(), read_context=read_context, snapshot_current=snapshot_current, cancellation=cancellation)


def probe_evidence_current(execution: DynamicCheckExecution, request: VerificationProbeRequest, subject: VerificationProbeSubject, config: AutomationConfig, execution_cwd: str, context: ProbeContext) -> bool:
    """Check current inputs before accepting evidence, never authorizing a launch."""
    from .probe_admission import evidence_current

    return evidence_current(execution, request, subject, config, Path(execution_cwd).resolve(), context)
