"""Configured repository-native runners for reviewer-requested checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, cast

from .security_utils import redact_string

if TYPE_CHECKING:
    from .automation_config import AutomationConfig

SelectorKind = Literal["none", "pytest"]
SelectionKind = Literal["none", "pytest", "vitest"]


@dataclass(frozen=True)
class ValidationRunnerProfile:
    """An operator-selected command and its accepted target language."""

    name: str
    argv: tuple[str, ...]
    target_root: str
    suffixes: tuple[str, ...]
    argument_base: str
    selector_kind: SelectorKind
    selection_kind: SelectionKind
    timeout_seconds: int
    required_commands: tuple[str, ...]
    aggregate: bool = False
    prepare_argv: tuple[str, ...] | None = None
    readiness_argv: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ResolvedValidationTarget:
    profile: ValidationRunnerProfile
    requested_target: str
    translated_target: str | None
    command: tuple[str, ...]


@dataclass(frozen=True)
class RunnerPreparationStage:
    """Observed setup process facts, never a selected test's receipt."""

    stage: str = ""
    command: tuple[str, ...] = ()
    started: bool | None = False
    completed: bool | None = False
    returncode: int | None = None
    outcome: str = "not_started"
    head_before: str | None = None
    head_after: str | None = None
    fences_intact: bool | None = None


@dataclass(frozen=True)
class RunnerPreparationMetadata:
    """Non-authorizing evidence for one controller-owned preparation request.

    Identity digests cover the complete values before display clipping. A saved
    ready receipt is historical evidence, not authority to reuse another setup.
    """

    profile_name: str = ""
    profile_digest: str = ""
    configuration_digest: str = ""
    request_digest: str = ""
    requested_target: str = ""
    translated_target: str | None = None
    command: tuple[str, ...] = ()
    workspace_root: str = ""
    expected_sha: str = ""
    source_digest: str = ""
    status: str = "not_started"
    stage: str = "binding"
    observations: tuple[RunnerPreparationStage, ...] = ()
    reused: bool = False
    diagnostic: str = ""
    metadata_truncated: bool = False
    command_omitted_count: int = 0


@dataclass(frozen=True)
class ProbeCandidateObservation:
    """Bounded historical observations only. No source, output, handle or grant."""

    invocation_id: str
    head_sha: str
    attempt_id: str | None = None
    review_id: str | None = None
    source_digest: str | None = None
    declaration_digest: str | None = None
    context_digest: str | None = None
    snapshot_digest: str | None = None
    runtime_digest: str | None = None
    profile_digest: str | None = None
    configuration_digest: str | None = None
    classifier_digest: str | None = None
    policy_digest: str | None = None
    question_digest: str | None = None
    threshold_digest: str | None = None
    report_digest: str | None = None
    corpus_digest: str | None = None
    assessment_id: str | None = None
    requested_model: str | None = None
    reported_model: str | None = None
    thresholds: tuple[tuple[str, float], ...] = ()
    probabilities: tuple[tuple[str, float | None], ...] = ()
    classification: str | None = None
    classification_reason: str | None = None
    non_execution_reason: str | None = None
    preparation_started: bool | None = False
    release_attempted: bool | None = False
    generated_started: bool | None = False
    inputs_verified: bool | None = None
    limits_verified: bool | None = None
    limit_denied: bool | None = None
    settled: bool | None = None
    usable: bool | None = None
    adjudication_status: str = "not_requested"


@dataclass(frozen=True)
class ProbeCandidateRecord:
    """One submission inside the controller's episode, never a permission to run it."""

    candidate_id: str
    parent_id: str
    admission: ProbeCandidateObservation | None = None
    started: bool | None = None
    completed: bool | None = None
    returncode: int | None = None


@dataclass(frozen=True)
class ProbeEpisodeObservation:
    """Read-only diagnostic state. Absent budgets and interrupted episodes stay unknown."""

    episode_id: str = ""
    repository: str = ""
    pr_number: int | None = None
    attempt_id: str | None = None
    review_id: str | None = None
    head_sha: str = ""
    base_sha: str = ""
    validation_snapshot: str = ""
    requirement_ids: tuple[str, ...] = ()
    behavior_digest: str = ""
    candidates: tuple[ProbeCandidateRecord, ...] = ()
    first_non_start_reason: str = ""
    recovery_consumed: bool | None = None
    execution_consumed: bool | None = None
    alternative_id: str = ""
    alternative_parent: str = ""
    alternative_method: str = ""
    native_target_digest: str = ""
    alternative_outcome: str = ""
    started: bool | None = None
    completed: bool | None = None
    returncode: int | None = None
    adjudication_status: str = "not_requested"
    evidence_accepted: bool | None = None
    evidence_digest: str = ""
    disposition: str = "unknown"
    terminal_reason: str = ""


