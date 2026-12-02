from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from auto_coder.adversarial_validator import run_exact_head_dynamic_check
from auto_coder.validation_runners import (
    ValidationRunnerConfigurationError,
    load_validation_runner_profiles,
    resolve_validation_target,
)


def env_profile(*, overlap: bool = False) -> dict[str, object]:
    profiles: list[dict[str, object]] = [
        {
            "name": "env",
            "argv": ["bash", "scripts/run-env-tests.sh", "--isolated"],
            "target_root": "scripts/tests",
            "suffixes": [".spec.ts"],
            "argument_base": "scripts/tests",
            "selector": "vitest",
            "timeout": 30,
            "runtime_commands": ["bash"],
            "aggregate": True,
        }
    ]
    if overlap:
        profiles.append({**profiles[0], "name": "overlap", "aggregate": False})
    return {"adversarial_test_runners": {"profiles": profiles}}


def test_explicit_profiles_replace_default_and_translate_native_target(tmp_path: Path) -> None:
    target = tmp_path / "scripts/tests/env.spec.ts"
    target.parent.mkdir(parents=True)
    target.write_text("test('env', () => {})")
    profiles = load_validation_runner_profiles(env_profile())

    resolved = resolve_validation_target("scripts/tests/env.spec.ts", tmp_path, profiles)

    assert [profile.name for profile in profiles] == ["env"]
    assert resolved.argument == "env.spec.ts"
    assert resolved.profile.argv == ("bash", "scripts/run-env-tests.sh", "--isolated")


def test_refuses_ambiguous_traversal_selector_and_missing_runtime(tmp_path: Path) -> None:
    target = tmp_path / "scripts/tests/env.spec.ts"
    target.parent.mkdir(parents=True)
    target.write_text("")
    with pytest.raises(ValueError, match="ambiguously"):
        resolve_validation_target("scripts/tests/env.spec.ts", tmp_path, load_validation_runner_profiles(env_profile(overlap=True)))
    with pytest.raises(ValueError, match="resolve inside"):
        resolve_validation_target("../env.spec.ts", tmp_path, load_validation_runner_profiles(env_profile()))
    with pytest.raises(ValueError, match="selectors are unsupported"):
        resolve_validation_target("scripts/tests/env.spec.ts::case", tmp_path, load_validation_runner_profiles(env_profile()))
    data = env_profile()
    data["adversarial_test_runners"]["profiles"][0]["runtime_commands"] = ["definitely-not-a-real-command-2981"]  # type: ignore[index]
    with pytest.raises(ValueError, match="missing runtime commands"):
        resolve_validation_target("scripts/tests/env.spec.ts", tmp_path, load_validation_runner_profiles(data))


def test_requires_one_aggregate_profile() -> None:
    data = env_profile()
    data["adversarial_test_runners"]["profiles"][0]["aggregate"] = False  # type: ignore[index]
    with pytest.raises(ValidationRunnerConfigurationError, match="exactly one"):
        load_validation_runner_profiles(data)


def test_real_exact_head_native_process_receives_basename_and_sha(tmp_path: Path, _use_real_commands: None) -> None:
    (tmp_path / "scripts/tests").mkdir(parents=True)
    (tmp_path / "scripts/tests/env.spec.ts").write_text("")
    (tmp_path / "scripts/run-env-tests.sh").write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$PWD|$1|$2|$(git rev-parse HEAD)"\n')
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=tmp_path, check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True).strip()

    class Config:
        VALIDATION_RUNNER_PROFILES = load_validation_runner_profiles(env_profile())

    result = run_exact_head_dynamic_check(Config(), "scripts/tests/env.spec.ts", sha, str(tmp_path))  # type: ignore[arg-type]

    assert result.success is True
    assert f"{tmp_path}|--isolated|env.spec.ts|{sha}" in result.output
    assert result.profile == "env"
    assert result.argv == ("bash", "scripts/run-env-tests.sh", "--isolated", "env.spec.ts")
    assert result.executed_sha == sha
