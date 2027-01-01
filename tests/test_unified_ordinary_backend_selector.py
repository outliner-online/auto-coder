from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from auto_coder.llm_backend_config import LLMBackendConfiguration
from auto_coder.quota_selector import BackendQuotaEvaluation, rank_high_score_backends_by_quota
from tests.ordinary_issue_test_support import invoke_only as _invoke_only
from tests.ordinary_issue_test_support import ordinary_issue_github as _ordinary_issue_github
from tests.ordinary_issue_test_support import write_config as _write_config


def test_cli_rejects_retired_jules_alias_without_selecting_a_fallback(tmp_path, monkeypatch):
    _write_config(
        tmp_path,
        '[backend]\norder = ["retired"]\n\n[backends.retired]\nbackend_type = "jules"\nenabled = true\n',
        monkeypatch,
    )
    with (
        patch("auto_coder.cli_commands_main.get_repo_or_detect", return_value="owner/repo"),
        patch("auto_coder.cli_commands_main.GitHubClient.get_instance") as github,
    ):
        with pytest.raises(ValueError, match="resolvable|cyclic"):
            _invoke_only("owner/repo", 2893)
    github.assert_not_called()


def _mixed_config(selector: dict) -> LLMBackendConfiguration:
    return LLMBackendConfiguration.load_from_dict(
        {
            "backend": selector,
            "backends": {
                "remote-a": {"backend_type": "codex-cloud"},
                "local-b": {"backend_type": "codex"},
                "remote-c": {"backend_type": "claude-routine"},
            },
        }
    )


def test_mixed_priority_groups_round_trip_and_preserve_explicit_empty_pool(tmp_path):
    config = _mixed_config(
        {
            "priority_groups": [["remote-a", "local-b"], ["remote-c"]],
            "default": "local-b",
        }
    )
    assert config.get_ordinary_priority_groups() == [["remote-a", "local-b"], ["remote-c"]]

    path = tmp_path / "llm.toml"
    config.save_to_file(str(path))
    restored = LLMBackendConfiguration.load_from_file(str(path))
    assert restored.get_ordinary_priority_groups() == [["remote-a", "local-b"], ["remote-c"]]
    assert "backend_cloud" not in path.read_text(encoding="utf-8")

    empty = _mixed_config({"priority_groups": [], "default": "local-b"})
    assert empty.get_ordinary_priority_groups() == []


@pytest.mark.parametrize(
    "backend",
    [
        {"order": "codex"},
        {"priority_groups": ["codex"]},
        {"priority_groups": [[]]},
        {"priority_groups": [[""]]},
        {"order": ["missing"]},
        {"order": [], "priority_groups": []},
    ],
)
def test_invalid_ordinary_selector_is_rejected(backend):
    with pytest.raises(ValueError):
        LLMBackendConfiguration.load_from_dict({"backend": backend})


@pytest.mark.parametrize("retired_value", [{}, {"enabled": False}, "malformed"])
def test_backend_cloud_is_rejected_even_when_empty(retired_value):
    with pytest.raises(ValueError, match=r"backend_cloud.*\[backend\]"):
        LLMBackendConfiguration.load_from_dict({"backend": {"order": ["codex"]}, "backend_cloud": retired_value})


def test_base_backend_cloud_reports_its_source_before_override_merge(tmp_path, monkeypatch):
    base = tmp_path / "base.toml"
    base.write_text("[backend_cloud]\n", encoding="utf-8")
    override = tmp_path / "owner" / "repo" / "llm_config.toml"
    override.parent.mkdir(parents=True)
    override.write_text('[backend]\norder = ["codex"]\n', encoding="utf-8")
    monkeypatch.setattr(
        "auto_coder.llm_backend_config.resolve_repo_override_path",
        lambda _repo: str(override),
    )

    with pytest.raises(ValueError, match=str(base)):
        LLMBackendConfiguration.load_from_file(str(base), repo_name="owner/repo")