@dataclass
class DynamicCheckExecution:
    """Observed execution facts, separate from a semantic review verdict.

    ``completed`` means termination of the direct process was observed, including
    a killed/reaped process. ``execution_outcome`` distinguishes timeout or
    interruption from normal completion. Unknown producer facts remain None.
    """

    success: bool = False
    output: str = ""
    errors: str = ""
    executed_sha: str | None = None
    verification_error: str | None = None
    target_selection_error: str | None = None
    capability_error: str | None = None
    profile_name: str | None = None
    requested_target: str | None = None
    command: tuple[str, ...] = ()
    started: bool | None = None
    completed: bool | None = None
    returncode: int | None = None
    execution_outcome: str = "unknown"
    error_stage: str | None = None
    final_sha: str | None = None
    execution_kind: str = "test"
    invocation_id: str | None = None
    source_digest: str | None = None
    request_digest: str | None = None
    repository: str | None = None
    pr_number: int | None = None
    base_sha: str | None = None
    validation_snapshot: str | None = None
    requirement_ids: tuple[str, ...] = ()
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_complete: bool | None = None
    stderr_complete: bool | None = None
    policy_violation: bool | None = False
    preparation: RunnerPreparationMetadata | None = None
    probe: ProbeCandidateObservation | None = None
    episode: ProbeEpisodeObservation | None = None


@dataclass(frozen=True)
class VerificationExecutionMetadata:
    """Controller facts safe to retain without source or subprocess output."""

    profile_name: str | None = None
    requested_target: str | None = None
    command: tuple[str, ...] = ()
    executed_sha: str | None = None
    final_sha: str | None = None
    started: bool | None = None
    completed: bool | None = None
    returncode: int | None = None
    execution_outcome: str = "unknown"
    error_stage: str | None = None
    execution_kind: str = "test"
    invocation_id: str | None = None
    source_digest: str | None = None
    request_digest: str | None = None
    repository: str | None = None
    pr_number: int | None = None
    base_sha: str | None = None
    validation_snapshot: str | None = None
    requirement_ids: tuple[str, ...] = ()
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    stdout_complete: bool | None = None
    stderr_complete: bool | None = None
    policy_violation: bool | None = False
    verification_phase: str = ""
    adjudication_status: str = ""
    metadata_truncated: bool = False
    command_omitted_count: int = 0
    preparation: RunnerPreparationMetadata | None = None
    probe: ProbeCandidateObservation | None = None
    episode: ProbeEpisodeObservation | None = None
    # Retain the origin even if a partial write drops the nested evidence.
    probe_episode_id: str = ""


def original_probe_adjudicated(receipt: VerificationExecutionMetadata) -> bool:
    """Reject contradictory retained PASS claims. This never authorizes execution."""
    from .probe_safety_classifier import PREDICATES, Reason

    candidate = receipt.probe
    completed = (
        receipt.execution_kind == "probe"
        and receipt.verification_phase == "adjudication"
        and receipt.adjudication_status == "completed"
        and receipt.execution_outcome == "completed"
        and receipt.started is True
        and receipt.completed is True
        and type(receipt.returncode) is int
        and receipt.returncode >= 0
        and receipt.error_stage is None
        and receipt.policy_violation is False
        and receipt.stdout_complete is True
        and receipt.stderr_complete is True
    )
    if not completed or candidate is None:
        # Older completed probe receipts predate the classified candidate.
        # An incomplete legacy observation still cannot substantiate PASS.
        return completed
    if not isinstance(candidate, ProbeCandidateObservation) or not isinstance(candidate.probabilities, tuple) or not isinstance(candidate.thresholds, tuple):
        return False
    try:
        thresholds = dict(candidate.thresholds)
        scores = dict(candidate.probabilities)
    except (TypeError, ValueError):
        return False
    return (
        candidate.adjudication_status == "completed"
        and bool(receipt.request_digest and receipt.invocation_id and receipt.source_digest and receipt.executed_sha)
        and receipt.invocation_id == candidate.invocation_id
        and receipt.source_digest == candidate.source_digest
        and receipt.executed_sha == receipt.final_sha == candidate.head_sha
        and candidate.classification == "ALLOW"
        and candidate.classification_reason == Reason.PERMIT.value
        and candidate.non_execution_reason is None
        and len(candidate.probabilities) == len(candidate.thresholds) == len(PREDICATES)
        and scores.keys() == thresholds.keys() == set(PREDICATES)
        and all(score is not None and type(thresholds[name]) in (int, float) and type(score) in (int, float) and 0.5 < thresholds[name] <= score <= 1 for name, score in scores.items())
        and candidate.preparation_started is True
        and candidate.release_attempted is True
        and candidate.generated_started is True
        and candidate.inputs_verified is True
        and candidate.limits_verified is True
        and candidate.limit_denied is False
        and candidate.settled is True
        and candidate.usable is True
    )


