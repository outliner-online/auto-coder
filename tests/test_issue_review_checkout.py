"""A historical Issue checkout cannot activate an Issue-body review after cutover."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import Mock

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.automation_engine import AutomationEngine
from auto_coder.invocation_admission import bind_invocation_target
from auto_coder.issue_review_execution import IssueReviewCheckoutError, issue_specification_execution_cwd
from auto_coder.utils import _COMMAND_EXECUTION_CWD, bind_command_execution_cwd, reset_command_execution_cwd
from tests.test_muse_msp import _repository


def git(checkout: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=checkout, check=True, capture_output=True, text=True).stdout.strip()


def checkout_for(root: Path, repository: str) -> Path:
    root.mkdir()
    checkout = _repository(root)
    git(checkout, "remote", "add", "origin", f"https://github.com/{repository}.git")
    return checkout


def configure(repository: str, value: object) -> None:
    directory = Path.home() / ".auto-coder" / repository
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "config.toml").write_text(f"[issue_review]\ncheckout = {json.dumps(value)}\n")


@dataclass(frozen=True)
class Launch:
    repository: str
    issue: str
    worktree: Path
    source: Path
    head: str
    contents: str
    thread: int


def assert_unchanged(checkout, head):
    assert git(checkout, "rev-parse", "HEAD") == head
    assert git(checkout, "status", "--porcelain") == ""
    assert (checkout / "tracked.txt").read_text() == "unchanged\n"


@pytest.mark.parametrize(
    "backend,stage,noedit",
    [("claude", "specification_validation", True), ("claude", "decomposition_validation", True), ("muse", "pr_review", True), ("muse", "specification_validation", False), ("muse", "decomposition_validation", False)],
)
def test_other_providers_and_review_kinds_keep_their_existing_directory(backend, stage, noedit, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "unrelated-controller-config"))
    token = bind_command_execution_cwd(str(tmp_path))
    try:
        with bind_invocation_target("owner/repo", "issue#1", stage), issue_specification_execution_cwd(backend, noedit):
            assert _COMMAND_EXECUTION_CWD.get() == str(tmp_path)
        assert _COMMAND_EXECUTION_CWD.get() == str(tmp_path)
    finally:
        reset_command_execution_cwd(token)


@pytest.mark.parametrize("configured", [True, False])
def test_historical_checkout_cannot_launch_an_issue_body_review(tmp_path, monkeypatch, _use_real_commands, configured):
    checkout = checkout_for(tmp_path / "historical", "owner/app")
    head = git(checkout, "rev-parse", "HEAD")
    if configured:
        configure("owner/app", str(checkout))
    github = Mock()
    engine = AutomationEngine(github, config=AutomationConfig(repo_name="owner/app"))
    launch = Mock(side_effect=AssertionError("Unexpected review provider launch"))
    with monkeypatch.context() as isolated:
        isolated.setattr(subprocess, "Popen", launch)
        assert engine.pump_issue_review_lane("owner/app") == []
        with pytest.raises(RuntimeError, match="specification pull request"):
            engine._get_review_service("owner/app")
    launch.assert_not_called()
    assert_unchanged(checkout, head)


@pytest.mark.parametrize("metadata", ["missing", "wrong", "correct"])
@pytest.mark.parametrize("inherited", ["global", "alternate-file", "parameters", "command", "include"])
def test_inherited_origin_cannot_replace_checkout_metadata(tmp_path, monkeypatch, _use_real_commands, metadata, inherited):
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    repository = "owner/selected"
    checkout = checkout_for(tmp_path / "selected", repository)
    head = git(checkout, "rev-parse", "HEAD")
    expected = f"https://github.com/{repository}.git"
    if metadata == "missing":
        git(checkout, "config", "--local", "--unset-all", "remote.origin.url")
    elif metadata == "wrong":
        git(checkout, "remote", "set-url", "origin", "https://github.com/other/repo.git")
    stale = tmp_path / "controller-gitconfig"
    stale.write_text(f'[remote "origin"]\nurl = {expected}\n[protocol]\nallow = never\n[protocol "file"]\nallow = always\n')
    if inherited == "global":
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(stale))
    elif inherited == "alternate-file":
        monkeypatch.setenv("GIT_CONFIG", str(stale))
    elif inherited == "parameters":
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'remote.origin.url={expected}'")
    elif inherited == "command":
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.origin.url")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", expected)
    else:
        git(checkout, "config", "--local", "include.path", str(stale))
    # The old unscoped query sees the stale controller value. It must not
    # establish checkout ownership, even though it names the requested repo.
    assert expected in git(checkout, "config", "--get-all", "remote.origin.url").splitlines()
    configure(repository, str(checkout))
    with bind_invocation_target(repository, "issue#29", "specification_validation"):
        with pytest.raises(IssueReviewCheckoutError):
            with issue_specification_execution_cwd("muse", True):
                pytest.fail("Inherited Git metadata must not authorize a workspace")
    for name in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
        monkeypatch.delenv(name, raising=False)
    if inherited == "include":
        git(checkout, "config", "--local", "--unset", "include.path")
    git(checkout, "config", "--local", "remote.origin.url", expected)
    with bind_invocation_target(repository, "issue#29", "specification_validation"):
        with issue_specification_execution_cwd("muse", True):
            assert _COMMAND_EXECUTION_CWD.get() == str(checkout)
    assert_unchanged(checkout, head)