def test_quota_ranking_keeps_groups_and_first_duplicate(monkeypatch):
    observations = {
        "a": BackendQuotaEvaluation(backend_name="a", quota_surplus=-0.4, actual_remaining_ratio=0.1),
        "b": BackendQuotaEvaluation(backend_name="b", quota_surplus=0.2, actual_remaining_ratio=0.5),
        "c": BackendQuotaEvaluation(backend_name="c", quota_surplus=10.0, actual_remaining_ratio=1.0),
    }
    monkeypatch.setattr(
        "auto_coder.quota_selector.evaluate_backend_quota",
        lambda backend_name, **_kwargs: observations[backend_name],
    )

    ranked = rank_high_score_backends_by_quota(
        [["a", "b"], ["c", "a"]],
        _mixed_config({"priority_groups": [["remote-a"]]}),
        now=datetime.now(timezone.utc),
    )
    assert ranked == ["b", "a", "c"]


@pytest.mark.parametrize(
    "backends",
    [
        {"custom": {"enabled": True}},
        {"custom": {"backend_type": "invented"}, "invented": {"enabled": True}},
    ],
)
def test_selected_alias_must_resolve_to_supported_implementation(backends):
    with pytest.raises(ValueError, match="resolvable implementation type"):
        LLMBackendConfiguration.load_from_dict({"backend": {"order": ["custom", "codex"]}, "backends": backends})


def test_public_json_export_preserves_priority_groups(tmp_path):
    import json

    from click.testing import CliRunner

    from auto_coder.cli_commands_config import config_to_dict, import_config

    config = LLMBackendConfiguration.load_from_dict({"backend": {"priority_groups": [["codex", "claude"], ["qwen"]]}})
    exported = config_to_dict(config)

    assert exported["backend"] == {
        "default": "codex",
        "priority_groups": [["codex", "claude"], ["qwen"]],
    }
    restored = LLMBackendConfiguration.load_from_dict(exported)
    assert restored.get_ordinary_priority_groups() == [["codex", "claude"], ["qwen"]]

    source = tmp_path / "export.json"
    target = tmp_path / "imported.toml"
    source.write_text(json.dumps(exported), encoding="utf-8")
    result = CliRunner().invoke(import_config, ["--file", str(target), str(source)])
    assert result.exit_code == 0, result.output
    imported = LLMBackendConfiguration.load_from_file(str(target))
    assert imported.get_ordinary_priority_groups() == [["codex", "claude"], ["qwen"]]


def test_inherited_noedit_filters_task_only_backends():
    config = _mixed_config({"order": ["remote-a", "local-b"]})
    assert config.get_active_noedit_backends() == ["local-b"]
    assert config.get_noedit_default_backend() == "local-b"

    cloud_only = _mixed_config({"order": ["remote-a"]})
    assert cloud_only.get_active_noedit_backends() == []
    with pytest.raises(ValueError, match="No synchronous backend"):
        cloud_only.get_noedit_default_backend()


def test_message_manager_never_constructs_inherited_cloud_candidate(monkeypatch):
    from unittest.mock import MagicMock

    from auto_coder.cli_helpers import build_message_backend_manager

    config = _mixed_config({"order": ["remote-a", "local-b"]})
    local_client = MagicMock()
    temporary = MagicMock(
        _clients={"local-b": local_client},
        _factories={"local-b": MagicMock()},
    )
    built = MagicMock(return_value=temporary)
    final_manager = MagicMock()
    monkeypatch.setattr("auto_coder.cli_helpers.get_llm_config", lambda: config)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", built)
    noedit_instance = MagicMock(side_effect=[final_manager, final_manager])
    monkeypatch.setattr(
        "auto_coder.backend_manager.LLMBackendManager.get_noedit_instance",
        noedit_instance,
    )

    assert build_message_backend_manager() is final_manager
    assert built.call_args.kwargs["selected_backends"] == ["local-b"]
    assert built.call_args.kwargs["primary_backend"] == "local-b"