VERIFICATION_METADATA_TEXT_LIMIT = 512
VERIFICATION_METADATA_COMMAND_LIMIT = 32
PREPARATION_METADATA_STAGE_LIMIT = 4


def redact_verification_text(value: str, limit: int = VERIFICATION_METADATA_TEXT_LIMIT) -> tuple[str, bool]:
    """Apply the ordinary credential policy before any durable text clipping."""
    # These imports remain local because attempt capture consumes the receipt type.
    from .review_audit import redact_sensitive_data
    from .review_capture.validation_evidence import configured_credentials

    redacted = redact_string(str(redact_sensitive_data(value, configured_credentials())))
    if len(redacted) <= limit:
        return redacted, False
    marker = " [truncated]"
    return redacted[: max(0, limit - len(marker))] + marker, True


def _safe_preparation_metadata(metadata: RunnerPreparationMetadata) -> RunnerPreparationMetadata:
    """Bound setup display independently while retaining its exact identity."""
    truncated = metadata.metadata_truncated
    omitted = metadata.command_omitted_count

    def safe_text(value: str) -> str:
        nonlocal truncated
        sanitized, clipped = redact_verification_text(value)
        truncated = truncated or clipped
        return sanitized

    def safe_optional_text(value: str | None) -> str | None:
        return None if value is None else safe_text(value)

    def safe_digest(value: str) -> str:
        return value if re.fullmatch(r"[a-f0-9]{64}", value) else safe_text(value)

    def safe_command(command: tuple[str, ...]) -> tuple[str, ...]:
        nonlocal truncated, omitted
        omitted += max(0, len(command) - VERIFICATION_METADATA_COMMAND_LIMIT)
        retained = command[:VERIFICATION_METADATA_COMMAND_LIMIT]
        truncated = truncated or len(retained) != len(command)
        return tuple(safe_text(argument) for argument in retained)

    observations: list[RunnerPreparationStage] = []
    truncated = truncated or len(metadata.observations) > PREPARATION_METADATA_STAGE_LIMIT
    for observation in metadata.observations[:PREPARATION_METADATA_STAGE_LIMIT]:
        observations.append(replace(observation, stage=safe_text(observation.stage), command=safe_command(observation.command), outcome=safe_text(observation.outcome), head_before=safe_optional_text(observation.head_before), head_after=safe_optional_text(observation.head_after)))
    sanitized = replace(
        metadata,
        profile_name=safe_text(metadata.profile_name),
        profile_digest=safe_digest(metadata.profile_digest),
        configuration_digest=safe_digest(metadata.configuration_digest),
        request_digest=safe_digest(metadata.request_digest),
        requested_target=safe_text(metadata.requested_target),
        translated_target=safe_optional_text(metadata.translated_target),
        command=safe_command(metadata.command),
        workspace_root=safe_text(metadata.workspace_root),
        expected_sha=safe_text(metadata.expected_sha),
        source_digest=safe_digest(metadata.source_digest),
        status=safe_text(metadata.status),
        stage=safe_text(metadata.stage),
        observations=tuple(observations),
        diagnostic=safe_text(metadata.diagnostic),
    )
    return replace(sanitized, metadata_truncated=truncated, command_omitted_count=omitted)


