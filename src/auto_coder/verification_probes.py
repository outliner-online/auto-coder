"""Controller-owned temporary Python verification in the admitted PR worktree."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sys
import tempfile
import threading
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .editable_review import capture_review_workspace, review_workspace_changed
from .invocation_process_supervisor import InvocationLaunch, InvocationOutcome, InvocationProcessSupervisor, InvocationPurpose, PromptTransport
from .logger_config import get_logger
from .security_utils import redact_string
from .validation_runners import DynamicCheckExecution, resolve_runtime_command
from .worktree_utils import WorkspaceHandoffError

if TYPE_CHECKING:
    from .automation_config import AutomationConfig

logger = get_logger(__name__)
MAX_PROBE_SOURCE_BYTES = 16384
MAX_PROBE_PURPOSE_BYTES = 1024
MAX_PROBE_REQUIREMENTS = 32
MAX_PROBE_OUTPUT_BYTES = 65536
MAX_PROBE_TIMEOUT_SECONDS = 120
_PYTHON_BOOTSTRAP = "import runpy,sys; source,root=sys.argv[1:]; sys.path[:0]=[root+'/src',root]; sys.argv=[source]; runpy.run_path(source,run_name='__main__')"


@dataclass(frozen=True)
class VerificationProbeConfiguration:
    enabled: bool = True
    python_executable: str = sys.executable
    timeout_seconds: float = 30.0
    required_commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class VerificationProbeRequest:
    runtime: str
    purpose: str
    requirement_ids: tuple[str, ...]
    source: str


@dataclass(frozen=True)
class VerificationProbeSubject:
    repository: str
    pr_number: int
    head_sha: str
    base_sha: str
    validation_snapshot: str
    requirement_ids: tuple[str, ...]


class VerificationProbeProtocolError(ValueError):
    """A temporary request cannot be admitted under the declared protocol."""


def parse_verification_probe_configuration(value: object) -> VerificationProbeConfiguration:
    if value is None:
        return VerificationProbeConfiguration()
    if not isinstance(value, dict) or set(value) - {"enabled", "python_executable", "timeout_seconds", "required_commands"}:
        raise ValueError("verification_probes must be a table with only supported configuration fields")
    enabled = value.get("enabled", True)
    executable = value.get("python_executable", sys.executable)
    timeout = value.get("timeout_seconds", 30.0)
    commands = value.get("required_commands", [])
    if type(enabled) is not bool:
        raise ValueError("verification_probes.enabled must be a boolean")
    if not isinstance(executable, str) or not executable or executable != executable.strip() or any(ord(character) < 32 or ord(character) == 127 for character in executable):
        raise ValueError("verification_probes.python_executable must be one fixed executable path or name")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= MAX_PROBE_TIMEOUT_SECONDS:
        raise ValueError(f"verification_probes.timeout_seconds must be positive and at most {MAX_PROBE_TIMEOUT_SECONDS}")
    if not isinstance(commands, list) or any(not isinstance(command, str) or not command or not all(character.isalnum() or character in "_.+-" for character in command) for command in commands) or len(set(commands)) != len(commands):
        raise ValueError("verification_probes.required_commands must contain distinct executable names")
    return VerificationProbeConfiguration(enabled, executable, float(timeout), tuple(commands))


def parse_verification_probe_request(value: object) -> VerificationProbeRequest:
    fields = {"runtime", "purpose", "requirement_ids", "source"}
    if not isinstance(value, dict) or set(value) != fields or bool(getattr(value, "duplicate_keys", ())):
        raise VerificationProbeProtocolError("verification_probe requires exactly runtime, purpose, requirement_ids and source")
    runtime, purpose, requirements, source = (value[name] for name in ("runtime", "purpose", "requirement_ids", "source"))
    if runtime != "python":
        raise VerificationProbeProtocolError("verification_probe runtime must be the supported fixed ID 'python'")
    if not isinstance(purpose, str) or not purpose.strip():
        raise VerificationProbeProtocolError("verification_probe purpose must be nonempty text")
    if not isinstance(source, str) or not source.strip():
        raise VerificationProbeProtocolError("verification_probe source must be nonempty UTF-8 Python source")
    try:
        purpose_size = len(purpose.encode("utf-8"))
        source_size = len(source.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise VerificationProbeProtocolError("verification_probe text must be valid UTF-8") from exc
    if purpose_size > MAX_PROBE_PURPOSE_BYTES or source_size > MAX_PROBE_SOURCE_BYTES:
        raise VerificationProbeProtocolError("verification_probe purpose or source exceeds the advertised byte limit")
    if not isinstance(requirements, (list, tuple)) or not 0 < len(requirements) <= MAX_PROBE_REQUIREMENTS:
        raise VerificationProbeProtocolError("verification_probe requires a bounded nonempty Requirement ID list")
    if any(not isinstance(item, str) or not item or item != item.strip() or len(item) > 128 for item in requirements) or len(set(requirements)) != len(requirements):
        raise VerificationProbeProtocolError("verification_probe Requirement IDs must be distinct exact strings")
    return VerificationProbeRequest(runtime, purpose, tuple(requirements), source)


def _configuration(config: AutomationConfig) -> VerificationProbeConfiguration:
    if config.VERIFICATION_PROBE_CONFIGURATION_ERROR:
        raise ValueError(config.VERIFICATION_PROBE_CONFIGURATION_ERROR)
    return config.VERIFICATION_PROBE_CONFIGURATION


def format_verification_probe_capabilities(config: AutomationConfig, root: Path) -> str:
    try:
        profile = _configuration(config)
    except ValueError as exc:
        return redact_string(json.dumps({"supported_runtimes": [], "configuration_error": str(exc)}, sort_keys=True))
    missing = [command for command in (profile.python_executable, *profile.required_commands) if resolve_runtime_command(command, root) is None]
    return redact_string(
        json.dumps(
            {
                "supported_runtimes": ["python"] if profile.enabled else [],
                "missing_runtime_commands": missing,
                "platform_candidate": platform.system() == "Linux" and os.geteuid() != 0,
                "policy": "mandatory no-edit Landlock and denial observation are checked at launch; no unrestricted fallback",
                "max_source_bytes": MAX_PROBE_SOURCE_BYTES,
                "max_purpose_bytes": MAX_PROBE_PURPOSE_BYTES,
                "max_requirement_ids": MAX_PROBE_REQUIREMENTS,
                "max_stdout_bytes": MAX_PROBE_OUTPUT_BYTES,
                "max_stderr_bytes": MAX_PROBE_OUTPUT_BYTES,
                "elapsed_timeout_seconds": profile.timeout_seconds,
                "completion": "direct process only; descendant termination and complete descendant output are unproven",
                "max_executions_per_attempt": 1,
            },
            sort_keys=True,
        )
    )


def _safe_probe_output(text: str, truncated: bool, complete: bool | None) -> tuple[str, bool]:
    # A byte prefix can split a credential. Remove the incomplete boundary
    # line before redaction so a clipped token fragment is never delivered.
    if (truncated or complete is not True) and text and not text.endswith("\n"):
        text = text.rsplit("\n", 1)[0] + "\n" if "\n" in text else ""
    encoded = redact_string(text).encode("utf-8")
    clipped = len(encoded) > MAX_PROBE_OUTPUT_BYTES
    return encoded[:MAX_PROBE_OUTPUT_BYTES].decode("utf-8", errors="ignore"), truncated or clipped


def _owned_program_parent(root: Path) -> Path:
    """Refuse redirected controller writes before creating any disposable input."""
    paths = (root / ".agent-tmp", root / ".agent-tmp" / "verification-probes")
    for path in paths:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise VerificationProbeProtocolError("disposable program paths must not redirect outside the admitted worktree")
        if path.exists() and not path.is_dir():
            raise VerificationProbeProtocolError("disposable program paths must be directories")
    for path in paths:
        path.mkdir(mode=0o700, exist_ok=True)
    return paths[-1]


def run_verification_probe(
    request: VerificationProbeRequest,
    subject: VerificationProbeSubject,
    config: AutomationConfig,
    execution_cwd: str,
    *,
    supervisor: InvocationProcessSupervisor | None = None,
    cancellation: threading.Event | None = None,
) -> DynamicCheckExecution:
    """Run exactly one program with real no-edit supervision and source checks."""
    invocation_id = f"probe-{uuid.uuid4().hex}"
    execution = DynamicCheckExecution(
        execution_kind="probe",
        profile_name="python",
        started=False,
        completed=False,
        execution_outcome="not_started",
        invocation_id=invocation_id,
        repository=subject.repository,
        pr_number=subject.pr_number,
        base_sha=subject.base_sha,
        validation_snapshot=subject.validation_snapshot,
        requirement_ids=request.requirement_ids,
    )
    owned_root: Path | None = None
    try:
        try:
            request = parse_verification_probe_request(asdict(request))
            if not subject.repository or type(subject.pr_number) is not int or subject.pr_number <= 0 or not subject.head_sha or not subject.base_sha or not subject.validation_snapshot:
                raise VerificationProbeProtocolError("verification subject requires repository, PR, head, base and validation snapshot")
            if not set(request.requirement_ids).issubset(subject.requirement_ids):
                raise VerificationProbeProtocolError("verification_probe references unknown authoritative Requirement IDs")
            profile = _configuration(config)
            if not profile.enabled:
                raise ValueError("temporary verification programs are disabled by repository configuration")
        except VerificationProbeProtocolError as exc:
            execution.target_selection_error = str(exc)
            execution.error_stage = "protocol"
            return execution
        except ValueError as exc:
            execution.capability_error = str(exc)
            execution.error_stage = "configuration"
            return execution
        execution.source_digest = hashlib.sha256(request.source.encode("utf-8")).hexdigest()
        envelope = {"invocation_id": execution.invocation_id, "request": asdict(request), "subject": asdict(subject)}
        execution.request_digest = hashlib.sha256(json.dumps(envelope, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
        root = Path(execution_cwd).resolve()
        executable = resolve_runtime_command(profile.python_executable, root)
        missing = [command for command in profile.required_commands if resolve_runtime_command(command, root) is None]
        if executable is None or missing:
            execution.capability_error = f"verification runtime prerequisites unavailable: {', '.join(([profile.python_executable] if executable is None else []) + missing)}"
            execution.error_stage = "prerequisites"
            return execution
        try:
            snapshot = capture_review_workspace(str(root), subject.head_sha)
            execution.executed_sha = snapshot.head_sha
            parent = _owned_program_parent(root)
        except (OSError, RuntimeError, ValueError) as exc:
            execution.verification_error = str(exc)
            execution.error_stage = "source_before"
            return execution
        owned_root = Path(tempfile.mkdtemp(prefix=f"{execution.invocation_id}-", dir=parent))
        program_root = owned_root / "program"
        runtime_root = owned_root / "runtime"
        program_root.mkdir(mode=0o700)
        runtime_root.mkdir(mode=0o700)
        source_path = program_root / "probe.py"
        source_path.write_bytes(request.source.encode("utf-8"))
        source_path.chmod(0o444)
        environment = dict(os.environ)
        for name, directory in (("HOME", "home"), ("TMPDIR", "tmp"), ("XDG_CACHE_HOME", "cache")):
            path = runtime_root / directory
            path.mkdir(mode=0o700)
            environment[name] = str(path)
        environment.pop("PYTHONPATH", None)
        environment.pop("PYTHONHOME", None)
        execution.command = (executable, "-I", "-B", "-c", _PYTHON_BOOTSTRAP, str(source_path), str(root))
        if hashlib.sha256(source_path.read_bytes()).hexdigest() != execution.source_digest:
            execution.verification_error = "materialized temporary source differs from its admitted digest"
            execution.error_stage = "program_before"
            return execution
        # If the supervisor itself raises without an outcome, launch/completion
        # are unknown. Do not infer no launch or remove its runtime directory.
        execution.started = None
        execution.completed = None
        execution.execution_outcome = "unknown"
        observed = (supervisor or InvocationProcessSupervisor()).run(
            InvocationLaunch(
                invocation_id=invocation_id,
                backend_type="python",
                effective_mode="no-edit",
                purpose=InvocationPurpose.VERIFICATION,
                result_root=root,
                runtime_paths=(runtime_root,),
                runtime_inputs=(source_path,),
                executable=executable,
                arguments=execution.command[1:],
                cwd=root,
                environment=environment,
                prompt_transport=PromptTransport.STDIN,
                prompt="",
                timeout_seconds=profile.timeout_seconds,
                cancellation=cancellation,
                max_output_bytes=MAX_PROBE_OUTPUT_BYTES,
            )
        )
        execution.started, execution.completed = observed.started, observed.completed
        execution.returncode = observed.returncode
        execution.output, execution.stdout_truncated = _safe_probe_output(observed.stdout, observed.stdout_truncated, observed.stdout_complete)
        execution.errors, execution.stderr_truncated = _safe_probe_output(observed.stderr, observed.stderr_truncated, observed.stderr_complete)
        execution.policy_violation = observed.policy_violation
        execution.stdout_complete, execution.stderr_complete = observed.stdout_complete, observed.stderr_complete
        execution.execution_outcome = (
            "timed_out"
            if observed.outcome is InvocationOutcome.TIMED_OUT
            else "interrupted" if observed.outcome is InvocationOutcome.CANCELLED or (observed.returncode is not None and observed.returncode < 0) else "not_started" if observed.started is False else "completed" if observed.completed is True else "unknown"
        )
        execution.success = observed.outcome is InvocationOutcome.SUCCEEDED and observed.completed is True and not observed.policy_violation
        if observed.outcome is InvocationOutcome.PRESTART_UNAVAILABLE:
            execution.capability_error = observed.detail
            execution.error_stage = "policy_or_startup"
        elif execution.execution_outcome in {"timed_out", "interrupted"} or observed.completed is not True:
            execution.error_stage = "execution"
        elif observed.stdout_complete is not True or observed.stderr_complete is not True:
            execution.verification_error = "temporary verification output capture did not reach observed EOF"
            execution.error_stage = "output_capture"
        elif observed.policy_violation:
            execution.verification_error = "program attempted a filesystem mutation outside its declared disposable runtime"
            execution.error_stage = "policy"
        elif "denial observation failed:" in observed.detail:
            execution.capability_error = observed.detail
            execution.error_stage = "policy"
        try:
            if hashlib.sha256(source_path.read_bytes()).hexdigest() != execution.source_digest:
                raise WorkspaceHandoffError("temporary program source changed during execution")
            if review_workspace_changed(snapshot):
                raise WorkspaceHandoffError("admitted source changed during temporary verification")
            execution.final_sha = subject.head_sha
        except (OSError, RuntimeError, ValueError) as exc:
            execution.verification_error = str(exc)
            execution.error_stage = "source_after"
        logger.info("Temporary verification {} on {}#{} at {}: started={} completed={} outcome={} exit={}", execution.invocation_id, subject.repository, subject.pr_number, subject.head_sha, execution.started, execution.completed, execution.execution_outcome, execution.returncode)
        return execution
    except (OSError, RuntimeError, ValueError) as exc:
        execution.verification_error = str(exc)
        execution.error_stage = execution.error_stage or "controller"
        return execution
    finally:
        # Direct completion permits invocation-local cleanup under the existing
        # policy. No sibling, parent, source tree or unconfirmed invocation is removed.
        if owned_root is not None and (execution.completed is True or execution.started is False):
            try:
                shutil.rmtree(owned_root)
            except OSError as exc:
                logger.warning("Temporary verification cleanup failed for {}: {}", execution.invocation_id, exc)
