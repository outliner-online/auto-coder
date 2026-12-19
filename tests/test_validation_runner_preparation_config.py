"""Operator-owned setup configuration and bounded, distinct process metadata."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import tomli_w

from auto_coder.automation_config import AutomationConfig
from auto_coder.llm_backend_config import get_validation_runner_profiles_from_config
from auto_coder.validation_runners import (
    DynamicCheckExecution,
    RunnerPreparationMetadata,
    RunnerPreparationStage,
    default_validation_runner_profiles,
    dynamic_check_execution_metadata,
    effective_validation_runner_profiles,
    format_validation_runner_capabilities,
    missing_preparation_commands,
    missing_runner_commands,
    parse_validation_runner_profiles,
    validation_runner_configuration_digest,
    validation_runner_profile_digest,
    verification_execution_metadata,
)
from tests.test_validation_runners import _config, _entry, _profile

PREPARE = ["npm", "--prefix", "scripts/tests", "ci", "--include=dev"]
READINESS = ["scripts/tests/node_modules/.bin/vitest", "--version"]


@pytest.mark.parametrize(
    "changes",
    [
        {"prepare_argv": PREPARE},
        {"readiness_argv": READINESS},
        {"prepare_argv": [], "readiness_argv": READINESS},
        {"prepare_argv": PREPARE, "readiness_argv": []},
        {"prepare_argv": None, "readiness_argv": None},
        {"prepare_argv": "npm ci", "readiness_argv": READINESS},
        {"prepare_argv": PREPARE, "readiness_argv": "vitest --version"},
        {"prepare_argv": ["npm", ""], "readiness_argv": READINESS},
        {"prepare_argv": PREPARE, "readiness_argv": ["vitest", "--version\n"]},
        {"prepare_argv": [" npm"], "readiness_argv": READINESS},
        {"prepare_argv": PREPARE, "readiness_argv": [False]},
    ],
)
def test_setup_pair_is_optional_but_malformed_or_partial_pairs_are_rejected(changes):
    with pytest.raises(ValueError, match="prepare_argv|readiness_argv"):
        parse_validation_runner_profiles([_entry(**changes)])


def test_legacy_and_empty_profiles_keep_their_previous_configuration():
    legacy = parse_validation_runner_profiles([_entry()])[0]
    assert legacy.prepare_argv is None and legacy.readiness_argv is None
    default = default_validation_runner_profiles("scripts/custom-tests.sh")[0]
    assert default.argv == ("bash", "scripts/custom-tests.sh")
    assert default.prepare_argv is None and default.readiness_argv is None
    assert parse_validation_runner_profiles([]) == ()


def test_documented_worktree_local_profile_parses():
    document = (Path(__file__).parents[1] / "docs/client-features/adversarial-native-test-runners.md").read_text(encoding="utf-8")
    examples = re.findall(r"```toml\n(.*?)\n```", document, re.DOTALL)
    assert examples
    profiles = [profile for example in examples for profile in parse_validation_runner_profiles(tomllib.loads(example)["adversarial_validation"]["runner_profiles"])]
    local = next(profile for profile in profiles if profile.name == "outliner-environment")
    assert local.prepare_argv == tuple(PREPARE)
    assert local.readiness_argv == tuple(READINESS)
    assert local.required_commands == ("bash", "node", "npm", "docker")


def test_repository_loader_preserves_optional_commands_and_array_precedence(tmp_path):
    path = tmp_path / "config.toml"
    configured = _entry(name="inline", prepare_argv=PREPARE, readiness_argv=READINESS)
    path.write_text(tomli_w.dumps({"adversarial_validation": {"runner_profiles": [_entry(name="global")]}, "repository": {"owner/repo": {"adversarial_validation": {"runner_profiles": [configured]}}}}))
    selected = get_validation_runner_profiles_from_config(str(path), "owner/repo")
    assert selected is not None and len(selected) == 1
    assert selected[0].name == "inline"
    assert selected[0].prepare_argv == tuple(PREPARE)
    assert selected[0].readiness_argv == tuple(READINESS)
    assert get_validation_runner_profiles_from_config(str(path), "owner/other")[0].prepare_argv is None

    override = Path.home() / ".auto-coder/owner/repo/config.toml"
    override.parent.mkdir(parents=True)
    override.write_text(tomli_w.dumps({"adversarial_validation": {"runner_profiles": [_entry(name="repository-file")]}}))
    selected = get_validation_runner_profiles_from_config(str(path), "owner/repo")
    assert selected[0].name == "repository-file" and selected[0].prepare_argv is None
    override.write_text("[adversarial_validation]\nrunner_profiles = []\n")
    assert get_validation_runner_profiles_from_config(str(path), "owner/repo") == ()


def test_partial_pair_reaches_existing_automation_configuration_error(tmp_path, monkeypatch):
    local = tmp_path / ".auto-coder/config.toml"
    local.parent.mkdir()
    local.write_text(tomli_w.dumps({"adversarial_validation": {"runner_profiles": [_entry(prepare_argv=PREPARE)]}}))
    monkeypatch.chdir(tmp_path)
    config = AutomationConfig(repo_name="owner/repo")
    assert config.VALIDATION_RUNNER_PROFILES == ()
    assert "configured together" in config.VALIDATION_RUNNER_CONFIGURATION_ERROR
    with pytest.raises(ValueError, match="configured together"):
        effective_validation_runner_profiles(config)
    capabilities = json.loads(format_validation_runner_capabilities(config, tmp_path))
    assert capabilities["profiles"] == []
    assert "configured together" in capabilities["configuration_error"]


def test_setup_prerequisites_allow_a_runner_that_does_not_yet_exist(tmp_path):
    profile = _profile(argv=(".agent-tmp/generated-runner",), required_commands=("runtime-for-3150-does-not-exist",), prepare_argv=(sys.executable, "prepare.py"), readiness_argv=(".agent-tmp/generated-runner", "--version"))
    assert missing_preparation_commands(profile, tmp_path) == ("runtime-for-3150-does-not-exist",)
    assert missing_runner_commands(profile, tmp_path) == (".agent-tmp/generated-runner", "runtime-for-3150-does-not-exist")
    unavailable_prepare = replace(profile, prepare_argv=("prepare-for-3150-does-not-exist",), required_commands=())
    assert missing_preparation_commands(unavailable_prepare, tmp_path) == ("prepare-for-3150-does-not-exist",)
    legacy = replace(profile, prepare_argv=None, readiness_argv=None)
    assert missing_preparation_commands(legacy, tmp_path) == missing_runner_commands(legacy, tmp_path)


def test_capabilities_show_fixed_commands_without_claiming_generated_runner_is_ready(tmp_path):
    profile = _profile(argv=(".agent-tmp/generated-runner",), prepare_argv=(sys.executable, "prepare.py"), readiness_argv=(".agent-tmp/generated-runner", "--version"), required_commands=())
    capabilities = json.loads(format_validation_runner_capabilities(_config(profile), tmp_path))
    displayed = capabilities["profiles"][0]
    assert displayed["prepare_argv"] == [sys.executable, "prepare.py"]
    assert displayed["readiness_argv"] == [".agent-tmp/generated-runner", "--version"]
    assert displayed["argv"] == [".agent-tmp/generated-runner"]
    assert displayed["preparation_configured"] is True
    assert displayed["missing_commands"] == []
    assert "ready" not in displayed


@pytest.mark.parametrize(
    "field,value",
    [
        ("name", "another-name"),
        ("argv", ("python", "different.py")),
        ("target_root", "scripts/tests/nested"),
        ("suffixes", (".test.ts",)),
        ("argument_base", "."),
        ("selector_kind", "pytest"),
        ("selection_kind", "none"),
        ("timeout_seconds", 99),
        ("required_commands", ("node",)),
        ("aggregate", False),
        ("prepare_argv", ("npm", "ci")),
        ("readiness_argv", ("node", "--version")),
    ],
)
def test_configuration_identity_covers_every_effective_profile_field(field, value):
    profile = _profile(prepare_argv=tuple(PREPARE), readiness_argv=tuple(READINESS))
    changed = replace(profile, **{field: value})
    assert validation_runner_profile_digest(changed) != validation_runner_profile_digest(profile)
    assert validation_runner_configuration_digest((changed,)) != validation_runner_configuration_digest((profile,))
    assert len(validation_runner_profile_digest(profile)) == 64
    assert validation_runner_configuration_digest((profile,)) == validation_runner_configuration_digest((replace(profile),))
    assert validation_runner_configuration_digest((profile,)) != validation_runner_configuration_digest((profile, replace(profile, name="second")))


def test_preparation_metadata_is_bounded_without_overwriting_the_test_receipt():
    secret = "ghp_" + "A" * 36
    profile = _profile(prepare_argv=tuple(PREPARE), readiness_argv=tuple(READINESS))
    commands = ("npm", secret, "long=" + "x" * 1000, *[f"argument-{number}" for number in range(50)])
    prepare = RunnerPreparationStage(stage="prepare", command=commands, started=True, completed=True, returncode=0, outcome="completed", head_before="a" * 40, head_after="a" * 40, fences_intact=True)
    readiness = RunnerPreparationStage(stage="readiness", command=("local/tool", "--version"), started=True, completed=True, returncode=7, outcome="completed", head_before="a" * 40, head_after="a" * 40, fences_intact=True)
    metadata = RunnerPreparationMetadata(
        profile_name=profile.name,
        profile_digest=validation_runner_profile_digest(profile),
        configuration_digest=validation_runner_configuration_digest((profile,)),
        request_digest="c" * 64,
        source_digest="d" * 64,
        requested_target="nested/" + "x" * 1000 + ".spec.ts",
        translated_target="x" * 1000 + ".spec.ts",
        command=("local/tool", "case.spec.ts"),
        workspace_root="/workspace/" + "x" * 1000,
        expected_sha="a" * 40,
        status="unavailable",
        stage="readiness",
        observations=(prepare, readiness),
        diagnostic=secret + ": readiness exited 7 " + "x" * 1000,
    )
    execution = DynamicCheckExecution(started=False, completed=False, execution_outcome="not_started", preparation=metadata)
    receipt = verification_execution_metadata(execution, phase="preparation")
    assert receipt.started is False and receipt.completed is False and receipt.returncode is None
    assert receipt.execution_outcome == "not_started"
    saved = receipt.preparation
    assert isinstance(saved, RunnerPreparationMetadata)
    assert saved.profile_digest == metadata.profile_digest
    assert saved.configuration_digest == metadata.configuration_digest
    assert saved.request_digest == metadata.request_digest
    assert saved.source_digest == metadata.source_digest
    assert saved.metadata_truncated is True and receipt.metadata_truncated is True
    assert saved.command_omitted_count == 21
    assert len(saved.observations[0].command) == 32
    assert len(saved.requested_target) <= 512 and len(saved.diagnostic) <= 512
    assert len(saved.observations[0].command[2]) <= 512
    assert saved.observations[1] == readiness
    assert saved.observations[1].returncode == 7
    durable = dynamic_check_execution_metadata(execution)
    assert secret not in durable
    assert json.loads(durable)["preparation"]["observations"][1]["stage"] == "readiness"
    assert asdict(metadata)["diagnostic"].startswith(secret)