def _safe_verification_metadata(metadata: VerificationExecutionMetadata) -> VerificationExecutionMetadata:
    changes: dict[str, Any] = {}
    truncated = metadata.metadata_truncated
    omitted = metadata.command_omitted_count

    def safe_text(raw: str) -> str:
        nonlocal truncated
        text, clipped = redact_verification_text(raw)
        truncated = truncated or clipped
        return text

    def safe_candidate(candidate: ProbeCandidateObservation) -> ProbeCandidateObservation:
        safe = asdict(candidate)
        for key in fields(candidate):
            raw = getattr(candidate, key.name)
            if isinstance(raw, str):
                safe[key.name] = safe_text(raw)
        # Only the four fixed classifier predicates can be projected.
        safe["thresholds"] = tuple((name, threshold) for name, threshold in candidate.thresholds[:4] if name in {"ordinary", "agreement", "bounded", "sufficient"} and type(threshold) in (int, float) and 0.5 < threshold <= 1)
        safe["probabilities"] = tuple((name, score) for name, score in candidate.probabilities[:4] if name in {"ordinary", "agreement", "bounded", "sufficient"} and (score is None or (type(score) in (int, float) and 0 <= score <= 1)))
        return replace(candidate, **safe)

    for item in fields(metadata):
        value = getattr(metadata, item.name)
        if isinstance(value, RunnerPreparationMetadata):
            preparation = _safe_preparation_metadata(value)
            changes[item.name] = preparation
            truncated = truncated or preparation.metadata_truncated
        elif isinstance(value, ProbeCandidateObservation):
            changes[item.name] = safe_candidate(value)
        elif isinstance(value, ProbeEpisodeObservation):
            candidates = tuple(replace(record, candidate_id=safe_text(record.candidate_id), parent_id=safe_text(record.parent_id), admission=safe_candidate(record.admission) if record.admission else None) for record in value.candidates[:2])
            safe_episode = asdict(value)
            for name, raw in safe_episode.items():
                if isinstance(raw, str):
                    safe_episode[name] = safe_text(raw)
            safe_episode["requirement_ids"] = tuple(safe_text(entry) for entry in value.requirement_ids[:32])
            safe_episode["candidates"] = candidates
            changes[item.name] = ProbeEpisodeObservation(**safe_episode)
            truncated = truncated or len(value.candidates) > 2 or len(value.requirement_ids) > 32
        elif isinstance(value, str):
            changes[item.name], clipped = redact_verification_text(value)
            truncated = truncated or clipped
        elif isinstance(value, tuple):
            retained = value
            if item.name == "command":
                omitted += max(0, len(value) - VERIFICATION_METADATA_COMMAND_LIMIT)
                retained = value[:VERIFICATION_METADATA_COMMAND_LIMIT]
                truncated = truncated or len(retained) != len(value)
            sanitized = []
            for entry in retained:
                safe, clipped = redact_verification_text(entry)
                sanitized.append(safe)
                truncated = truncated or clipped
            changes[item.name] = tuple(sanitized)
    changes["metadata_truncated"] = truncated
    changes["command_omitted_count"] = omitted
    return replace(metadata, **changes)


def verification_execution_metadata(
    execution: DynamicCheckExecution,
    *,
    phase: str = "",
    adjudication_status: str = "",
) -> VerificationExecutionMetadata:
    """Retain observed process facts and the controller's separate review phase."""
    controller_fields = {"probe_episode_id", "verification_phase", "adjudication_status", "metadata_truncated", "command_omitted_count"}
    metadata = VerificationExecutionMetadata(
        **{item.name: getattr(execution, item.name) for item in fields(VerificationExecutionMetadata) if item.name not in controller_fields},
        verification_phase=phase,
        probe_episode_id=execution.episode.episode_id if execution.episode else "",
        adjudication_status=adjudication_status,
    )
    if metadata.probe is not None and adjudication_status:
        metadata = replace(metadata, probe=replace(metadata.probe, adjudication_status=adjudication_status))
    return _safe_verification_metadata(metadata)


