"""Prepare one configured native test environment inside its live review binding."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import TypedDict, Unpack
from weakref import WeakSet

from .automation_config import AutomationConfig
from .editable_review import ReviewChangesProduced, ReviewWorkspaceSnapshot, assert_review_workspace_unchanged, require_review_workspace_binding
from .native_test_recovery import NativeRecoveryRequest
from .utils import CommandExecutor, CommandProcessObservation
from .validation_runners import (
    DynamicCheckExecution,
    ResolvedValidationTarget,
    RunnerPreparationMetadata,
    RunnerPreparationStage,
    ValidationRunnerProfile,
    ValidationTargetError,
    effective_validation_runner_profiles,
    missing_preparation_commands,
    missing_runner_commands,
    resolve_runtime_command,
    resolve_validation_target,
    validation_runner_configuration_digest,
    validation_runner_profile_digest,
)
from .worktree_utils import WorkspaceHandoffError


class _ReceiptChanges(TypedDict, total=False):
    status: str
    stage: str
    observations: tuple[RunnerPreparationStage, ...]
    request_digest: str
    source_digest: str
    reused: bool
    diagnostic: str


class _StageChanges(TypedDict, total=False):
    started: bool | None
    completed: bool | None
    returncode: int | None
    outcome: str
    head_before: str | None
    head_after: str | None
    fences_intact: bool | None


@dataclass
class NativeTestPreparationSession:
    """Ephemeral setup ownership; persisted receipts never populate this state."""

    prepared: dict[str, ReviewWorkspaceSnapshot] = field(default_factory=dict)
    attempted: set[str] = field(default_factory=set)


@dataclass(eq=False, frozen=True)
class NativeTestReadiness:
    """Single-launch readiness owned by one live controller review binding."""

    request: NativeRecoveryRequest
    config: AutomationConfig
    snapshot: ReviewWorkspaceSnapshot
    target: ResolvedValidationTarget
    preparation: RunnerPreparationMetadata
    session: NativeTestPreparationSession


@dataclass
class NativeRecoveryPreparation:
    """Observed recheck facts, separate from permission to execute the test."""

    execution: DynamicCheckExecution = field(default_factory=DynamicCheckExecution)
    readiness: NativeTestReadiness | None = None


# A saved dataclass or copied receipt is never a minted live preparation. This
# registry provides process-local ownership; the attempt store owns scheduling.
_LIVE_READINESS: WeakSet[NativeTestReadiness] = WeakSet()
_READINESS_LOCK = Lock()


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()


def _valid_argv(argv: tuple[str, ...] | None) -> bool:
    return isinstance(argv, tuple) and bool(argv) and all(isinstance(arg, str) and bool(arg) and arg == arg.strip() and not any(ord(character) < 32 or ord(character) == 127 for character in arg) for arg in argv)


def prepare_native_test(
    config: AutomationConfig,
    target: ResolvedValidationTarget,
    profiles: tuple[ValidationRunnerProfile, ...],
    root: Path,
    expected_head: str,
    execution: DynamicCheckExecution,
    session: NativeTestPreparationSession | None = None,
) -> bool:
    """Require observed setup/check completion and current fences before launch.

    Test execution fields remain untouched. Source exceptions retain both the
    workspace exception contract and the operation facts observed before refusal.
    """
    session = session if session is not None else NativeTestPreparationSession()
    profile = target.profile
    receipt = RunnerPreparationMetadata(
        profile_name=profile.name,
        profile_digest=validation_runner_profile_digest(profile),
        configuration_digest=validation_runner_configuration_digest(profiles),
        requested_target=target.requested_target,
        translated_target=target.translated_target,
        command=target.command,
        workspace_root=str(root),
        expected_sha=expected_head.lower(),
    )
    snapshot: ReviewWorkspaceSnapshot | None = None
    active_stage: RunnerPreparationStage | None = None

    def retain(**changes: Unpack[_ReceiptChanges]) -> None:
        nonlocal receipt
        receipt = replace(receipt, **changes)
        execution.preparation = receipt

    def identify_request() -> None:
        identity = {
            "profile_digest": receipt.profile_digest,
            "configuration_digest": receipt.configuration_digest,
            "requested_target": target.requested_target,
            "translated_target": target.translated_target,
            "command": target.command,
            "workspace_root": str(root),
            "workspace_identity": snapshot.root_identity if snapshot is not None else None,
            "expected_sha": expected_head.lower(),
            "source_digest": receipt.source_digest,
        }
        retain(request_digest=_digest(identity))

    def observe_stage(**changes: Unpack[_StageChanges]) -> None:
        nonlocal active_stage
        assert active_stage is not None
        active_stage = replace(active_stage, **changes)
        retain(observations=(*receipt.observations[:-1], active_stage))

    def fence(stage: str, *, after: bool = False) -> None:
        """Recheck source/revision even after an unsuccessful command."""
        retain(stage=stage)
        try:
            bound = require_review_workspace_binding(root, expected_head)
            if snapshot is not None and bound is not snapshot:
                raise WorkspaceHandoffError("native test preparation binding changed during the request")
            head = CommandExecutor.run_command(["git", "rev-parse", "HEAD"], cwd=str(root), timeout=profile.timeout_seconds)
            observed_head = head.stdout.strip().lower() if head.success and head.stdout.strip() else None
            if active_stage is not None:
                if after:
                    observe_stage(head_after=observed_head)
                else:
                    observe_stage(head_before=observed_head)
            if observed_head != expected_head.lower():
                raise WorkspaceHandoffError(f"native test preparation HEAD is unavailable or changed: expected {expected_head}, found {observed_head or 'unavailable'}")
            assert_review_workspace_unchanged()
            if active_stage is not None and after:
                observe_stage(fences_intact=True)
        except (ReviewChangesProduced, WorkspaceHandoffError, OSError, RuntimeError) as exc:
            if active_stage is not None:
                observe_stage(fences_intact=False)
            retain(status="source_rejected", diagnostic=str(exc))
            setattr(exc, "dynamic_check_execution", execution)
            if isinstance(exc, (ReviewChangesProduced, WorkspaceHandoffError)):
                raise
            rejected = WorkspaceHandoffError(str(exc))
            setattr(rejected, "dynamic_check_execution", execution)
            raise rejected from exc

    def revalidate_target() -> bool:
        try:
            current_profiles = effective_validation_runner_profiles(config)
            if validation_runner_configuration_digest(current_profiles) != receipt.configuration_digest:
                retain(status="configuration_error", stage="configuration", diagnostic="effective runner configuration changed during preparation")
                return False
            current_target = resolve_validation_target(target.requested_target, root, current_profiles)
        except ValidationTargetError as exc:
            retain(status="target_rejected", stage="target", diagnostic=str(exc))
            return False
        except ValueError as exc:
            retain(status="configuration_error", stage="configuration", diagnostic=str(exc))
            return False
        except (OSError, RuntimeError) as exc:
            retain(status="target_rejected", stage="target", diagnostic=str(exc))
            return False
        if current_target != target:
            retain(status="target_rejected", stage="target", diagnostic="selected target or translated runner command changed during preparation")
            return False
        return True

    def missing_commands(stage: str) -> bool:
        nonlocal active_stage
        active_stage = RunnerPreparationStage(stage=stage)
        retain(stage=stage, observations=(*receipt.observations, active_stage))
        fence(stage)
        unavailable = False
        try:
            missing = missing_preparation_commands(profile, root) if stage == "prerequisites" else missing_runner_commands(profile, root)
            if missing:
                retain(status="unavailable", diagnostic=f"{stage} requires unavailable executables: {', '.join(missing)}")
                unavailable = True
        except (OSError, RuntimeError) as exc:
            retain(status="unknown", diagnostic=f"{stage} executable lookup failed: {exc}")
            unavailable = True
        finally:
            fence(stage, after=True)
        if not revalidate_target():
            return True
        return unavailable

    def run_stage(stage: str, argv: tuple[str, ...]) -> bool:
        nonlocal active_stage
        active_stage = RunnerPreparationStage(stage=stage, command=argv)
        retain(stage=stage, observations=(*receipt.observations, active_stage))
        fence(stage)
        if not revalidate_target():
            return False
        result = None
        interrupted: BaseException | None = None
        try:
            if resolve_runtime_command(argv[0], root) is None:
                retain(status="unavailable", diagnostic=f"{stage} executable is unavailable: {argv[0]}")
            else:
                # Both fixed commands use the same bounded executor and cwd as
                # the exact native test. Reviewer text is never interpolated.
                result = CommandExecutor.run_command(list(argv), timeout=profile.timeout_seconds, cwd=str(root), env_overrides={"INSIDE_TARGET_EXECUTION": "true"})
                process_observation = result.process_observation
                if isinstance(process_observation, CommandProcessObservation):
                    observe_stage(started=process_observation.started, completed=process_observation.completed, returncode=process_observation.returncode, outcome=process_observation.outcome)
                else:
                    observe_stage(started=None, completed=None, returncode=None, outcome="unknown")
        except BaseException as exc:
            observe_stage(started=None, completed=None, returncode=None, outcome="unknown")
            retain(status="interrupted" if not isinstance(exc, Exception) else "unknown", diagnostic=f"{stage} command did not return an observed process result: {exc}")
            if not isinstance(exc, Exception):
                interrupted = exc
        finally:
            fence(stage, after=True)
        if interrupted is not None:
            setattr(interrupted, "dynamic_check_execution", execution)
            raise interrupted
        if not revalidate_target():
            return False
        if result is None:
            return False
        observation = active_stage
        assert observation is not None
        if observation.outcome == "timed_out":
            retain(status="timed_out", diagnostic=f"{stage} exceeded the configured command timeout")
        elif observation.outcome == "interrupted" or (observation.returncode is not None and observation.returncode < 0):
            retain(status="interrupted", diagnostic=f"{stage} was interrupted (observed exit={observation.returncode})")
        elif observation.started is not True or observation.completed is not True or observation.outcome != "completed" or type(observation.returncode) is not int or observation.returncode != result.returncode:
            retain(status="unknown", diagnostic=f"{stage} has no consistent observed normal completion")
        elif observation.returncode != 0:
            retain(status="unavailable", diagnostic=f"{stage} completed with nonzero exit={observation.returncode}")
        else:
            return True
        return False

    identify_request()
    if not _valid_argv(profile.prepare_argv) or not _valid_argv(profile.readiness_argv):
        retain(status="configuration_error", stage="configuration", diagnostic="preparation requires a pair of fixed nonempty prepare_argv and readiness_argv arrays")
        return False
    try:
        snapshot = require_review_workspace_binding(root, expected_head)
    except (WorkspaceHandoffError, OSError, RuntimeError) as exc:
        retain(status="source_rejected", stage="binding", diagnostic=str(exc))
        return False
    retain(source_digest=_digest([(item.relative_path, item.checksum, item.mode, item.symlink, item.link_target.hex()) for item in snapshot.files]))
    identify_request()
    fence("binding")
    if not revalidate_target():
        return False
    if target.requested_target != "all":
        selected_path = (root / target.requested_target.split("::", 1)[0]).resolve()
        if selected_path.is_file() and selected_path.relative_to(root).as_posix() not in {item.relative_path for item in snapshot.files}:
            retain(status="source_rejected", stage="target", diagnostic="selected test input is not part of the admitted source snapshot")
            return False
    reuse_key = _digest((receipt.profile_digest, receipt.configuration_digest, str(root), snapshot.root_identity, expected_head.lower(), receipt.source_digest, id(snapshot)))
    reuse = session.prepared.get(reuse_key) is snapshot
    retain(reused=reuse)
    # Host prerequisites are required even when a prior successful setup exists.
    if missing_commands("prerequisites"):
        session.prepared.pop(reuse_key, None)
        return False
    if not reuse:
        if reuse_key in session.attempted:
            retain(status="unknown", stage="prepare", diagnostic="preparation was already attempted for this live workspace and configuration")
            return False
        session.attempted.add(reuse_key)
        if not run_stage("prepare", profile.prepare_argv or ()):
            return False
    if not run_stage("readiness", profile.readiness_argv or ()):
        session.prepared.pop(reuse_key, None)
        return False
    if missing_commands("runner"):
        session.prepared.pop(reuse_key, None)
        return False
    fence("launch")
    if not revalidate_target():
        session.prepared.pop(reuse_key, None)
        return False
    retain(status="ready", stage="ready", diagnostic="")
    session.prepared[reuse_key] = snapshot
    return True


def _recovery_target_matches(request: NativeRecoveryRequest, target: ResolvedValidationTarget, profiles: tuple[ValidationRunnerProfile, ...]) -> bool:
    return (
        target.profile.prepare_argv is not None
        and target.profile.readiness_argv is not None
        and validation_runner_profile_digest(target.profile) == request.profile_digest
        and validation_runner_configuration_digest(profiles) == request.configuration_digest
        and target.requested_target == request.requested_target
        and target.translated_target == request.translated_target
        and target.command == request.command
    )


def prepare_native_recovery(request: NativeRecoveryRequest, config: AutomationConfig, execution_cwd: str) -> NativeRecoveryPreparation:
    """Recheck only the exact reserved request without starting its test."""
    execution = DynamicCheckExecution(requested_target=request.requested_target, started=False, completed=False, execution_outcome="not_started")
    outcome = NativeRecoveryPreparation(execution=execution)
    root = Path(execution_cwd).resolve()
    try:
        profiles = effective_validation_runner_profiles(config)
        target = resolve_validation_target(request.requested_target, root, profiles)
        if not request.is_complete or not _recovery_target_matches(request, target, profiles):
            execution.verification_error = "The saved native request does not match the current runner configuration or target"
            execution.error_stage = "recovery_admission"
            return outcome
        snapshot = require_review_workspace_binding(root, request.head_sha)
        execution.profile_name = target.profile.name
        execution.command = target.command
        session = NativeTestPreparationSession()
        if not prepare_native_test(config, target, profiles, root, request.head_sha, execution, session):
            return outcome
        assert execution.preparation is not None
        readiness = NativeTestReadiness(request, config, snapshot, target, execution.preparation, session)
        _LIVE_READINESS.add(readiness)
        outcome.readiness = readiness
        return outcome
    except (ReviewChangesProduced, WorkspaceHandoffError) as exc:
        setattr(exc, "dynamic_check_execution", execution)
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        execution.verification_error = str(exc)
        execution.error_stage = "recovery_admission"
        return outcome


def validate_native_recovery_readiness(request: NativeRecoveryRequest, readiness: NativeTestReadiness) -> bool:
    """Reconfirm a real preparation in its original still-live binding."""
    if not isinstance(readiness, NativeTestReadiness) or readiness not in _LIVE_READINESS or request != readiness.request:
        return False

    def refuse() -> bool:
        # Restoring the old configuration/source does not revive a handle whose
        # live binding was already rejected during this single-use operation.
        _LIVE_READINESS.discard(readiness)
        return False

    try:
        snapshot = require_review_workspace_binding(readiness.snapshot.root, request.head_sha)
        if snapshot is not readiness.snapshot:
            return refuse()
        assert_review_workspace_unchanged()
        profiles = effective_validation_runner_profiles(readiness.config)
        target = resolve_validation_target(request.requested_target, snapshot.root, profiles)
        if target != readiness.target or not _recovery_target_matches(request, target, profiles):
            return refuse()
        if missing_preparation_commands(target.profile, snapshot.root) or missing_runner_commands(target.profile, snapshot.root):
            return refuse()
        if readiness.preparation.status != "ready" or readiness.preparation.expected_sha != request.head_sha.lower():
            return refuse()
        return True
    except (ValueError, OSError, RuntimeError):
        return refuse()


def consume_native_recovery_readiness(request: NativeRecoveryRequest, readiness: NativeTestReadiness) -> bool:
    """Spend the ephemeral launch handle immediately before native execution."""
    if not validate_native_recovery_readiness(request, readiness):
        return False
    with _READINESS_LOCK:
        if readiness not in _LIVE_READINESS:
            return False
        _LIVE_READINESS.remove(readiness)
        return True
