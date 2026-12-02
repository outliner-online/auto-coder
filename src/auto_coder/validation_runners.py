"""Typed, repository-scoped runners for adversarial dynamic checks."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class ValidationRunnerProfile:
    name: str
    argv: tuple[str, ...]
    target_root: str
    suffixes: tuple[str, ...]
    argument_base: str
    selector: str
    timeout: int
    runtime_commands: tuple[str, ...] = ()
    aggregate: bool = False


@dataclass(frozen=True)
class ResolvedValidationTarget:
    profile: ValidationRunnerProfile
    requested: str
    argument: str | None
    path: Path | None


class ValidationRunnerConfigurationError(ValueError):
    """The operator-supplied runner configuration is invalid."""


DEFAULT_PYTHON_PROFILE = ValidationRunnerProfile(
    name="python",
    argv=("bash", "scripts/test.sh"),
    target_root="tests",
    suffixes=(".py",),
    argument_base=".",
    selector="pytest",
    timeout=1800,
    runtime_commands=("bash",),
    aggregate=True,
)


def _strings(value: Any, field: str, *, nonempty: bool = True) -> tuple[str, ...]:
    if not isinstance(value, list) or (nonempty and not value) or any(not isinstance(item, str) or not item or item != item.strip() for item in value):
        raise ValidationRunnerConfigurationError(f"validation runner {field} must be an array of nonempty exact strings")
    return tuple(value)


def load_validation_runner_profiles(data: Mapping[str, Any]) -> tuple[ValidationRunnerProfile, ...]:
    """Parse profiles; an explicit section replaces the implicit Python profile."""
    if "adversarial_test_runners" not in data:
        return (DEFAULT_PYTHON_PROFILE,)
    section = data["adversarial_test_runners"]
    if not isinstance(section, Mapping) or set(section) != {"profiles"} or not isinstance(section.get("profiles"), list) or not section["profiles"]:
        raise ValidationRunnerConfigurationError("[adversarial_test_runners] requires a nonempty profiles array")
    profiles: list[ValidationRunnerProfile] = []
    allowed = {"name", "argv", "target_root", "suffixes", "argument_base", "selector", "timeout", "runtime_commands", "aggregate"}
    for raw in section["profiles"]:
        if not isinstance(raw, Mapping) or set(raw) - allowed:
            raise ValidationRunnerConfigurationError("validation runner profile has invalid fields")
        name = raw.get("name")
        root = raw.get("target_root")
        base = raw.get("argument_base")
        selector = raw.get("selector")
        timeout = raw.get("timeout")
        aggregate = raw.get("aggregate", False)
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValidationRunnerConfigurationError("validation runner name must be a nonempty exact string")
        if selector not in {"none", "pytest", "vitest"}:
            raise ValidationRunnerConfigurationError(f"validation runner {name} has unsupported selector semantics")
        if not isinstance(timeout, int) or isinstance(timeout, bool) or timeout <= 0:
            raise ValidationRunnerConfigurationError(f"validation runner {name} timeout must be a positive integer")
        if not isinstance(aggregate, bool):
            raise ValidationRunnerConfigurationError(f"validation runner {name} aggregate must be a boolean")
        for field, value in (("target_root", root), ("argument_base", base)):
            if not isinstance(value, str) or not value or Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValidationRunnerConfigurationError(f"validation runner {name} {field} must be repository-relative")
        assert isinstance(root, str) and isinstance(base, str)
        suffixes = _strings(raw.get("suffixes"), f"{name}.suffixes")
        if any(not suffix.startswith(".") or "/" in suffix for suffix in suffixes):
            raise ValidationRunnerConfigurationError(f"validation runner {name} suffixes must be file suffixes")
        profiles.append(ValidationRunnerProfile(name, _strings(raw.get("argv"), f"{name}.argv"), root, suffixes, base, selector, timeout, _strings(raw.get("runtime_commands", []), f"{name}.runtime_commands", nonempty=False), aggregate))
    names = [profile.name for profile in profiles]
    if len(names) != len(set(names)):
        raise ValidationRunnerConfigurationError("validation runner profile names must be unique")
    if sum(profile.aggregate for profile in profiles) != 1:
        raise ValidationRunnerConfigurationError("exactly one validation runner profile must be the aggregate profile")
    return tuple(profiles)


_CONTROL = frozenset(";|&`$<>\\")


def resolve_validation_target(requested: str, repository_root: Path, profiles: Sequence[ValidationRunnerProfile]) -> ResolvedValidationTarget:
    """Resolve a reviewer path to exactly one profile without interpreting a shell."""
    root = repository_root.resolve()
    if requested == "all":
        profile = next((item for item in profiles if item.aggregate), None)
        if profile is None:
            raise ValueError("no aggregate validation runner profile is configured")
        _check_runtime(profile)
        return ResolvedValidationTarget(profile, requested, None, None)
    if not requested or requested != requested.strip() or any(ch.isspace() or ch in _CONTROL for ch in requested):
        raise ValueError("target contains prose, whitespace, or shell/control syntax")
    path_text, *selectors = requested.split("::")
    candidate = Path(path_text)
    if candidate.is_absolute() or not candidate.parts or ".." in candidate.parts:
        raise ValueError("target must resolve inside the repository tests/ tree")
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root) or not resolved.exists() or not (resolved.is_file() or resolved.is_dir()):
        raise ValueError("requested test file or directory does not exist inside the repository")
    matches: list[ValidationRunnerProfile] = []
    for profile in profiles:
        allowed_root = (root / profile.target_root).resolve()
        if resolved.is_relative_to(allowed_root) and (resolved.is_dir() or any(path_text.endswith(suffix) for suffix in profile.suffixes)):
            matches.append(profile)
    if not matches:
        raise ValueError("target is unsupported by the configured validation runner profiles")
    if len(matches) != 1:
        raise ValueError("target ambiguously matches multiple validation runner profiles")
    profile = matches[0]
    if selectors and (profile.selector != "pytest" or resolved.is_dir() or any(not selector for selector in selectors)):
        raise ValueError(f"target selectors are unsupported by validation runner profile {profile.name}")
    _check_runtime(profile)
    base = (root / profile.argument_base).resolve()
    if not base.is_relative_to(root):
        raise ValueError(f"validation runner profile {profile.name} argument base leaves the repository")
    argument = resolved.relative_to(base).as_posix() if resolved.is_relative_to(base) else None
    if argument is None:
        raise ValueError(f"target cannot be translated relative to profile {profile.name} argument base")
    if selectors:
        argument += "::" + "::".join(selectors)
    return ResolvedValidationTarget(profile, requested, argument, resolved)


def _check_runtime(profile: ValidationRunnerProfile) -> None:
    missing = [command for command in profile.runtime_commands if shutil.which(command) is None]
    if missing:
        raise ValueError(f"validation runner profile {profile.name} is unavailable; missing runtime commands: {', '.join(missing)}")


def describe_validation_runner_profiles(profiles: Sequence[ValidationRunnerProfile]) -> str:
    return "\n".join(
        f"- {p.name}{' (aggregate)' if p.aggregate else ''}: root={p.target_root}; suffixes={','.join(p.suffixes)}; selector={p.selector}; argv={list(p.argv)!r}; argument_base={p.argument_base}; timeout={p.timeout}s; prerequisites={','.join(p.runtime_commands) or 'none'}" for p in profiles
    )