def verification_metadata_from_exception(exc: BaseException) -> VerificationExecutionMetadata | None:
    """Recover an observed receipt without inferring facts from an exception."""
    from .editable_review import ReviewChangesProduced
    from .worktree_utils import WorkspaceHandoffError

    source_rejected = isinstance(exc, (ReviewChangesProduced, WorkspaceHandoffError))
    retained = getattr(exc, "verification_execution", None)
    if isinstance(retained, VerificationExecutionMetadata):
        if source_rejected:
            retained = replace(retained, verification_phase="evidence_verification")
        return _safe_verification_metadata(retained)
    execution = getattr(exc, "dynamic_check_execution", None)
    if not isinstance(execution, DynamicCheckExecution):
        return None
    phase = "evidence_verification" if source_rejected or execution.verification_error or (execution.error_stage or "").startswith(("head_", "source_")) else "execution"
    return verification_execution_metadata(execution, phase=phase, adjudication_status="not_requested")


class ValidationTargetError(ValueError):
    """The request does not identify one supported repository target."""


def _relative_path(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in value) or any(character in value for character in "\\;|&`$<>"):
        raise ValueError(f"runner {field} must be a normalized repository-relative path")
    path = PurePosixPath(value)
    if path.is_absolute() or (value != "." and any(part in {"", ".", ".."} for part in value.split("/"))):
        raise ValueError(f"runner {field} must not be absolute or contain traversal")
    return value


def _strings(value: object, field: str, *, nonempty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value) or any(not isinstance(item, str) or not item or item != item.strip() or any(ord(character) < 32 or ord(character) == 127 for character in item) for item in value):
        raise ValueError(f"runner {field} must be an array of nonempty strings without control characters")
    return tuple(value)