@pytest.mark.usefixtures("admitted_specification_repository_pair")
def test_ordinary_dispatch_runs_opencode_before_later_codex(monkeypatch, tmp_path):
    from unittest.mock import MagicMock

    from auto_coder.automation_config import AutomationConfig
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.issue_processor import _dispatch_issue_candidates

    monkeypatch.setenv("HOME", str(tmp_path))
    config = LLMBackendConfiguration.load_from_dict(
        {
            "backend": {"order": ["local-open", "codex"]},
            "backends": {"local-open": {"backend_type": "opencode"}},
        }
    )
    built = []
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_kwargs: config)
    monkeypatch.setattr(
        "auto_coder.cli_helpers.build_backend_manager",
        lambda **kwargs: built.append(kwargs["selected_backends"]) or MagicMock(),
    )
    monkeypatch.setattr("auto_coder.issue_processor._take_issue_actions", lambda *_args, **_kwargs: ["done"])
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)

    from tests.issue_execution_support import invoke_adopted

    execution = invoke_adopted(
        _dispatch_issue_candidates,
        "owner/repo",
        {"number": 2079},
        AutomationConfig(),
        MagicMock(),
        ["local-open", "codex"],
    )

    assert execution.result.outcome is DispatchOutcome.LOCAL_COMPLETED
    assert execution.result.backend_name == "local-open"
    assert built == [["local-open"]]


@pytest.mark.usefixtures("admitted_specification_repository_pair")
@pytest.mark.parametrize("change", ["disabled", "removed-from-order"])
def test_ranked_opensandbox_alias_rechecks_high_score_eligibility_before_transfer(tmp_path, monkeypatch, change):
    from unittest.mock import Mock

    from auto_coder import issue_processor, quota_selector
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.execution_trace import get_trace_collector
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.local_job_handoff import LocalJobStore
    from tests.issue_execution_support import invoke_adopted

    repository, number = "owner/repo", 2079
    ordinary = '[backend]\norder = ["isolated"]\n'
    high_score = "[backend_with_high_score_cloud]\n"
    order = 'order = ["isolated", "codex"]\n'
    declaration = '[backends.isolated]\nbackend_type = "codex-opensandbox"\n'
    _write_config(tmp_path, ordinary + high_score + order + declaration, monkeypatch)
    rank = quota_selector.rank_high_score_backends_by_quota

    def change_after_ranking(*args, **kwargs):
        ranked = rank(*args, **kwargs)
        assert ranked == ["isolated", "codex"]
        current = order + declaration + "enabled = false\n" if change == "disabled" else 'order = ["codex"]\n' + declaration
        (tmp_path / "llm_config.toml").write_text(ordinary + high_score + current, encoding="utf-8")
        return ranked

    monkeypatch.setattr(quota_selector, "rank_high_score_backends_by_quota", change_after_ranking)
    monkeypatch.setattr("auto_coder.codex_usage_checker.get_codex_weekly_usage", lambda **_: None)
    monkeypatch.setattr(issue_processor, "get_current_attempt", lambda *_: 0)
    monkeypatch.setattr("auto_coder.cli_helpers.build_backend_manager", Mock())
    probe = Mock(return_value=True)
    monkeypatch.setattr("auto_coder.opensandbox_issue.broker_issue_scope", probe)
    jobs = LocalJobStore()
    observed = []
    collector = get_trace_collector()
    with collector.start_execution(repository=repository, item_type="issue", item_number=number, origin="worker") as handle:
        invoke_adopted(
            issue_processor._process_issue_high_score_cloud,
            repository,
            {"number": number, "labels": [{"name": "difficult"}]},
            AutomationConfig(),
            _ordinary_issue_github(number),
            local_job_store=jobs,
            implementation_execution_id="fixture-execution",
            dispatch_observer=observed.append,
        )

    (dispatch,) = [execution.result for execution in observed]
    assert (dispatch.outcome, dispatch.provider, dispatch.backend_name) == (DispatchOutcome.LOCAL_ACCEPTED, "codex", "codex")
    probe.assert_not_called()
    (offered,) = jobs.issue_job_evidence(repository, number)
    assert offered.job.job_id == dispatch.provider_reference and not offered.job.provider_entered
    trace = collector.get_snapshot(repository=repository, item_type="issue", item_number=number)
    (refusal,) = [event for event in trace.events if event.execution_id == handle.scope.execution_id and event.stage_id == "issue.dispatch.opensandbox-scope"]
    assert refusal.outcome == "skipped" and refusal.facts["provider_started"] is False
    assert refusal.facts["reason"] == "OpenSandbox alias is no longer selected by the high-score backend pool"


