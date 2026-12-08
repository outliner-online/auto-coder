"""Old local guidance settings cannot select a provider for an active operation."""

from auto_coder import cli_helpers
from auto_coder.llm_backend_config import LLMBackendConfiguration, active_repo_context, get_llm_config


def test_retired_selector_ignored_in_repository_override_and_on_save(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / "base.toml"
    base.write_text('[backend]\norder = ["muse"]\n[backend_for_noedit]\norder = ["muse"]\n[backend_issue_adversarial_validation]\norder = ["muse"]\n[backends.muse]\nbackend_type = "muse"\n')
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(base))
    override = tmp_path / ".auto-coder" / "outliner-online" / "auto-coder" / "llm_config.toml"
    override.parent.mkdir(parents=True)
    override.write_text('[backend_issue_guidance_correction]\nbackend = "codex"\n')
    with active_repo_context("outliner-online/auto-coder"):
        config = get_llm_config()
        assert config.backend_order == ["muse"]
        assert config.backend_for_noedit_order == ["muse"]
        assert cli_helpers._resolve_adversarial_validation_candidate_route("issue", config) == ["muse"]
        assert cli_helpers._resolve_adversarial_validation_candidate_route("pr", config) == []
        assert "backend_issue_guidance_correction" not in config.backends
        saved = tmp_path / "saved.toml"
        config.save_to_file(str(saved))
        assert "backend_issue_guidance_correction" not in saved.read_text()
        assert LLMBackendConfiguration.load_from_file(str(saved)).backend_order == ["muse"]