def parse_validation_runner_profiles(value: object) -> tuple[ValidationRunnerProfile, ...]:
    """Reject malformed profiles; an explicit empty array disables the defaults."""
    if not isinstance(value, list):
        raise ValueError("adversarial_validation.runner_profiles must be an array of tables")
    fields = {"name", "argv", "target_root", "suffixes", "argument_base", "selector_kind", "selection_kind", "timeout_seconds", "required_commands", "aggregate", "prepare_argv", "readiness_argv"}
    required = fields - {"aggregate", "prepare_argv", "readiness_argv"}
    profiles: list[ValidationRunnerProfile] = []
    names: set[str] = set()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) - fields or required - set(entry):
            raise ValueError("runner profile has unknown or missing configuration fields")
        name = entry["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) or name in names:
            raise ValueError("runner profiles require distinct nonempty names")
        argv = _strings(entry["argv"], "argv")
        target_root = _relative_path(entry["target_root"], "target_root")
        argument_base = _relative_path(entry["argument_base"], "argument_base")
        if not PurePosixPath(target_root).is_relative_to(PurePosixPath(argument_base)):
            raise ValueError("runner target_root must be contained in argument_base")
        suffixes = _strings(entry["suffixes"], "suffixes")
        if len(set(suffixes)) != len(suffixes) or any(not re.fullmatch(r"\.[A-Za-z0-9_.-]+", suffix) for suffix in suffixes):
            raise ValueError("runner suffixes must be distinct literal filename suffixes")
        selector = entry["selector_kind"]
        selection = entry["selection_kind"]
        if not isinstance(selector, str) or not isinstance(selection, str) or selector not in {"none", "pytest"} or selection not in {"none", "pytest", "vitest"}:
            raise ValueError("runner selector_kind or selection_kind is unsupported")
        if selector == "pytest" and (selection != "pytest" or any(not suffix.endswith(".py") for suffix in suffixes)):
            raise ValueError("pytest selectors require pytest selection semantics and Python filename suffixes")
        timeout = entry["timeout_seconds"]
        if type(timeout) is not int or timeout <= 0:
            raise ValueError("runner timeout_seconds must be a positive integer")
        commands = _strings(entry["required_commands"], "required_commands", nonempty=False)
        if len(set(commands)) != len(commands) or any(not re.fullmatch(r"[A-Za-z0-9_.+-]+", command) for command in commands):
            raise ValueError("runner required_commands must be distinct executable names")
        aggregate = entry.get("aggregate", False)
        if type(aggregate) is not bool:
            raise ValueError("runner aggregate must be a boolean")
        prepare_argv = readiness_argv = None
        if ("prepare_argv" in entry) != ("readiness_argv" in entry):
            raise ValueError("runner prepare_argv and readiness_argv must be configured together")
        if "prepare_argv" in entry:
            prepare_argv = _strings(entry["prepare_argv"], "prepare_argv")
            readiness_argv = _strings(entry["readiness_argv"], "readiness_argv")
        profiles.append(ValidationRunnerProfile(name, argv, target_root, suffixes, argument_base, cast(SelectorKind, selector), cast(SelectionKind, selection), timeout, commands, aggregate, prepare_argv, readiness_argv))
        names.add(name)
    if sum(profile.aggregate for profile in profiles) > 1:
        raise ValueError("at most one runner profile may designate the aggregate 'all' target")
    return tuple(profiles)


def validation_runner_profile_digest(profile: ValidationRunnerProfile) -> str:
    """Identify every effective field of the selected operator profile."""
    encoded = json.dumps(asdict(profile), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def validation_runner_configuration_digest(profiles: tuple[ValidationRunnerProfile, ...]) -> str:
    """Identify the full selected profile array, including resolution policy."""
    encoded = json.dumps([asdict(profile) for profile in profiles], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def default_validation_runner_profiles(test_script_path: str = "scripts/test.sh") -> tuple[ValidationRunnerProfile, ...]:
    return (ValidationRunnerProfile("python-tests", ("bash", test_script_path), "tests", (".py",), ".", "pytest", "pytest", 3600, ("bash",), True),)


def effective_validation_runner_profiles(config: AutomationConfig) -> tuple[ValidationRunnerProfile, ...]:
    if config.VALIDATION_RUNNER_CONFIGURATION_ERROR:
        raise ValueError(config.VALIDATION_RUNNER_CONFIGURATION_ERROR)
    if config.VALIDATION_RUNNER_PROFILES is not None:
        return config.VALIDATION_RUNNER_PROFILES
    return default_validation_runner_profiles(config.TEST_SCRIPT_PATH)


def _profile_paths(profile: ValidationRunnerProfile, root: Path) -> tuple[Path, Path]:
    target_root = (root / profile.target_root).resolve()
    argument_base = (root / profile.argument_base).resolve()
    if not target_root.is_relative_to(root) or not argument_base.is_relative_to(root) or not target_root.is_relative_to(argument_base):
        raise ValidationTargetError(f"runner '{profile.name}' paths resolve outside their configured repository boundary")
    if not target_root.is_dir() or not argument_base.is_dir():
        raise ValidationTargetError(f"runner '{profile.name}' target_root and argument_base must be existing directories")
    return target_root, argument_base


def resolve_validation_target(check_target: str, repository_root: Path, profiles: tuple[ValidationRunnerProfile, ...]) -> ResolvedValidationTarget:
    root = repository_root.resolve()
    if check_target == "all":
        aggregate = [profile for profile in profiles if profile.aggregate]
        if len(aggregate) != 1:
            raise ValidationTargetError("'all' requires exactly one designated aggregate runner profile")
        profile = aggregate[0]
        _profile_paths(profile, root)
        return ResolvedValidationTarget(profile, check_target, None, profile.argv)
    if not check_target or check_target != check_target.strip():
        raise ValidationTargetError("target must be 'all' or one repository-relative existing test path")
    if any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in check_target) or any(character in check_target for character in ";|&`$<>\\"):
        raise ValidationTargetError("target contains prose, whitespace, or shell/control syntax")
    path_text, *selectors = check_target.split("::")
    candidate = PurePosixPath(path_text)
    if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts or any(not part for part in path_text.split("/")):
        raise ValidationTargetError("target must be a repository-relative path without traversal")
    resolved = (root / path_text).resolve()
    if not resolved.is_relative_to(root):
        raise ValidationTargetError("target resolves outside the repository")
    if not resolved.exists():
        raise ValidationTargetError("requested test file or directory does not exist")
    if not resolved.is_file() and not resolved.is_dir():
        raise ValidationTargetError("requested target is not a regular file or directory")
    matches: list[tuple[ValidationRunnerProfile, Path]] = []
    for profile in profiles:
        target_root, argument_base = _profile_paths(profile, root)
        if resolved.is_relative_to(target_root) and (resolved.is_dir() or resolved.name.endswith(profile.suffixes)):
            matches.append((profile, argument_base))
    if len(matches) != 1:
        detail = "no configured runner accepts this target" if not matches else "target is ambiguous across runner profiles: " + ", ".join(profile.name for profile, _ in matches)
        raise ValidationTargetError(detail)
    profile, argument_base = matches[0]
    if selectors and (profile.selector_kind != "pytest" or not resolved.is_file() or not path_text.endswith(".py") or any(not selector for selector in selectors)):
        raise ValidationTargetError(f"runner '{profile.name}' does not support these selectors; pytest selectors require a .py file and nonempty components")
    translated = resolved.relative_to(argument_base).as_posix()
    if translated.startswith("-"):
        raise ValidationTargetError("translated target must not be a runner option")
    if selectors:
        translated += "::" + "::".join(selectors)
    return ResolvedValidationTarget(profile, check_target, translated, (*profile.argv, translated))


def resolve_runtime_command(command: str, repository_root: Path) -> str | None:
    """Resolve one operator command from the same cwd/PATH as its child."""
    search_path = os.pathsep.join(entry if Path(entry).is_absolute() else str(repository_root / entry) for entry in os.environ.get("PATH", os.defpath).split(os.pathsep))
    executable = str(repository_root / command) if "/" in command and not Path(command).is_absolute() else command
    return shutil.which(executable, path=search_path)


def missing_runner_commands(profile: ValidationRunnerProfile, repository_root: Path) -> tuple[str, ...]:
    return tuple(command for command in dict.fromkeys((profile.argv[0], *profile.required_commands)) if resolve_runtime_command(command, repository_root) is None)


def missing_preparation_commands(profile: ValidationRunnerProfile, repository_root: Path) -> tuple[str, ...]:
    """Check host requirements without requiring a runner generated by setup."""
    if profile.prepare_argv is None:
        return missing_runner_commands(profile, repository_root)
    return tuple(command for command in dict.fromkeys((*profile.required_commands, profile.prepare_argv[0])) if resolve_runtime_command(command, repository_root) is None)


def format_validation_runner_capabilities(config: AutomationConfig, repository_root: Path) -> str:
    try:
        profiles = effective_validation_runner_profiles(config)
    except ValueError as exc:
        return json.dumps({"configuration_error": str(exc), "profiles": []}, sort_keys=True)
    payload = {
        "profiles": [{**asdict(profile), "missing_commands": missing_preparation_commands(profile, repository_root), "preparation_configured": profile.prepare_argv is not None} for profile in profiles],
        "timeout_semantics": "inactivity timeout; the existing executor resets its timer on output",
        "all_profile": next((profile.name for profile in profiles if profile.aggregate), None),
    }
    return redact_string(json.dumps(payload, sort_keys=True))


def native_target_selection_error(selection_kind: SelectionKind, returncode: int, stdout: str, stderr: str) -> str | None:
    output = re.sub(r"\x1b\[[0-9;]*m", "", f"{stdout}\n{stderr}").lower()
    if selection_kind == "pytest":
        collection_failure = any(marker in output for marker in ("error collecting", "collection error", "importerror while importing", "modulenotfounderror"))
        if returncode in {4, 5} and not collection_failure and any(marker in output for marker in ("not found:", "found no collectors", "no tests ran", "collected 0 items", "0 tests collected")):
            return "pytest could not resolve the requested file/node or selected zero tests"
    elif selection_kind == "vitest":
        collection_failure = any(marker in output for marker in ("failed suites", "failed to", "error:", "syntaxerror", "cannot find", "unhandled error"))
        selected_tests = bool(re.search(r"^\s*(?:tests|test files)\s+[^\n]*\b[1-9]\d* (?:passed|failed|skipped|todo)\b|^\s*(?:fail|assertionerror)\b", output, re.MULTILINE))
        no_selection = bool(re.search(r"^\s*no test(?: files|s) found(?:, exiting with code [01])?\.?\s*$", output, re.MULTILINE))
        if returncode in {0, 1} and not collection_failure and not selected_tests and no_selection:
            return "vitest could not resolve the requested target or selected zero tests"
    return None


def dynamic_check_execution_metadata(execution: DynamicCheckExecution) -> str:
    """Expose identified process facts without duplicating raw output in metadata."""
    return redact_string(json.dumps(asdict(verification_execution_metadata(execution)), sort_keys=True))