@pytest.mark.usefixtures("admitted_specification_repository_pair")
def test_ordinary_dispatch_reaches_candidate_when_binding_is_attributed_to_another_attempt(monkeypatch, tmp_path):
    """Issue #2285: a legacy binding already owned by another attempt must not
    refuse an independently authorized ordinary dispatch for this attempt."""
    from unittest.mock import MagicMock

    from auto_coder.automation_config import AutomationConfig
    from auto_coder.cloud_manager import CloudManager
    from auto_coder.cloud_run import CloudRun, CloudRunRepository
    from auto_coder.issue_dispatch import DispatchOutcome, IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.issue_processor import _dispatch_issue_candidates

    monkeypatch.setenv("HOME", str(tmp_path))
    repo_name = "owner/repo"
    issue_number = 2079

    # A previous attempt ("5") was already durably accepted by a remote
    # provider and recorded in the production cloud.csv projection.
    assert CloudRunRepository(repo_name).save(CloudRun(repo_name, issue_number, 5, "codex-cloud", "old-task", "remote-old"))
    assert CloudManager(repo_name).add_session(issue_number, "old-task", "codex-cloud", "remote-old")
    owner, repository = repo_name.split("/", 1)
    imported = IssueDispatchGuard().inspect(IssueAttemptIdentity(owner, repository, issue_number, "5"))
    assert imported is not None and imported.outcome == DispatchOutcome.REMOTE_ACCEPTED

    config = LLMBackendConfiguration.load_from_dict(
        {
            "backend": {"order": ["local-open"]},
            "backends": {"local-open": {"backend_type": "opencode"}},
        }
    )
    built = []
    monkeypatch.setattr("auto_coder.llm_backend_config.get_llm_config", lambda **_kwargs: config)
    monkeypatch.setattr(
        "auto_coder.cli_helpers.build_backend_manager",
        lambda **kwargs: built.append(kwargs["selected_backends"]) or MagicMock(),
    )
    monkeypatch.setattr("auto_coder.issue_processor._take_issue_actions", lambda *_args, **_kwargs: ["done"])
    monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_args: 0)

    from tests.issue_execution_support import invoke_adopted

    execution = invoke_adopted(
        _dispatch_issue_candidates,
        repo_name,
        {"number": issue_number},
        AutomationConfig(),
        MagicMock(),
        ["local-open"],
    )

    # Ordinary dispatch (no explicit retry authorization) reaches its
    # candidate instead of being refused for attempt "5"'s sake.
    assert execution.result.outcome is DispatchOutcome.LOCAL_COMPLETED
    assert built == [["local-open"]]

    # Attempt "5"'s own accepted record is untouched.
    still_accepted = IssueDispatchGuard().inspect(IssueAttemptIdentity(owner, repository, issue_number, "5"))
    assert still_accepted is not None
    assert still_accepted.outcome == DispatchOutcome.REMOTE_ACCEPTED
    assert still_accepted.provider_reference == "old-task"


