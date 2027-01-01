"""Linux cgroup-v2 ownership for finite local backend invocations."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import IO, Callable, Optional, Protocol, Sequence

from .local_execution_boundary import EvidenceStatus, LocalExecutionBoundary, uses_direct_process_supervision


class WriterState(str, Enum):
    NOT_STARTED = "not-started"
    ACTIVE = "active"
    STOPPING = "stopping"
    POSITIVELY_STOPPED = "positively-stopped"
    TERMINATION_UNKNOWN = "termination-unknown"
    DIRECT_PROCESS_STOPPED = "direct-process-stopped"


class InvocationOutcome(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed-out"
    CANCELLED = "cancelled"
    PRESTART_UNAVAILABLE = "pre-start-unavailable"


class InvocationPurpose(str, Enum):
    PROVIDER = "provider"
    VERIFICATION = "verification"


class PromptTransport(str, Enum):
    INHERIT = "inherit"
    STDIN = "stdin"


@dataclass(frozen=True)
class PolicyInstallation:
    installed: bool
    detail: str = ""
    establishes_filesystem_enforcement: bool = False
    child_setup: Optional[Callable[[], None]] = field(default=None, compare=False, repr=False)
    denial_monitor: Optional["PolicyDenialMonitor"] = field(default=None, compare=False, repr=False)


class PolicyDenialMonitor(Protocol):
    def attach(self, process: subprocess.Popen[bytes]) -> None: ...

    def pump(self) -> tuple[str, ...]: ...

    @property
    def root_returncode(self) -> Optional[int]: ...


@dataclass(frozen=True)
class InstallationContext:
    invocation_id: str
    backend_type: str
    effective_mode: str
    result_root: Path
    runtime_paths: tuple[Path, ...]
    ownership_path: Path
    protected_paths: tuple[Path, ...] = ()
    runtime_inputs: tuple[Path, ...] = ()
    purpose: InvocationPurpose = InvocationPurpose.PROVIDER


class ExecutionPolicyInstaller(Protocol):
    def install(self, context: InstallationContext) -> PolicyInstallation: ...

    def close(self) -> None: ...


def _default_filesystem_policy() -> ExecutionPolicyInstaller:
    # Keep the platform-specific implementation lazy and avoid a module cycle.
    from .filesystem_confinement import LandlockFilesystemPolicy

    return LandlockFilesystemPolicy()


@dataclass(frozen=True)
class InvocationLaunch:
    invocation_id: str
    backend_type: str
    effective_mode: str
    result_root: Path
    runtime_paths: tuple[Path, ...]
    executable: str
    arguments: tuple[str, ...] = ()
    prompt_transport: PromptTransport = PromptTransport.INHERIT
    prompt: Optional[str] = None
    timeout_seconds: Optional[float] = None
    cancellation: Optional[threading.Event] = None
    cwd: Optional[Path] = None
    environment: Optional[dict[str, str]] = None
    protected_paths: tuple[Path, ...] = ()
    runtime_inputs: tuple[Path, ...] = ()
    purpose: InvocationPurpose = InvocationPurpose.PROVIDER
    max_output_bytes: Optional[int] = None
    stdout_observer: Optional[Callable[[bytes], None]] = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class SupervisedInvocationResult:
    invocation_id: str
    outcome: InvocationOutcome
    writer_state: WriterState
    returncode: Optional[int]
    stdout: str
    stderr: str
    detail: str = ""
    policy_installations: tuple[PolicyInstallation, ...] = ()
    direct_process_complete: bool = False
    started: Optional[bool] = None
    completed: Optional[bool] = None
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    policy_violation: bool = False
    stdout_complete: Optional[bool] = None
    stderr_complete: Optional[bool] = None
    denial_observation_complete: bool = False

    @property
    def writer_complete(self) -> bool:
        return self.writer_state is WriterState.POSITIVELY_STOPPED

    @property
    def lifecycle_complete(self) -> bool:
        return self.writer_complete or self.direct_process_complete

    @property
    def replacement_authorized(self) -> bool:
        """Settlement is necessary but never itself a replacement decision."""
        return False


class CgroupV2Unavailable(RuntimeError):
    pass


@dataclass
class CgroupV2Owner:
    """A delegated cgroup-v2 subtree used as a non-PID ownership identity."""

    root: Path = Path("/sys/fs/cgroup/auto-coder")
    worker_uid: Optional[int] = None
    worker_gid: Optional[int] = None
    confirmation_hook: Optional[Callable[[Path], None]] = None

    def prepare(self, invocation_id: str) -> Path:
        if not invocation_id or invocation_id in {".", ".."} or "/" in invocation_id or "\x00" in invocation_id:
            raise CgroupV2Unavailable("invocation identity is not a safe cgroup component")
        if not Path("/sys/fs/cgroup/cgroup.controllers").is_file() and self.root == Path("/sys/fs/cgroup/auto-coder"):
            raise CgroupV2Unavailable("Linux cgroup v2 is unavailable")
        group: Optional[Path] = None
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            group = self.root / invocation_id
            group.mkdir()
            # Real cgroupfs creates these control files. Their absence also keeps
            # ordinary directories from being mistaken for enforcement.
            for required in ("cgroup.procs", "cgroup.events", "cgroup.kill"):
                if not (group / required).is_file():
                    raise CgroupV2Unavailable(f"delegated cgroup lacks {required}")
            if os.geteuid() != 0 or self.worker_uid in (None, 0) or self.worker_gid is None:
                raise CgroupV2Unavailable("cgroup containment requires a root supervisor and an explicit non-root worker identity")
            root_stat = self.root.stat()
            group_stat = group.stat()
            if root_stat.st_uid != 0 or group_stat.st_uid != 0 or (root_stat.st_mode & 0o022):
                raise CgroupV2Unavailable("cgroup subtree must be root-owned and not writable by worker credentials")
            assert self.worker_uid is not None
            assert self.worker_gid is not None
            membership_controls = (path / "cgroup.procs" for path in self.root.iterdir() if path.is_dir())
            for candidate in (self.root, *membership_controls):
                try:
                    candidate_stat = candidate.stat()
                except FileNotFoundError:
                    if candidate == self.root or candidate.parent == group:
                        raise
                    try:
                        candidate.parent.stat()
                    except FileNotFoundError:
                        # A settled peer may remove its cgroup after enumeration.
                        # Missing shared ancestors or our own group are not peer cleanup.
                        (group / "cgroup.procs").stat()
                        continue
                    raise
                worker_writable = bool(candidate_stat.st_mode & 0o002)
                worker_writable |= candidate_stat.st_uid == self.worker_uid and bool(candidate_stat.st_mode & 0o200)
                worker_writable |= candidate_stat.st_gid == self.worker_gid and bool(candidate_stat.st_mode & 0o020)
                if worker_writable:
                    raise CgroupV2Unavailable("cgroup hierarchy permits worker-controlled membership migration")
            return group
        except CgroupV2Unavailable:
            if group is not None:
                self.discard(group)
            raise
        except (OSError, ValueError) as exc:
            if group is not None:
                self.discard(group)
            raise CgroupV2Unavailable(f"cannot create delegated invocation cgroup: {exc}") from exc

    def child_joiner(self, group: Path) -> Callable[[], None]:
        def join() -> None:
            fd = os.open(group / "cgroup.procs", os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            assert self.worker_uid is not None
            assert self.worker_gid is not None
            os.setgroups([])
            os.setgid(self.worker_gid)
            os.setuid(self.worker_uid)

        return join

    def stop_and_confirm(self, group: Path, deadline: float) -> None:
        try:
            # cgroup.kill is the only supported termination primitive. Numeric
            # PIDs are reusable and therefore cannot be an ownership identity.
            (group / "cgroup.kill").write_text("1")
            while self._populated(group):
                if time.monotonic() >= deadline:
                    raise TimeoutError("owned cgroup termination was not confirmed")
                time.sleep(0.01)
            if self.confirmation_hook is not None:
                self.confirmation_hook(group)
        except (OSError, ValueError, TimeoutError) as exc:
            raise CgroupV2Unavailable(f"authoritative termination confirmation failed: {exc}") from exc

    @staticmethod
    def _populated(group: Path) -> bool:
        values = dict(line.split(maxsplit=1) for line in (group / "cgroup.events").read_text().splitlines())
        if "populated" not in values:
            raise ValueError("cgroup.events has no populated field")
        return values["populated"] != "0"

    @staticmethod
    def discard(group: Path) -> None:
        try:
            group.rmdir()
        except OSError:
            pass


@dataclass
class _OutputCapture:
    limit: Optional[int] = None
    chunks: list[bytes] = field(default_factory=list)
    retained_bytes: int = 0
    truncated: bool = False
    complete: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def append(self, chunk: bytes) -> None:
        with self.lock:
            available = len(chunk) if self.limit is None else max(0, self.limit - self.retained_bytes)
            retained = chunk[:available]
            if retained:
                self.chunks.append(retained)
                self.retained_bytes += len(retained)
            self.truncated |= len(retained) < len(chunk)

    def snapshot(self) -> tuple[str, bool, bool]:
        with self.lock:
            text = b"".join(self.chunks).decode("utf-8", errors="replace")
            encoded = text.encode("utf-8")
            clipped = self.limit is not None and len(encoded) > self.limit
            if clipped:
                text = encoded[: self.limit].decode("utf-8", errors="ignore")
            return text, self.truncated or clipped, self.complete


@dataclass
class InvocationProcessSupervisor:
    owner: CgroupV2Owner = field(default_factory=CgroupV2Owner)
    filesystem_policy_factory: Callable[[], ExecutionPolicyInstaller] = _default_filesystem_policy
    settlement_timeout: float = 5.0
    _states: dict[str, WriterState] = field(default_factory=dict, init=False)
    _retained: dict[str, tuple[subprocess.Popen[bytes], Path]] = field(default_factory=dict, init=False)
    _direct_invocations: set[str] = field(default_factory=set, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def state(self, invocation_id: str) -> WriterState:
        with self._lock:
            return self._states.get(invocation_id, WriterState.NOT_STARTED)

    def _set_state(self, invocation_id: str, state: WriterState) -> None:
        with self._lock:
            self._states[invocation_id] = state

    def run(
        self,
        request: InvocationLaunch,
        *,
        policies: Optional[Sequence[ExecutionPolicyInstaller]] = None,
        boundary: Optional[LocalExecutionBoundary] = None,
    ) -> SupervisedInvocationResult:
        if boundary is not None and (request.invocation_id != boundary.binding.invocation_id or request.backend_type != boundary.backend_type or request.result_root.resolve() != boundary.binding.workspace.resolve() or request.effective_mode != ("editable" if boundary.editable else "no-edit")):
            return self._unavailable(request, "launch does not match its invocation boundary")
        if self.state(request.invocation_id) is not WriterState.NOT_STARTED:
            return self._unavailable(request, "invocation identity has already been used")
        verification = request.purpose is InvocationPurpose.VERIFICATION
        if verification and request.effective_mode != "no-edit":
            return self._unavailable(request, "verification invocations require no-edit mode")
        if request.max_output_bytes is not None and (type(request.max_output_bytes) is not int or request.max_output_bytes <= 0):
            return self._unavailable(request, "output byte limit must be a positive integer")
        direct_mode = verification or uses_direct_process_supervision(request.backend_type, editable=request.effective_mode != "no-edit")
        try:
            if direct_mode:
                if os.geteuid() == 0:
                    return self._unavailable(request, "temporary verification requires a non-root controller identity" if verification else "local Codex requires a non-root controller identity")
                with self._lock:
                    if request.invocation_id in self._direct_invocations:
                        return self._unavailable(request, "invocation identity has already been reserved")
                    self._direct_invocations.add(request.invocation_id)
                # Policy anchor only: never evidence of process containment.
                group = Path(tempfile.mkdtemp(prefix=f"{request.backend_type.lower()}-policy-"))
            else:
                group = self.owner.prepare(request.invocation_id)
        except (CgroupV2Unavailable, OSError) as exc:
            return self._unavailable(request, str(exc))

        def discard_owner() -> None:
            if direct_mode:
                group.rmdir()
            else:
                self.owner.discard(group)

        selected_policies: Sequence[ExecutionPolicyInstaller] = (self.filesystem_policy_factory(),) if policies is None else policies
        context = InstallationContext(
            request.invocation_id,
            request.backend_type,
            request.effective_mode,
            request.result_root,
            request.runtime_paths,
            group,
            request.protected_paths,
            request.runtime_inputs,
            request.purpose,
        )
        installations: list[PolicyInstallation] = []
        for policy in selected_policies:
            try:
                installed = policy.install(context)
            except Exception as exc:
                installed = PolicyInstallation(False, f"policy installation raised: {exc}")
            installations.append(installed)
            if not installed.installed:
                for prepared_policy in selected_policies:
                    close = getattr(prepared_policy, "close", None)
                    if close is not None:
                        close()
                discard_owner()
                return self._unavailable(request, installed.detail or "policy installation failed", tuple(installations))
        if not any(item.establishes_filesystem_enforcement for item in installations):
            for prepared_policy in selected_policies:
                close = getattr(prepared_policy, "close", None)
                if close is not None:
                    close()
            discard_owner()
            return self._unavailable(request, "filesystem enforcement was not installed", tuple(installations))

        stdin = subprocess.PIPE if request.prompt_transport is PromptTransport.STDIN else None
        child_setups = tuple(item.child_setup for item in installations if item.child_setup is not None)

        def prepare_child() -> None:
            if not direct_mode:
                self.owner.child_joiner(group)()
            for setup in child_setups:
                setup()

        start = time.monotonic()
        try:
            process = subprocess.Popen(
                [request.executable, *request.arguments],
                cwd=request.cwd,
                env=request.environment,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                preexec_fn=prepare_child,
                start_new_session=verification,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            for policy in selected_policies:
                close = getattr(policy, "close", None)
                if close is not None:
                    close()
            discard_owner()
            return self._unavailable(request, f"owned launch failed: {exc}", tuple(installations))
        for policy in selected_policies:
            close = getattr(policy, "close", None)
            if close is not None:
                close()
        if boundary is not None and any(item.establishes_filesystem_enforcement for item in installations):
            boundary.record_filesystem_enforcement(request.invocation_id, EvidenceStatus.ESTABLISHED)

        monitors = tuple(item.denial_monitor for item in installations if item.denial_monitor is not None)
        try:
            for monitor in monitors:
                monitor.attach(process)
        except (OSError, RuntimeError) as exc:
            # A monitor may fail after Popen. Preserve the actual launch and
            # observed cleanup instead of deriving "never started" from an enum.
            state = WriterState.TERMINATION_UNKNOWN
            cleanup_detail = ""
            try:
                if direct_mode:
                    process.kill()
                    for monitor in monitors:
                        terminate = getattr(monitor, "terminate_remaining", None)
                        if terminate is not None:
                            terminate()
                else:
                    self.owner.stop_and_confirm(group, time.monotonic() + self.settlement_timeout)
                process.wait(timeout=self.settlement_timeout)
                state = WriterState.DIRECT_PROCESS_STOPPED if direct_mode else WriterState.POSITIVELY_STOPPED
                discard_owner()
            except (OSError, RuntimeError, subprocess.TimeoutExpired) as cleanup_error:
                cleanup_detail = f"; cleanup unconfirmed: {cleanup_error}"
                with self._lock:
                    self._retained[request.invocation_id] = (process, group)
            self._set_state(request.invocation_id, state)
            if boundary is not None:
                boundary.record_filesystem_enforcement(request.invocation_id, EvidenceStatus.FAILED)
            return self._unavailable(
                request,
                f"denial observation unavailable: {exc}{cleanup_detail}",
                tuple(installations),
                started=True,
                completed=True if process.returncode is not None else None,
                returncode=process.returncode,
                writer_state=state,
            )

        self._set_state(request.invocation_id, WriterState.ACTIVE)
        stdout_chunks = _OutputCapture(request.max_output_bytes)
        stderr_chunks = _OutputCapture(request.max_output_bytes)
        readers = [
            self._start_reader(process.stdout, stdout_chunks) if request.stdout_observer is None else self._start_reader(process.stdout, stdout_chunks, observer=request.stdout_observer),
            self._start_reader(process.stderr, stderr_chunks),
        ]
        input_writer = self._start_writer(process.stdin, (request.prompt or "").encode("utf-8"))
        outcome = InvocationOutcome.FAILED
        monitor_failures: list[str] = []
        policy_denials: list[str] = []

        def provider_running() -> bool:
            if monitors:
                try:
                    for monitor in monitors:
                        for denial in monitor.pump():
                            policy_denials.append(denial)
                            if boundary is not None:
                                boundary.report_policy_violation(request.invocation_id, denial)
                except (OSError, RuntimeError) as exc:
                    monitor_failures.append(str(exc))
                    if boundary is not None:
                        boundary.record_filesystem_enforcement(request.invocation_id, EvidenceStatus.FAILED)
                    return False
                return any(monitor.root_returncode is None for monitor in monitors)
            return process.poll() is None

        # Short syscalls can stop a tracee just after the monitor drains ready
        # stops. Reuse OpenCode's shorter sleep for monitored direct Codex runs.
        backend = request.backend_type.lower()
        poll_interval = 0.001 if direct_mode and (backend == "opencode" or (backend == "codex" and monitors)) else 0.01
        while provider_running():
            if request.cancellation is not None and request.cancellation.is_set():
                outcome = InvocationOutcome.CANCELLED
                break
            if request.timeout_seconds is not None and time.monotonic() - start >= request.timeout_seconds:
                outcome = InvocationOutcome.TIMED_OUT
                break
            time.sleep(poll_interval)
        else:
            monitored_returncode = next((monitor.root_returncode for monitor in monitors if monitor.root_returncode is not None), None)
            if monitored_returncode is not None:
                process.returncode = monitored_returncode
            outcome = InvocationOutcome.SUCCEEDED if process.returncode == 0 else InvocationOutcome.FAILED
        if monitor_failures:
            outcome = InvocationOutcome.FAILED

        self._set_state(request.invocation_id, WriterState.STOPPING)
        detail = f"denial observation failed: {monitor_failures[0]}" if monitor_failures else ""
        try:
            if direct_mode:
                # Only unreaped direct/traced children are addressed. This
                # cleanup is best effort and never certifies all descendants.
                if process.returncode is None:
                    if verification:
                        # This is a still-owned unreaped group leader; known
                        # traced children are also cleaned below without claiming
                        # that every detached descendant has terminated.
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                for monitor in monitors:
                    terminate = getattr(monitor, "terminate_remaining", None)
                    if terminate is not None:
                        for denial in terminate():
                            policy_denials.append(denial)
                            if boundary is not None:
                                boundary.report_policy_violation(request.invocation_id, denial)
            else:
                self.owner.stop_and_confirm(group, time.monotonic() + self.settlement_timeout)
            if monitors:
                monitor_deadline = time.monotonic() + self.settlement_timeout
                while any(monitor.root_returncode is None for monitor in monitors) and time.monotonic() < monitor_deadline:
                    for monitor in monitors:
                        for denial in monitor.pump():
                            policy_denials.append(denial)
                            if boundary is not None:
                                boundary.report_policy_violation(request.invocation_id, denial)
                    time.sleep(0.01)
                monitored_returncode = next((monitor.root_returncode for monitor in monitors if monitor.root_returncode is not None), None)
                if monitored_returncode is not None:
                    process.returncode = monitored_returncode
            process.wait(timeout=self.settlement_timeout)
            writer_state = WriterState.DIRECT_PROCESS_STOPPED if direct_mode else WriterState.POSITIVELY_STOPPED
            discard_owner()
            if boundary is not None:
                if direct_mode:
                    boundary.record_direct_process_completion(request.invocation_id)
                else:
                    boundary.record_writer_completion(request.invocation_id)
        except (CgroupV2Unavailable, OSError, subprocess.TimeoutExpired) as exc:
            writer_state = WriterState.TERMINATION_UNKNOWN
            detail = str(exc)
            with self._lock:
                self._retained[request.invocation_id] = (process, group)
        self._set_state(request.invocation_id, writer_state)
        disconnect_observer = None
        if boundary is not None:
            if outcome is InvocationOutcome.SUCCEEDED and writer_state in (WriterState.POSITIVELY_STOPPED, WriterState.DIRECT_PROCESS_STOPPED):
                boundary.record_backend_success(request.invocation_id)
                boundary.record_violation_observation(request.invocation_id)
            else:
                if request.backend_type == "codex-exec-cloud" and request.purpose is InvocationPurpose.PROVIDER and writer_state is WriterState.DIRECT_PROCESS_STOPPED and outcome is InvocationOutcome.FAILED and process.returncode == 1 and not (detail or policy_denials):
                    from .codex_exec_cloud_progress import CloudStartObserver, cloud_disconnect

                    if isinstance(request.stdout_observer, CloudStartObserver) and request.stdout_observer.allow_recovery:
                        disconnect_observer = request.stdout_observer
                if disconnect_observer is None:
                    boundary.record_backend_failure(request.invocation_id, detail or outcome.value)
        if writer_state in (WriterState.POSITIVELY_STOPPED, WriterState.DIRECT_PROCESS_STOPPED):
            for thread in (*readers, input_writer):
                if thread is not None:
                    thread.join(timeout=self.settlement_timeout)
        stdout, stdout_truncated, stdout_complete = stdout_chunks.snapshot()
        stderr, stderr_truncated, stderr_complete = stderr_chunks.snapshot()
        if boundary is not None and disconnect_observer is not None:
            # Keep the failed command result. BackendManager records success
            # only after the client verifies and imports the original answer.
            if stdout_complete and stderr_complete and not (stdout_truncated or stderr_truncated) and disconnect_observer.seen and not (disconnect_observer.invalid or disconnect_observer.error or disconnect_observer.buffer.strip()) and cloud_disconnect(stderr):
                disconnect_observer.settled_disconnect = True
                boundary.record_violation_observation(request.invocation_id)
            else:
                boundary.record_backend_failure(request.invocation_id, outcome.value)
        if direct_mode:
            detail = "\n".join(filter(None, (detail, f"{request.backend_type} direct-process completion policy; descendant termination is unproven")))
        detail = "\n".join(part for part in (detail, *dict.fromkeys(policy_denials)) if part)
        return SupervisedInvocationResult(
            request.invocation_id,
            outcome,
            writer_state,
            process.returncode,
            stdout,
            stderr,
            detail,
            tuple(installations),
            writer_state is WriterState.DIRECT_PROCESS_STOPPED,
            started=True,
            completed=True if process.returncode is not None else None,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
            policy_violation=bool(policy_denials),
            stdout_complete=stdout_complete,
            stderr_complete=stderr_complete,
            denial_observation_complete=bool(monitors) and not monitor_failures and outcome in (InvocationOutcome.SUCCEEDED, InvocationOutcome.FAILED),
        )

    def authorize_replacement(self, predecessor: SupervisedInvocationResult, *, controller_decision: bool) -> bool:
        return controller_decision and predecessor.lifecycle_complete and self.state(predecessor.invocation_id) in (WriterState.POSITIVELY_STOPPED, WriterState.DIRECT_PROCESS_STOPPED)

    def settle_retained(self, invocation_id: str) -> bool:
        """Retry authoritative cleanup without converting the original outcome."""
        with self._lock:
            if invocation_id in self._direct_invocations:
                return False  # Never route unknown direct completion into cgroup cleanup.
            retained = self._retained.get(invocation_id)
        if retained is None:
            return self.state(invocation_id) is WriterState.POSITIVELY_STOPPED
        process, group = retained
        try:
            self.owner.stop_and_confirm(group, time.monotonic() + self.settlement_timeout)
            process.wait(timeout=self.settlement_timeout)
        except (CgroupV2Unavailable, subprocess.TimeoutExpired):
            return False
        self.owner.discard(group)
        with self._lock:
            self._retained.pop(invocation_id, None)
            self._states[invocation_id] = WriterState.POSITIVELY_STOPPED
        return True

    @staticmethod
    def _start_reader(stream: Optional[IO[bytes]], chunks: _OutputCapture, observer: Optional[Callable[[bytes], None]] = None) -> Optional[threading.Thread]:
        if stream is None:
            return None

        def read() -> None:
            try:
                while chunk := os.read(stream.fileno(), 65536):
                    chunks.append(chunk)
                    if observer is not None:
                        observer(chunk)
                with chunks.lock:
                    chunks.complete = True
            except OSError:
                pass
            finally:
                stream.close()

        thread = threading.Thread(target=read, name="invocation-output-reader", daemon=True)
        thread.start()
        return thread

    @staticmethod
    def _start_writer(stream: Optional[IO[bytes]], prompt: bytes) -> Optional[threading.Thread]:
        if stream is None:
            return None

        def write() -> None:
            try:
                stream.write(prompt)
                stream.flush()
            except (BrokenPipeError, OSError):
                pass
            finally:
                try:
                    stream.close()
                except OSError:
                    pass

        thread = threading.Thread(target=write, name="invocation-prompt-writer", daemon=True)
        thread.start()
        return thread

    def _unavailable(
        self,
        request: InvocationLaunch,
        detail: str,
        installations: tuple[PolicyInstallation, ...] = (),
        *,
        started: bool = False,
        completed: Optional[bool] = False,
        returncode: Optional[int] = None,
        writer_state: WriterState = WriterState.NOT_STARTED,
    ) -> SupervisedInvocationResult:
        return SupervisedInvocationResult(
            request.invocation_id,
            InvocationOutcome.PRESTART_UNAVAILABLE,
            writer_state,
            returncode,
            "",
            "",
            detail,
            installations,
            direct_process_complete=writer_state is WriterState.DIRECT_PROCESS_STOPPED,
            started=started,
            completed=completed,
        )
