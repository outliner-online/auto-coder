"""Regression tests for explicit and implementation session continuation."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from src.auto_coder.backend_manager import BackendManager, run_llm_prompt
from src.auto_coder.backend_provider_manager import BackendProviderManager
from src.auto_coder.exceptions import (
    AutoCoderRetryableBackendError,
    AutoCoderTimeoutError,
    AutoCoderUsageLimitError,
    LocalWriterSettlementError,
)
from src.auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration
from src.auto_coder.local_execution_boundary import get_current_local_execution_boundary
from src.auto_coder.local_session_continuation import LocalContinuationError
from src.auto_coder.opencode_client import OpenCodeClient
from src.auto_coder.utils import bind_command_execution_cwd, reset_command_execution_cwd
from tests.test_codex_exec_cloud_edits import repo  # noqa: F401
from tests.utils.workspace import write_target_test_script


class SessionClient:
    supports_retained_local_continuation = True

    def __init__(self, fresh_session_id: str | None = None) -> None:
        self.model_name = "test-model"
        self.session_id: str | None = None
        self.next_fresh_session_id = fresh_session_id
        self.fresh_prompts: list[str] = []
        self.fresh_error: Exception | None = None
        self.continued: list[tuple[str, str, bool]] = []
        self.continue_error: Exception | None = None

    def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
        self.fresh_prompts.append(prompt)
        self.session_id = self.next_fresh_session_id
        if self.fresh_error:
            raise self.fresh_error
        return "fresh response"

    def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
        self.continued.append((session_id, prompt, is_noedit))
        self.session_id = session_id
        if self.continue_error:
            raise self.continue_error
        return "continued response"

    def get_last_session_id(self) -> str | None:
        return self.session_id

    def clear_last_session_id(self) -> None:
        self.session_id = None


def _manager(tmp_path: Path, clients: dict[str, SessionClient], automatic_session_resume: bool = True) -> BackendManager:
    first_name = next(iter(clients))
    with patch("pathlib.Path.home", return_value=tmp_path):
        return BackendManager(
            default_backend=first_name,
            default_client=clients[first_name],
            factories={name: (lambda client=client: client) for name, client in clients.items()},
            order=list(clients),
            automatic_session_resume=automatic_session_resume,
        )


def test_consecutive_local_implementation_prompts_are_fresh(tmp_path):
    client = SessionClient(fresh_session_id="implementation-session")
    manager = _manager(tmp_path, {"claude": client})

    assert manager._run_llm_cli("first") == "fresh response"
    client.next_fresh_session_id = "second-session"
    assert manager._run_llm_cli("second") == "fresh response"

    assert client.fresh_prompts == ["first", "second"]
    assert client.continued == []
    assert manager._last_session_id == "second-session"


@pytest.fixture
def delivery_manager(tmp_path, monkeypatch):
    """Use real provider and backend rotation with two controlled clients."""
    metadata = tmp_path / "providers.toml"
    metadata.write_text("[review.first]\n[review.second]\n")
    providers = BackendProviderManager(str(metadata))
    config = LLMBackendConfiguration(backends={name: BackendConfig(name=name, backend_type="codex-cloud", usage_limit_retry_count=2) for name in ("review", "fallback")})
    monkeypatch.setattr("src.auto_coder.backend_manager.get_llm_config", lambda: config)
    primary, fallback = SessionClient("review-session"), SessionClient("fallback-session")
    primary.config_backend, fallback.config_backend = config.backends["review"], config.backends["fallback"]
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager("review", primary, {"review": lambda: primary, "fallback": lambda: fallback}, provider_manager=providers)
    assert providers.get_provider_count("review") == 2
    try:
        yield manager, primary, fallback
    finally:
        manager.close()


@pytest.mark.parametrize("fault", [AutoCoderUsageLimitError, AutoCoderTimeoutError])
@pytest.mark.parametrize("route", ["continuation", "fresh", "fresh_with_budget"])
def test_single_delivery_does_not_repeat_an_uncertain_submission(delivery_manager, fault, route):
    manager, primary, fallback = delivery_manager
    assert run_llm_prompt("initial", manager) == "fresh response"
    failure = fault("delivery uncertain")
    primary.fresh_error = primary.continue_error = failure
    with pytest.raises(fault) as raised:
        if route == "continuation":
            manager.continue_session("review-session", "recovery", is_noedit=True, single_delivery=True)
        else:
            run_llm_prompt("recovery", manager, is_noedit=True, prompt_argv_max_bytes=8 if route == "fresh_with_budget" else None, single_delivery=True)
    assert raised.value is failure
    assert primary.fresh_prompts == (["initial"] if route == "continuation" else ["initial", "recovery"])
    assert primary.continued == ([("review-session", "recovery", True)] if route == "continuation" else [])
    assert fallback.fresh_prompts == fallback.continued == []
    assert manager.get_current_backend_identity()[0] == "review"
    assert manager.provider_manager.get_current_provider_name("review") == "first"


def test_single_delivery_keeps_transport_budget_and_does_not_change_ordinary_rotation(delivery_manager):
    manager, primary, fallback = delivery_manager
    with pytest.raises(ValueError, match="cannot safely transport"):
        run_llm_prompt("雪", manager, prompt_argv_max_bytes=2, single_delivery=True)
    assert primary.fresh_prompts == []
    assert run_llm_prompt("fresh", manager, single_delivery=True) == "fresh response"
    primary.continue_error = AutoCoderUsageLimitError("provider limit")
    assert run_llm_prompt("ordinary", manager) == "fresh response"
    assert primary.fresh_prompts == ["fresh"]
    assert primary.continued == [("review-session", "ordinary", False)] * 4
    assert fallback.fresh_prompts == ["ordinary"]


def test_single_delivery_uses_one_authorized_retained_workspace(delivery_manager, repo, _use_real_commands, monkeypatch):  # noqa: F811
    manager, primary, fallback = delivery_manager
    primary.config_backend.backend_type = "opencode"
    write_target_test_script(repo)
    fresh = primary._run_llm_cli

    def start(prompt, is_noedit=False):
        boundary = get_current_local_execution_boundary()
        assert boundary is not None
        boundary.record_writer_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return fresh(prompt, is_noedit)

    monkeypatch.setattr(primary, "_run_llm_cli", start)
    token = bind_command_execution_cwd(str(repo))
    try:
        assert run_llm_prompt("initial", manager, is_noedit=True) == "fresh response"
        assert manager.authorize_retained_local_session_reuse("review-session").allowed
        primary.continue_error = AutoCoderUsageLimitError("uncertain local reply")
        with pytest.raises(AutoCoderUsageLimitError, match="uncertain local reply"):
            manager.continue_session("review-session", "select", is_noedit=True, single_delivery=True)
        assert primary.continued == [("review-session", "select", True)]
        assert primary.fresh_prompts == ["initial"]
        assert fallback.fresh_prompts == fallback.continued == []
        assert manager.provider_manager.get_current_provider_name("review") == "first"
    finally:
        reset_command_execution_cwd(token)


@pytest.mark.parametrize("automatic_session_resume", [False, True])
def test_unretained_explicit_local_session_fails_before_any_submission(
    tmp_path,
    automatic_session_resume,
):
    client = SessionClient(fresh_session_id="stale-session")
    client.config_backend = type("Config", (), {"backend_type": "muse"})()
    manager = _manager(
        tmp_path,
        {"renamed-local": client},
        automatic_session_resume=automatic_session_resume,
    )
    manager._last_session_id = "stale-session"
    manager._last_continue_session_resumed = True

    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session("stale-session", "full review", is_noedit=True)

    assert client.continued == []
    assert client.fresh_prompts == []
    assert manager._last_session_id == "stale-session"
    assert manager._last_continue_session_resumed is False


def test_stale_local_session_selects_fresh_execution(tmp_path):
    client = SessionClient(fresh_session_id="new-session")
    client.continue_error = RuntimeError("session not found")
    manager = _manager(tmp_path, {"claude": client})
    manager._last_session_id = "stale-session"

    assert manager._run_llm_cli("implementation context") == "fresh response"

    assert client.fresh_prompts == ["implementation context"]
    assert client.continued == []
    assert client.get_last_session_id() == "new-session"
    assert manager._last_session_id == "new-session"


def test_restored_local_session_is_history_only_for_first_fresh_call(tmp_path):
    state_dir = tmp_path / ".auto-coder"
    state_dir.mkdir()
    (state_dir / "backend_session_state.json").write_text(
        json.dumps(
            {
                "last_backend": "renamed-local",
                "last_session_id": "restored-session",
                "last_used_timestamp": 1.0,
            }
        )
    )
    client = SessionClient(fresh_session_id="current-session")
    client.config_backend = type("Config", (), {"backend_type": "muse"})()
    manager = _manager(tmp_path, {"renamed-local": client})

    assert manager.run_prompt("current task") == "fresh response"

    assert client.fresh_prompts == ["current task"]
    assert client.continued == []
    assert manager.get_last_session_id() == "current-session"


def test_fresh_local_call_does_not_report_previous_identity_when_provider_returns_none(tmp_path):
    client = SessionClient()
    client.config_backend = type("Config", (), {"backend_type": "muse"})()
    manager = _manager(tmp_path, {"renamed-local": client})
    manager._last_backend = "renamed-local"
    manager._last_session_id = "previous-session"
    client.session_id = "previous-session"

    assert manager.run_prompt("current task") == "fresh response"

    assert manager.get_last_session_id() is None
    assert client.continued == []


def test_local_history_does_not_select_retryable_continuation(tmp_path):
    client = SessionClient(fresh_session_id="persisted-session")
    client.continue_error = AutoCoderRetryableBackendError("Codex transport reconnects exhausted")
    manager = _manager(tmp_path, {"codex": client})
    manager._last_backend = "codex"
    manager._last_session_id = "persisted-session"

    assert manager._run_llm_cli("implementation context") == "fresh response"

    assert client.continued == []
    assert client.fresh_prompts == ["implementation context"]


def test_local_history_does_not_select_writer_uncertain_continuation(tmp_path):
    client = SessionClient(fresh_session_id="new-session")
    client.continue_error = LocalWriterSettlementError("writer settlement is uncertain")
    manager = _manager(tmp_path, {"opencode": client})
    manager._last_backend = "opencode"
    manager._last_session_id = "persisted-session"

    assert manager._run_llm_cli("implementation context") == "fresh response"

    assert client.continued == []
    assert client.fresh_prompts == ["implementation context"]
    assert manager._last_session_id == "new-session"


@pytest.mark.parametrize("backend_type", ["claude-routine", "codex-cloud", "jules"])
def test_cloud_alias_still_automatically_resumes_matching_history(tmp_path, backend_type):
    client = SessionClient(fresh_session_id="cloud-session")
    client.config_backend = type("Config", (), {"backend_type": backend_type})()
    manager = _manager(tmp_path, {"renamed-cloud": client})
    manager._last_backend = "renamed-cloud"
    manager._last_session_id = "cloud-session"

    assert manager._run_llm_cli("continue cloud task") == "continued response"

    assert client.fresh_prompts == []
    assert client.continued == [("cloud-session", "continue cloud task", False)]


@pytest.mark.parametrize("backend_type", ["claude-routine", "codex-cloud", "jules"])
@pytest.mark.parametrize(
    "automatic_session_resume,last_backend,last_session_id",
    [
        (False, "renamed-cloud", "remembered-session"),
        (True, "different-cloud-alias", "remembered-session"),
        (True, "renamed-cloud", None),
    ],
    ids=["automatic-resume-disabled", "different-remembered-alias", "missing-session-id"],
)
def test_cloud_alias_selects_fresh_when_automatic_resume_predicates_are_incomplete(
    tmp_path,
    backend_type,
    automatic_session_resume,
    last_backend,
    last_session_id,
):
    client = SessionClient(fresh_session_id="new-cloud-session")
    client.config_backend = type("Config", (), {"backend_type": backend_type})()
    manager = _manager(
        tmp_path,
        {"renamed-cloud": client},
        automatic_session_resume=automatic_session_resume,
    )
    manager._last_backend = last_backend
    manager._last_session_id = last_session_id

    assert manager.run_prompt("fresh cloud task") == "fresh response"

    assert client.fresh_prompts == ["fresh cloud task"]
    assert client.continued == []
    assert manager.get_last_session_id() == "new-cloud-session"


def test_ordinary_local_call_resets_previous_continuity_indicator(tmp_path):
    client = SessionClient(fresh_session_id="old-session")
    client.config_backend = type("Config", (), {"backend_type": "opencode"})()
    manager = _manager(tmp_path, {"renamed-local": client})
    manager._last_continue_session_resumed = True

    assert manager.run_prompt("fresh task") == "fresh response"

    assert manager._last_continue_session_resumed is False
    assert client.continued == []


def test_unretained_session_refuses_before_writer_error_or_replacement(tmp_path):
    opencode = SessionClient(fresh_session_id="opencode-session")
    opencode.continue_error = LocalWriterSettlementError("writer settlement is uncertain")
    fallback = SessionClient(fresh_session_id="fallback-session")
    manager = _manager(tmp_path, {"opencode": opencode, "codex": fallback}, automatic_session_resume=False)

    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session("opencode-session", "review", is_noedit=True)

    assert opencode.continued == []
    assert opencode.fresh_prompts == []
    assert fallback.fresh_prompts == []
    assert manager.get_current_backend_identity()[0] == "opencode"
    assert manager._last_continue_session_resumed is False


def test_unretained_session_refuses_before_usage_error_or_rotation(tmp_path):
    claude = SessionClient(fresh_session_id="claude-session")
    claude.continue_error = AutoCoderUsageLimitError("usage limit")
    codex = SessionClient(fresh_session_id="codex-session")
    manager = _manager(tmp_path, {"claude": claude, "codex": codex}, automatic_session_resume=False)

    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session("claude-session", "review", is_noedit=True)

    assert claude.fresh_prompts == []
    assert codex.fresh_prompts == []


def test_unsupported_explicit_continuation_fails_before_provider_or_fresh_submission(tmp_path):
    client = SessionClient(fresh_session_id="session")
    client.supports_retained_local_continuation = False
    manager = _manager(tmp_path, {"codex": client}, automatic_session_resume=False)

    with pytest.raises(RuntimeError, match="cannot prove retained-workspace"):
        manager.continue_session("session", "continue")

    assert client.continued == []
    assert client.fresh_prompts == []
    assert manager._last_continue_session_resumed is False


@pytest.mark.parametrize(
    "continuation_error",
    [
        AutoCoderTimeoutError("Muse continuation timed out"),
        AutoCoderUsageLimitError("Muse quota exhausted"),
    ],
    ids=["timeout", "usage-limit"],
)
def test_unretained_muse_session_refuses_before_execution_error_or_fallback(tmp_path, continuation_error):
    muse = SessionClient(fresh_session_id="exact-session")
    muse.continue_error = continuation_error
    fallback = SessionClient(fresh_session_id="fallback-session")
    manager = _manager(tmp_path, {"muse": muse, "codex": fallback}, automatic_session_resume=False)

    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session("exact-session", "review follow-up", is_noedit=True)

    assert muse.continued == []
    assert muse.fresh_prompts == []
    assert fallback.fresh_prompts == []
    assert manager.get_current_backend_identity()[0] == "muse"
    assert manager._last_continue_session_resumed is False


def test_unretained_session_resets_continuity_before_adapter_error(tmp_path):
    client = SessionClient(fresh_session_id="session")
    client.continue_error = OSError("unexpected transport failure")
    manager = _manager(tmp_path, {"codex": client}, automatic_session_resume=False)
    manager._last_continue_session_resumed = True

    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session("session", "review", is_noedit=True)

    assert manager._last_continue_session_resumed is False
    assert client.fresh_prompts == []


def test_empty_explicit_session_is_rejected_without_claiming_continuity(tmp_path):
    client = SessionClient()
    manager = _manager(tmp_path, {"muse": client}, automatic_session_resume=False)
    manager._last_continue_session_resumed = True

    with pytest.raises(ValueError, match="Session ID must be nonempty"):
        manager.continue_session("", "review", is_noedit=True)

    assert manager._last_continue_session_resumed is False
    assert client.continued == []
    assert client.fresh_prompts == []


def test_unretained_opencode_session_refuses_before_adapter_preflight(tmp_path, monkeypatch):
    class PreflightClient(SessionClient):
        command = ["opencode"]

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            self.continued.append((session_id, prompt, is_noedit))
            self.session_id = session_id
            OpenCodeClient._verify_resumable_session_in_current_workspace(self, session_id=session_id, cwd=tmp_path, env={})
            raise AssertionError("continued task must not be submitted")

    client = PreflightClient(fresh_session_id="prior-session")
    manager = _manager(tmp_path, {"opencode": client}, automatic_session_resume=False)
    manager._last_session_id = "prior-session"
    import subprocess

    original_run = subprocess.run

    def unreadable_session_list(command, *args, **kwargs):
        if command[:2] == ["opencode", "session"]:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")
        return original_run(command, *args, **kwargs)

    monkeypatch.setattr(
        "src.auto_coder.opencode_client.subprocess.run",
        unreadable_session_list,
    )

    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session("prior-session", "continue", is_noedit=True)

    assert client.continued == []
    assert client.fresh_prompts == []
    assert manager._last_session_id == "prior-session"
    assert manager._last_continue_session_resumed is False