@pytest.mark.parametrize(
    "selector, expected",
    [
        ({"order": ["codex-exec-cloud"]}, True),
        ({"order": ["hosted"]}, True),
        ({"priority_groups": [["codex", "routine"]]}, True),
        ({"order": ["legacy"]}, True),
        ({"order": ["codex"]}, False),
        ({"order": ["codex", "off"]}, False),
        ({"order": []}, False),
    ],
)
def test_cloud_mode_uses_effective_ordinary_pool(selector, expected):
    from auto_coder import llm_backend_config

    config = LLMBackendConfiguration.load_from_dict(
        {
            "backend": selector,
            "backend_with_high_score_cloud": {"order": ["hosted"]},
            "backends": {
                "hosted": {"backend_type": "codex-exec-cloud"},
                "off": {"backend_type": "codex-exec-cloud", "enabled": False},
                "legacy": {"backend_type": "codex-cloud"},
                "routine": {"backend_type": "claude-routine"},
                "retired": {"backend_type": "jules"},
            },
        }
    )
    with patch.object(llm_backend_config, "get_llm_config", return_value=config) as load:
        assert llm_backend_config.is_cloud_mode_enabled("owner/repo") is expected
    load.assert_called_once_with(repo_name="owner/repo")


def test_cloud_mode_rejects_retired_only_selector(tmp_path, monkeypatch):
    from auto_coder import llm_backend_config

    _write_config(tmp_path, '[backend]\norder = ["retired"]\n[backends.retired]\nbackend_type = "jules"\n', monkeypatch)
    with pytest.raises(ValueError, match="resolvable|cyclic"):
        llm_backend_config.is_cloud_mode_enabled("owner/repo")


@pytest.mark.parametrize(
    "pool",
    [
        ["codex", "codex-opensandbox"],
        ["codex-opensandbox", "codex"],
        ["codex-opensandbox"],
        ["codex-cloud"],
        ["remote-only"],
        ["codex-cloud", "codex"],
        ["codex", "remote-only"],
        [],
    ],
)
def test_serve_separates_the_ordinary_pool_from_synchronous_managers(tmp_path, monkeypatch, pool):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from click.testing import CliRunner

    from auto_coder import cli_commands_main as cli
    from auto_coder.backend_manager import LLMBackendManager

    selector = f"priority_groups = {json.dumps([[name] for name in pool])}"
    noedit_policy = '\n[backend_for_noedit]\norder = ["codex"]\n' if not pool else ""
    _write_config(
        tmp_path,
        f'[backend]\ndefault = "codex"\n{selector}\n' '[backends.codex-cloud]\nbackend_type = "codex-cloud"\nenvironment_id = "fixture-env"\n' f'[backends.remote-only]\nbackend_type = "claude-routine"\n{noedit_policy}',
        monkeypatch,
    )
    for name in ("setup_logger", "setup_progress_footer_logging", "start_health_monitoring", "ensure_test_script_or_fail", "create_controller_client", "AutomationEngine"):
        monkeypatch.setattr(cli, name, Mock())
    monkeypatch.setattr(cli, "get_repo_or_detect", lambda *_: "owner/repo")
    prerequisites = Mock()
    monkeypatch.setattr(cli, "check_backend_prerequisites", prerequisites)
    manager = SimpleNamespace(_default_backend="codex", _all_backends=["codex"], _clients={"codex": object()}, _factories={}, close=Mock())

    def build(**kwargs):
        assert kwargs["cli_backends"] == ["codex"]
        return manager

    general = Mock(side_effect=build)
    noedit = Mock(return_value=manager)
    monkeypatch.setattr(cli, "build_backend_manager_from_config", general)
    monkeypatch.setattr(cli, "build_message_backend_manager", noedit)
    monkeypatch.setattr(LLMBackendManager, "get_llm_instance", Mock())
    monkeypatch.setattr(LLMBackendManager, "reset_singleton", Mock())
    monkeypatch.setattr(LLMBackendManager, "reset_noedit_singleton", Mock())

    start = AsyncMock()
    cli.AutomationEngine.return_value.start_automation = start
    with patch("auto_coder.webhook_server.create_app") as app, patch("uvicorn.Server") as server:
        server.return_value.serve = AsyncMock()
        result = CliRunner().invoke(cli.serve, ["--repo", "owner/repo", "--no-auto-merge"])
    assert result.exit_code == 0, result.exception
    if pool:
        prerequisites.assert_called_once_with(pool[:1])
    else:
        prerequisites.assert_not_called()
    assert general.call_count == int("codex" in pool)
    assert noedit.call_count == int("codex" in pool or not pool)
    if "codex" not in pool:
        LLMBackendManager.reset_singleton.assert_called_once_with()
    if pool and "codex" not in pool:
        LLMBackendManager.reset_noedit_singleton.assert_called_once_with()
    if not pool or pool[0] in {"codex-cloud", "remote-only"}:
        cli.ensure_test_script_or_fail.assert_not_called()
    app.assert_called_once()
    start.assert_awaited_once_with("owner/repo")
    server.return_value.serve.assert_awaited_once_with()


