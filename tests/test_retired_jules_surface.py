"""Production smoke coverage for the retired Jules provider surface."""

import importlib.util
import inspect
from pathlib import Path

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.cloud_provider_instructions import SUPPORTED_CLOUD_PROVIDERS, prepare_cloud_task
from auto_coder.cloud_task_engine import CloudTaskEngine
from auto_coder.prompt_loader import load_prompts, render_prompt


@pytest.mark.parametrize(
    "module",
    (
        "auto_coder.jules_client",
        "auto_coder.jules_engine",
        "auto_coder.jules_candidate_submission",
        "auto_coder.speculative_jules_lifecycle",
        "auto_coder.jules_candidate_selection",
        "auto_coder.jules_candidate_observation",
        "auto_coder.jules_competition_ledger",
        "auto_coder.stale_jules_recovery",
    ),
)
def test_executable_jules_modules_are_not_packaged(module):
    assert importlib.util.find_spec(module) is None


def test_jules_cannot_resolve_a_transport_or_configuration():
    assert CloudTaskEngine().get_client_for_provider("jules", "owner/repo") is None
    assert "jules" not in SUPPORTED_CLOUD_PROVIDERS


def test_retired_speculative_setting_does_not_block_supported_startup(tmp_path, monkeypatch):
    config = tmp_path / ".auto-coder" / "config.toml"
    config.parent.mkdir()
    config.write_text("[jules]\nspeculative_parallelism = 0\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))

    assert AutomationConfig(repo_name="owner/repo").repo_name == "owner/repo"


def test_jules_has_no_prompt_or_provider_instruction_surface():
    prompts = load_prompts()
    assert "jules" not in prompts
    assert "jules_header" not in prompts
    assert "jules_merge_conflict_resolution" not in prompts["pr"]
    assert "jules" not in prompts["cloud_provider_instructions"]
    prepared = prepare_cloud_task("task", recipient="jules", operation="new_task", no_edit=False)
    assert prepared.prepared_task == "task"
    assert prepared.instruction_text is None


def test_jules_render_hint_is_not_an_available_prompt_surface():
    assert "is_jules" not in inspect.signature(render_prompt).parameters


def test_linked_backend_example_does_not_advertise_jules():
    example = Path(__file__).resolve().parents[1] / "docs/llm_backend_config.example.toml"
    assert "jules" not in example.read_text(encoding="utf-8").lower()


def test_active_root_operating_guide_does_not_advertise_retired_cli_switches():
    guide = Path(__file__).resolve().parents[1] / "AGENTS.md"
    instructions = guide.read_text(encoding="utf-8")
    assert "--jules-mode" not in instructions
    assert "--no-jules-mode" not in instructions
    assert "Jules Mode" not in instructions


def test_active_repair_and_selection_docs_do_not_describe_retired_routing():
    docs = Path(__file__).resolve().parents[1] / "docs/client-features"
    repair = (docs / "typed-pr-repair-dispatch.md").read_text(encoding="utf-8")
    selection = (docs / "ordinary-issue-jules-retirement.md").read_text(encoding="utf-8")
    normalized_selection = " ".join(selection.split())

    assert "Jules" not in repair
    assert "JulesClient" not in repair
    assert "fails configuration resolution before dispatch" in normalized_selection
    assert "excludes every candidate" not in selection
