"""Selection, admission and result ownership for supervised Cloud CLI calls."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import click
import pytest

from auto_coder.cli_helpers import build_backend_manager, check_backend_prerequisites
from auto_coder.codex_usage_checker import CodexWeeklyUsage
from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.local_execution_boundary import EvidenceStatus, LocalExecutionBoundary, uses_direct_process_supervision
from auto_coder.quota_selector import evaluate_backend_quota
from tests.test_local_execution_boundary import _binding

BACKEND = "codex-exec-cloud"


@pytest.fixture
def mixed(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    config = LLMBackendConfiguration.load_from_dict(
        {
            "backend": {"order": ["legacy", "hosted", BACKEND]},
            "backends": {
                "legacy": {"backend_type": "codex-cloud", "environment_id": "old"},
                "hosted": {"backend_type": BACKEND, "environment_id": "new", "model": "example"},
            },
        }
    )
    path = tmp_path / "llm_config.toml"
    config.save_to_file(str(path))
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(path))
    monkeypatch.setattr("auto_coder.llm_backend_config._llm_config", config)
    return config


def test_direct_selection_is_opt_in_and_keeps_legacy_distinct(mixed):
    defaults = LLMBackendConfiguration.load_from_dict({})
    assert defaults.get_ordinary_priority_groups() == [["codex"]]
    assert BACKEND not in defaults.get_active_backends()
    assert mixed.get_ordinary_priority_groups() == [["legacy"], ["hosted"], [BACKEND]]
    assert mixed.get_local_pr_repair_backends() == ["hosted", BACKEND]
    assert mixed.get_active_noedit_backends() == ["hosted", BACKEND]
    assert mixed.resolve_backend_type("legacy") == "codex-cloud"
    assert mixed.resolve_backend_type("hosted") == BACKEND
    assert mixed.get_model_for_backend("hosted") == "example"
    assert mixed.get_backend_config("hosted").environment_id == "new"
    assert mixed.get_backend_config(BACKEND).environment_id is None


@pytest.mark.parametrize("name", [BACKEND, "hosted"])
@pytest.mark.parametrize("code", [0, 1])
def test_startup_checks_only_configured_executable_version(mixed, name, code, monkeypatch):
    monkeypatch.delenv("AM_I_AUTOCODER_CONTAINER", raising=False)
    monkeypatch.setenv("AUTOCODER_CODEX_CLI", "/bin/custom-codex")
    with patch("auto_coder.cli_helpers.subprocess.run") as run:
        run.return_value.returncode = code
        if code:
            with pytest.raises(click.ClickException, match="AUTOCODER_CODEX_CLI"):
                check_backend_prerequisites([name])
        else:
            check_backend_prerequisites([name])
        run.assert_called_once_with(["/bin/custom-codex", "--version"], capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("name", [BACKEND, "hosted"])
def test_ordinary_pool_applies_cloud_quota_to_selected_alias(mixed, name):
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    depleted = CodexWeeklyUsage(remaining_percent=0, reset_at=now + timedelta(days=1), minimum_remaining_percent=15)
    with patch("auto_coder.codex_usage_checker.get_codex_weekly_usage", return_value=depleted) as read:
        result = evaluate_backend_quota(name, config=mixed, now=now)
    read.assert_called_once_with(now=now)
    assert not result.is_eligible
    assert result.backend_name == name
    assert result.actual_remaining_ratio == 0


@pytest.mark.parametrize("name", [BACKEND, "hosted"])
@pytest.mark.parametrize("noedit", [False, True])
def test_factory_propagates_alias_and_mode_without_legacy_submission(mixed, name, noedit):
    with (
        patch("auto_coder.codex_exec_cloud_client.CodexExecCloudClient") as client,
        patch("auto_coder.codex_cloud_client.CodexCloudClient") as legacy,
    ):
        manager = build_backend_manager([name, "legacy"], name, {}, use_noedit_options=noedit)
        client.assert_called_once_with(backend_name=name, use_noedit_options=noedit)
        assert manager._clients[name] is client.return_value
        legacy.assert_not_called()
        assert manager._factories["legacy"]() is legacy.return_value
        legacy.assert_called_once_with(backend_name="legacy")


@pytest.mark.usefixtures("admitted_specification_repository_pair")
def test_issue_dispatch_hands_alias_to_durable_local_job(mixed, monkeypatch, tmp_path):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.issue_processor import _dispatch_issue_candidates
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobStore
    from tests.issue_execution_support import invoke_adopted

    store = LocalJobStore(tmp_path / "local-jobs.sqlite")
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)
    with (
        patch("auto_coder.cli_helpers.build_backend_manager") as build,
        patch("auto_coder.issue_processor._process_issue_codex_cloud_mode") as legacy,
    ):
        dispatch = invoke_adopted(
            _dispatch_issue_candidates,
            "owner/repo",
            {"number": 3205},
            AutomationConfig(),
            MagicMock(),
            ["hosted", "legacy"],
            local_job_store=store,
            implementation_execution_id="selected-attempt",
        )
    legacy.assert_not_called()
    build.assert_called_once_with(selected_backends=["hosted"], primary_backend="hosted", models={"hosted": "example"})
    assert dispatch.result.outcome is DispatchOutcome.LOCAL_ACCEPTED
    assert dispatch.result.provider == BACKEND
    job = store.get(dispatch.result.provider_reference)
    assert job is not None
    assert job.kind is LocalJobKind.ISSUE_IMPLEMENTATION
    assert job.backend_name == "hosted"
    assert job.target_number == 3205


@pytest.mark.parametrize("editable", [False, True])
def test_only_observed_cli_completion_can_authorize_handoff(tmp_path, editable):
    assert uses_direct_process_supervision(BACKEND, editable=editable)
    assert not uses_direct_process_supervision("codex-cloud", editable=editable)
    boundary = LocalExecutionBoundary(_binding(tmp_path), BACKEND, editable=editable)
    identity = boundary.binding.invocation_id
    boundary.record_backend_success(identity)
    boundary.record_violation_observation(identity)
    assert not boundary.evidence().lifecycle_complete
    assert not boundary.evidence().handoff_authorized
    boundary.record_direct_process_completion(identity)
    evidence = boundary.close()
    assert evidence.lifecycle_complete
    assert evidence.writer_completion is EvidenceStatus.UNKNOWN
    assert evidence.handoff_authorized is editable


@pytest.mark.parametrize("name,declared", [(BACKEND, "codex-cloud"), ("codex-cloud", BACKEND), ("codex", BACKEND)])
def test_conflicting_builtin_type_cannot_redirect_dispatch(name, declared):
    with pytest.raises(ValueError, match="Configure a separate alias"):
        LLMBackendConfiguration.load_from_dict({"backend": {"order": [name]}, "backends": {name: {"backend_type": declared}}})


def test_worker_resolves_repository_only_cloud_alias(tmp_path, monkeypatch, _use_real_commands):
    """The runner's own thread must select the admitted repository's configuration."""
    from auto_coder.codex_exec_cloud_push import CloudDelivery
    from auto_coder.invocation_admission import InvocationAdmissionGate
    from auto_coder.issue_local_job import IssueLocalJobAdapter, issue_job_authorization_ports
    from auto_coder.local_job_handoff import InvocationOutcome, LocalJobKind, LocalJobStore
    from auto_coder.local_job_runner import LocalJobRunner
    from auto_coder.muse_background_observation import current_muse_job_observation
    from auto_coder.worktree_utils import get_current_local_workspace
    from tests.test_issue_job_workspace import repository
    from tests.test_local_issue_start_notification import RecordingGitHub, _offer

    source, _ = repository(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTO_CODER_DEFER_LOCAL_TESTS", "1")
    base = tmp_path / "base.toml"
    base.write_text('[backend]\norder = ["codex"]\n', encoding="utf-8")
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    override = tmp_path / ".auto-coder" / "owner" / "repo" / "llm_config.toml"
    override.parent.mkdir(parents=True)
    override.write_text('[backend]\norder = ["local-alias"]\n[backends.local-alias]\nbackend_type = "codex-exec-cloud"\nenvironment_id = "repo-only"\n', encoding="utf-8")
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    job = _offer(store, number=3205, attempt="1", provider="codex-exec-cloud")
    ports = issue_job_authorization_ports(MagicMock(github=RecordingGitHub()))
    adapter = IssueLocalJobAdapter(ports, job.repository, store, None, source)
    runner = LocalJobRunner(store, InvocationAdmissionGate(), repository=job.repository, capacity=1, adapters={LocalJobKind.ISSUE_IMPLEMENTATION: adapter})

    def check_delivery(*args, **kwargs):
        managed = current_muse_job_observation()
        assert managed.job == store.get(job.job_id)
        assert managed.job.provider_entered and managed.executor_token == managed.job.runner_owner
        delivery = CloudDelivery.prepare(managed, get_current_local_workspace(), "issue-entry")
        assert delivery.source == "refs/heads/main"
        return "ACTION_SUMMARY: complete"

    with (
        patch("auto_coder.codex_exec_cloud_push._origin", return_value=str(tmp_path / "origin.git")),
        patch.object(adapter, "authorize_provider_entry", return_value=True),
        patch("auto_coder.codex_exec_cloud_client.CodexExecCloudClient._run_llm_cli", autospec=True, side_effect=check_delivery) as run,
    ):
        try:
            assert runner.poll() == 1
        finally:
            runner.close(wait=True)
    finished = store.get(job.job_id)
    assert finished is not None
    artifact = store.get_result_artifact(finished.result_reference)
    assert artifact is not None
    assert artifact.outcome is InvocationOutcome.COMPLETED, artifact.output
    run.assert_called_once()
    assert run.call_args.args[0].environment_id == "repo-only"
