"""Unit checks for per-attempt argv admission; provider execution is a test double."""

from types import SimpleNamespace

import pytest

from auto_coder.backend_manager import BackendManager, run_llm_prompt
from auto_coder.exceptions import AutoCoderTimeoutError
from auto_coder.llm_backend_config import BackendConfig, LLMBackendConfiguration
from auto_coder.llm_client_base import LLMClientBase


@pytest.fixture
def manager(monkeypatch):
    names = ("review-alias", "codex")
    config = LLMBackendConfiguration(backends={name: BackendConfig(name=name, usage_limit_retry_count=0) for name in names})
    monkeypatch.setattr("auto_coder.backend_manager.get_llm_config", lambda: config)
    first = SimpleNamespace(supports_non_argv_prompt=True)
    fallback = SimpleNamespace(supports_non_argv_prompt=False)
    result = BackendManager(names[0], first, {names[0]: lambda: first, names[1]: lambda: fallback}, order=list(names), automatic_session_resume=False)
    monkeypatch.setattr(result, "check_and_reset_backend_if_needed", lambda: None)
    return result


@pytest.mark.parametrize("size", [98303, 98304, 98305])
def test_unknown_effective_transport_keeps_exact_utf8_bound(manager, monkeypatch, size):
    # Multibyte characters prove this is a byte budget, not a character bound.
    prompt = "雪" * (size // 3) + "x" * (size % 3)
    manager._get_or_create_client("review-alias").supports_non_argv_prompt = False
    calls = []

    def execute(**kwargs):
        calls.append(kwargs)
        return "independent result"

    monkeypatch.setattr(manager, "_execute_backend_with_providers", execute)
    if size > 98304:
        with pytest.raises(ValueError, match="cannot safely transport.*98305-byte.*98304-byte argv budget"):
            run_llm_prompt(prompt, backend_manager=manager, is_noedit=True, prompt_argv_max_bytes=98304)
        assert calls == []
    else:
        assert run_llm_prompt(prompt, backend_manager=manager, is_noedit=True, prompt_argv_max_bytes=98304) == "independent result"
        assert len(calls) == 1
        assert calls[0]["prompt"] == prompt and calls[0]["requested_noedit"] is True


def test_large_prompt_cannot_rotate_into_codex_named_argv_client(manager, monkeypatch):
    calls = []

    def execute(**kwargs):
        calls.append(kwargs["backend_name"])
        raise AutoCoderTimeoutError("inert timeout")

    monkeypatch.setattr(manager, "_execute_backend_with_providers", execute)
    with pytest.raises(ValueError, match="Backend 'codex' cannot safely transport"):
        run_llm_prompt("雪" * 40000, backend_manager=manager, is_noedit=True, prompt_argv_max_bytes=98304)
    assert calls == ["review-alias"]


def test_ordinary_calls_do_not_acquire_candidate_budget(manager, monkeypatch):
    manager._get_or_create_client("review-alias").supports_non_argv_prompt = False
    monkeypatch.setattr(manager, "_execute_backend_with_providers", lambda **kwargs: kwargs["prompt"])
    prompt = "雪" * 40000
    assert run_llm_prompt(prompt, backend_manager=manager, is_noedit=True) == prompt
    assert LLMClientBase.supports_non_argv_prompt is False
