"""Controller-owned temporary programs for adversarial review evidence.

Programs use fixed runtime adapters, an absolute supervisor deadline, and the
same fail-closed no-edit policy as local reviewers.  Their result is evidence
for a semantic follow-up, never a verdict in its own right.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping, Sequence

from .invocation_process_supervisor import InvocationLaunch, InvocationOutcome, InvocationProcessSupervisor

_REQUIREMENT_ID = re.compile(r"REQ-[0-9]{3}")


class TemporaryVerificationError(ValueError):
    """The reviewer request is not safe or is outside configured capabilities."""


@dataclass(frozen=True)
class TemporaryRuntimeProfile:
    runtime_id: str
    executable: str
    arguments: tuple[str, ...] = ()
    suffix: str = ".py"
    timeout_seconds: int = 20
    max_source_bytes: int = 32_768
    max_output_bytes: int = 65_536


@dataclass(frozen=True)
class TemporaryProgramRequest:
    runtime: str
    purpose: str
    requirement_ids: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class TemporaryProgramBinding:
    repository: str
    pr_number: int
    admitted_head: str
    requirement_snapshot: str
    validation_snapshot: str


@dataclass(frozen=True)
class TemporaryProgramEvidence:
    invocation_id: str
    runtime: str
    purpose: str
    requirement_ids: tuple[str, ...]
    source_digest: str
    repository: str
    pr_number: int
    admitted_head: str
    requirement_snapshot: str
    validation_snapshot: str
    source_path: str
    argv: tuple[str, ...]
    started_at: float | None
    completed_at: float | None
    outcome: str
    returncode: int | None
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    direct_process_complete: bool
    completion_guarantee: str
    policy_detail: str
    final_head: str | None
    admissible: bool
    rejection_reason: str = ""

    def metadata(self) -> str:
        data = asdict(self)
        data.pop("stdout")
        data.pop("stderr")
        return json.dumps(data, sort_keys=True)


def default_temporary_runtimes() -> tuple[TemporaryRuntimeProfile, ...]:
    """The conservative production runtime profile."""
    bootstrap = "import os,runpy,sys;sys.path.insert(0,os.getcwd());runpy.run_path(sys.argv[1],run_name='__main__')"
    return (TemporaryRuntimeProfile("python", "python3", ("-I", "-c", bootstrap)),)


def parse_temporary_runtime_profiles(value: object) -> tuple[TemporaryRuntimeProfile, ...]:
    """Parse the repository-scoped fixed runtime allow-list."""
    if not isinstance(value, list):
        raise ValueError("adversarial_validation.temporary_program_runtimes must be an array of tables")
    fields = {"runtime_id", "executable", "arguments", "suffix", "timeout_seconds", "max_source_bytes", "max_output_bytes"}
    profiles: list[TemporaryRuntimeProfile] = []
    names: set[str] = set()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != fields:
            raise ValueError("temporary program runtime has unknown or missing configuration fields")
        runtime_id = entry["runtime_id"]
        executable = entry["executable"]
        arguments = entry["arguments"]
        suffix = entry["suffix"]
        limits = (entry["timeout_seconds"], entry["max_source_bytes"], entry["max_output_bytes"])
        if not isinstance(runtime_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", runtime_id) or runtime_id in names:
            raise ValueError("temporary program runtimes require distinct normalized IDs")
        if not isinstance(executable, str) or not re.fullmatch(r"[A-Za-z0-9_.+-]+", executable):
            raise ValueError("temporary program executable must be a fixed command name")
        if not isinstance(arguments, list) or any(not isinstance(item, str) or not item or any(ord(char) < 32 for char in item) for item in arguments):
            raise ValueError("temporary program arguments must be fixed nonempty strings")
        if not isinstance(suffix, str) or not re.fullmatch(r"\.[A-Za-z0-9_.-]+", suffix):
            raise ValueError("temporary program suffix must be a literal filename suffix")
        if any(type(limit) is not int or limit <= 0 for limit in limits):
            raise ValueError("temporary program limits must be positive integers")
        profiles.append(TemporaryRuntimeProfile(runtime_id, executable, tuple(arguments), suffix, *limits))
        names.add(runtime_id)
    return tuple(profiles)


def parse_temporary_program_request(
    value: object,
    *,
    known_requirement_ids: Sequence[str],
    profiles: Sequence[TemporaryRuntimeProfile],
) -> TemporaryProgramRequest:
    if not isinstance(value, dict) or set(value) != {"runtime", "purpose", "requirement_ids", "source"}:
        raise TemporaryVerificationError("verification_probe must contain exactly runtime, purpose, requirement_ids and source")
    runtime, purpose, source = value["runtime"], value["purpose"], value["source"]
    ids = value["requirement_ids"]
    if not all(isinstance(item, str) for item in (runtime, purpose, source)):
        raise TemporaryVerificationError("verification_probe string fields must be UTF-8 strings")
    if not purpose.strip() or purpose != purpose.strip() or len(purpose.encode("utf-8")) > 500:
        raise TemporaryVerificationError("verification_probe purpose must be a short nonempty string")
    profile = next((item for item in profiles if item.runtime_id == runtime), None)
    if profile is None:
        raise TemporaryVerificationError("verification_probe runtime is not supported")
    if not isinstance(ids, list) or not ids or any(not isinstance(item, str) or not _REQUIREMENT_ID.fullmatch(item) for item in ids):
        raise TemporaryVerificationError("verification_probe requirement_ids must be a nonempty list of exact Requirement IDs")
    if len(set(ids)) != len(ids) or any(item not in known_requirement_ids for item in ids):
        raise TemporaryVerificationError("verification_probe contains a duplicate or unknown Requirement ID")
    try:
        source_size = len(source.encode("utf-8", errors="strict"))
    except UnicodeError as exc:
        raise TemporaryVerificationError("verification_probe source must be valid UTF-8") from exc
    if not source or source_size > profile.max_source_bytes or "\x00" in source:
        raise TemporaryVerificationError(f"verification_probe source must be 1..{profile.max_source_bytes} UTF-8 bytes")
    return TemporaryProgramRequest(runtime, purpose, tuple(ids), source)


def format_temporary_runtime_capabilities(profiles: Sequence[TemporaryRuntimeProfile]) -> str:
    return json.dumps(
        {
            "runtimes": [
                {
                    "runtime_id": item.runtime_id,
                    "available": shutil.which(item.executable) is not None,
                    "timeout_seconds": item.timeout_seconds,
                    "max_source_bytes": item.max_source_bytes,
                    "max_output_bytes_per_stream": item.max_output_bytes,
                }
                for item in profiles
            ],
            "completion": "direct process is killed and reaped; detached descendant termination is not established",
            "semantics": "temporary observed evidence only; never PASS, coverage, finding closure, committed-test satisfaction, or publication authority",
        },
        sort_keys=True,
    )


def _head(root: Path) -> str | None:
    import subprocess

    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, text=True, capture_output=True, check=False)
    return result.stdout.strip().lower() if result.returncode == 0 and result.stdout.strip() else None


def _bounded(value: str, limit: int) -> tuple[str, bool]:
    encoded = value.encode("utf-8", errors="replace")
    return encoded[:limit].decode("utf-8", errors="replace"), len(encoded) > limit


def execute_temporary_program(
    request: TemporaryProgramRequest,
    binding: TemporaryProgramBinding,
    repository_root: Path,
    *,
    profiles: Sequence[TemporaryRuntimeProfile] | None = None,
    supervisor: InvocationProcessSupervisor | None = None,
) -> TemporaryProgramEvidence:
    """Execute once in ``repository_root`` and return bound, bounded observations."""
    root = repository_root.resolve()
    available = tuple(profiles or default_temporary_runtimes())
    profile = next((item for item in available if item.runtime_id == request.runtime), None)
    if profile is None:
        raise TemporaryVerificationError("temporary runtime disappeared before execution")
    invocation_id = f"verification-probe-{uuid.uuid4().hex}"
    digest = hashlib.sha256(request.source.encode("utf-8")).hexdigest()
    before = _head(root)
    started_at: float | None = None
    completed_at: float | None = None
    result = None
    final_head: str | None = before
    rejection = ""
    runtime_root = Path(tempfile.mkdtemp(prefix=f"{invocation_id}-", dir=root / ".agent-tmp" if (root / ".agent-tmp").is_dir() else None))
    source_path = runtime_root / f"program-{digest[:16]}{profile.suffix}"
    argv = (profile.executable, *profile.arguments, str(source_path))
    try:
        source_path.write_text(request.source, encoding="utf-8")
        if before != binding.admitted_head.lower():
            rejection = f"pre-launch HEAD mismatch: expected {binding.admitted_head}, observed {before or 'unverifiable'}"
        elif shutil.which(profile.executable) is None:
            rejection = f"runtime prerequisite unavailable: {profile.executable}"
        else:
            environment: Mapping[str, str] = {**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"}
            started_at = time.time()
            result = (supervisor or InvocationProcessSupervisor()).run(
                InvocationLaunch(
                    invocation_id=invocation_id,
                    backend_type="verification-probe",
                    effective_mode="no-edit",
                    result_root=root,
                    runtime_paths=(runtime_root,),
                    executable=profile.executable,
                    arguments=(*profile.arguments, str(source_path)),
                    timeout_seconds=profile.timeout_seconds,
                    cwd=root,
                    environment=dict(environment),
                    protected_paths=(root,),
                )
            )
            completed_at = time.time()
            final_head = _head(root)
            if final_head != binding.admitted_head.lower():
                rejection = f"post-execution HEAD mismatch: expected {binding.admitted_head}, observed {final_head or 'unverifiable'}"
            elif not result.lifecycle_complete:
                rejection = "direct process completion was not established"
        stdout, stdout_truncated = _bounded(result.stdout if result else "", profile.max_output_bytes)
        stderr, stderr_truncated = _bounded(result.stderr if result else "", profile.max_output_bytes)
        outcome = result.outcome.value if result else "pre-start-unavailable"
        if result and result.outcome is InvocationOutcome.PRESTART_UNAVAILABLE:
            rejection = rejection or result.detail or "execution policy unavailable"
        return TemporaryProgramEvidence(
            invocation_id,
            request.runtime,
            request.purpose,
            request.requirement_ids,
            digest,
            binding.repository,
            binding.pr_number,
            binding.admitted_head,
            binding.requirement_snapshot,
            binding.validation_snapshot,
            str(source_path),
            argv,
            started_at,
            completed_at,
            outcome,
            result.returncode if result else None,
            stdout,
            stderr,
            stdout_truncated,
            stderr_truncated,
            bool(result and result.direct_process_complete),
            "direct process killed/reaped only; detached descendant termination unproven",
            result.detail if result else rejection,
            final_head,
            not rejection,
            rejection,
        )
    finally:
        shutil.rmtree(runtime_root, ignore_errors=True)