@pytest.mark.usefixtures("admitted_specification_repository_pair")
def test_unsupported_synchronous_alias_chain_releases_ordinary_claim(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from auto_coder.automation_config import AutomationConfig
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.issue_processor import _dispatch_issue_candidates, _ordinary_issue_candidates
    from tests.issue_execution_support import invoke_adopted

    _write_config(tmp_path, '[backend]\norder = ["outer", "codex"]\n[backends.outer]\nbackend_type = "inner"\n[backends.inner]\nbackend_type = "codex"\n', monkeypatch)
    build = MagicMock(return_value=object())
    monkeypatch.setattr("auto_coder.cli_helpers._ClientFactories.codex", build)
    monkeypatch.setattr("auto_coder.issue_processor._take_issue_actions", lambda *_args, **_kwargs: ["done"])
    execution = invoke_adopted(
        _dispatch_issue_candidates,
        "owner/repo",
        {"number": 2081},
        AutomationConfig(),
        MagicMock(),
        _ordinary_issue_candidates("owner/repo"),
    )
    assert (execution.result.outcome, execution.result.backend_name) == (DispatchOutcome.LOCAL_COMPLETED, "codex")
    build.assert_called_once()


@pytest.mark.parametrize("failure", ["prerequisite", "general", "message", None], ids=["prerequisite", "general", "message", "ready"])
@pytest.mark.parametrize(
    "selector, backends",
    [
        ('order = ["codex", "qwen"]', ["codex", "qwen"]),
        ('default = "codex-opensandbox"\npriority_groups = [["codex"], ["qwen"]]', ["codex", "qwen"]),
    ],
    ids=["order", "groups-after-opensandbox"],
)
def test_serve_keeps_strict_startup_for_existing_synchronous_pool(tmp_path, monkeypatch, failure, selector, backends):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import click
    from click.testing import CliRunner

    from auto_coder import cli_commands_main as cli
    from auto_coder.backend_manager import LLMBackendManager

    _write_config(tmp_path, f"[backend]\n{selector}\n", monkeypatch)
    for name in ("setup_logger", "setup_progress_footer_logging", "start_health_monitoring", "ensure_test_script_or_fail", "create_controller_client", "AutomationEngine"):
        monkeypatch.setattr(cli, name, Mock())
    monkeypatch.setattr(cli, "get_repo_or_detect", lambda *_: "owner/repo")
    models = {"codex": "fixture-codex", "qwen": "fixture-qwen"}
    monkeypatch.setattr(cli, "build_models_map", lambda: models)
    manager = SimpleNamespace(_default_backend="codex", _all_backends=backends, _clients={"codex": object()}, _factories={}, close=Mock())

    def check(backends):
        if failure == "prerequisite" and "qwen" in backends:
            raise click.ClickException("fixture startup prerequisite")

    prerequisites = Mock(side_effect=check)
    monkeypatch.setattr(cli, "check_backend_prerequisites", prerequisites)
    monkeypatch.setattr(cli, "build_backend_manager_from_config", Mock(return_value=manager, side_effect=RuntimeError("fixture startup general") if failure == "general" else None))
    monkeypatch.setattr(cli, "build_message_backend_manager", Mock(return_value=manager, side_effect=RuntimeError("fixture startup message") if failure == "message" else None))
    monkeypatch.setattr(LLMBackendManager, "get_llm_instance", Mock())
    monkeypatch.setattr(LLMBackendManager, "reset_singleton", Mock())
    monkeypatch.setattr(LLMBackendManager, "reset_noedit_singleton", Mock())
    with patch("auto_coder.webhook_server.create_app") as app, patch("asyncio.run", side_effect=lambda coro: coro.close()), patch("uvicorn.Server"):
        result = CliRunner().invoke(cli.serve, ["--repo", "owner/repo"])
    prerequisites.assert_called_once_with(backends)
    if failure:
        assert result.exit_code == 1
        assert f"fixture startup {failure}" in (str(result.exception) + result.output)
        app.assert_not_called()
    else:
        assert result.exit_code == 0, result.exception
        cli.build_backend_manager_from_config.assert_called_once_with(cli_models=models, cli_backends=backends)
        app.assert_called_once()


@pytest.mark.parametrize("command,action", [("create_feature_issues", "create_feature_issues"), ("fix_to_pass_tests_command", "fix_to_pass_tests")])
@pytest.mark.parametrize(
    "selector",
    [
        'order = ["codex", "codex-opensandbox"]',
        'order = ["codex", "sandbox-alias"]',
        'order = ["codex"]',
        'priority_groups = [["codex-opensandbox", "codex"]]\ndefault = "codex-opensandbox"',
        'priority_groups = [["sandbox-alias", "remote", "routine"], ["codex"]]',
    ],
)
def test_synchronous_commands_keep_codex_with_opensandbox_in_ordinary_pool(tmp_path, monkeypatch, command, action, selector):
    from unittest.mock import Mock

    from click.testing import CliRunner

    from auto_coder import cli_commands_main as cli
    from auto_coder.backend_manager import LLMBackendManager
    from auto_coder.cli_helpers import _ClientFactories

    declarations = '\n[backends.sandbox-alias]\nbackend_type = "codex-opensandbox"\n[backends.remote]\nbackend_type = "codex-cloud"\n[backends.routine]\nbackend_type = "claude-routine"\n'
    _write_config(tmp_path, "[backend]\n" + selector + declarations, monkeypatch)
    for name in ("setup_logger", "start_health_monitoring", "check_github_sub_issue_or_setup", "ensure_test_script_or_fail", "create_controller_client"):
        monkeypatch.setattr(cli, name, Mock())
    monkeypatch.setattr("auto_coder.util.gh_cache.GitHubClient", Mock())
    monkeypatch.setattr(cli, "get_repo_or_detect", lambda *_: "owner/repo")
    prerequisites = Mock()
    monkeypatch.setattr(cli, "check_backend_prerequisites", prerequisites)
    codex = Mock()
    monkeypatch.setattr(_ClientFactories, "codex", codex)
    monkeypatch.setattr(LLMBackendManager, "get_llm_instance", Mock())
    engine = Mock()
    engine.create_feature_issues.return_value = []
    engine.fix_to_pass_tests.return_value = {"success": True, "attempts": 1}
    monkeypatch.setattr(cli, "AutomationEngine", Mock(return_value=engine))

    result = CliRunner().invoke(getattr(cli, command), [])
    assert result.exit_code == 0, (result.exception, result.output)
    prerequisites.assert_called_once_with(["codex"])
    assert codex.call_count >= 1 and all(call.args == ("codex",) for call in codex.call_args_list)
    getattr(engine, action).assert_called_once()
