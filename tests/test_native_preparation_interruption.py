"""Preparation cancellation retains its observed evidence before unwinding."""

from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

from auto_coder import native_test_preparation
from auto_coder.utils import CommandExecutor
from auto_coder.validation_runners import RunnerPreparationMetadata, RunnerPreparationStage, VerificationExecutionMetadata
from tests.test_validation_runners import TARGET, _config, _profile
from tests.test_validation_runners import repository as native_repository  # noqa: F401
from tests.test_verification_outcomes import _answer, _review

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def test_readiness_keyboard_interrupt_retains_typed_evidence_after_source_fences(native_repository):
    root, head = native_repository
    prepare_argv = (sys.executable, "-c", "pass")
    readiness_argv = (sys.executable, "-c", "raise AssertionError('controlled interruption was not applied')")
    profile = _profile(prepare_argv=prepare_argv, readiness_argv=readiness_argv)
    original_command = CommandExecutor.run_command
    original_source_guard = native_test_preparation.assert_review_workspace_unchanged
    interrupted = False
    post_fences: list[str] = []

    def run_command(command, **kwargs):
        nonlocal interrupted
        if tuple(command) == readiness_argv:
            interrupted = True
            raise KeyboardInterrupt("operator interrupted readiness")
        result = original_command(command, **kwargs)
        if interrupted and command == ["git", "rev-parse", "HEAD"]:
            assert result.success and result.stdout.strip() == head
            post_fences.append("head")
        return result

    def verify_source(*args, **kwargs):
        original_source_guard(*args, **kwargs)
        if interrupted:
            post_fences.append("source")

    with (
        patch.object(CommandExecutor, "run_command", side_effect=run_command),
        patch.object(native_test_preparation, "assert_review_workspace_unchanged", side_effect=verify_source),
        patch("auto_coder.adversarial_validator.validation_evidence.observe_verification_execution") as observed,
        pytest.raises(KeyboardInterrupt, match="operator interrupted readiness") as stopped,
    ):
        _review(native_repository, _answer(TARGET), [], config=_config(profile))

    receipt = stopped.value.verification_execution
    assert isinstance(receipt, VerificationExecutionMetadata)
    assert observed.call_args.args[0] == receipt
    assert receipt.verification_phase == "preparation" and receipt.adjudication_status == "not_requested"
    assert receipt.started is False and receipt.completed is False and receipt.returncode is None
    assert receipt.execution_outcome == "not_started"
    preparation = receipt.preparation
    assert isinstance(preparation, RunnerPreparationMetadata)
    assert preparation.status == "interrupted" and preparation.stage == "readiness"
    assert preparation.requested_target == TARGET and preparation.expected_sha == head
    assert len(preparation.request_digest) == 64
    operations = {stage.stage: stage for stage in preparation.observations}
    assert all(isinstance(stage, RunnerPreparationStage) for stage in preparation.observations)
    assert operations["prepare"].started is True and operations["prepare"].completed is True
    assert operations["prepare"].returncode == 0 and operations["prepare"].outcome == "completed"
    assert operations["readiness"].started is None and operations["readiness"].returncode is None
    assert operations["readiness"].fences_intact is True
    assert operations["readiness"].head_before == operations["readiness"].head_after == head
    assert post_fences[:2] == ["head", "source"]
    assert not (root / ".agent-tmp/executions.jsonl").exists()
