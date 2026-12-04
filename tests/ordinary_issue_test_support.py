"""Shared production fixtures for supported ordinary Issue dispatch tests."""

from unittest.mock import MagicMock

from click.testing import CliRunner

from auto_coder.cli_commands_main import process_issues


def write_config(tmp_path, toml_text: str, monkeypatch) -> None:
    config_path = tmp_path / "llm_config.toml"
    config_path.write_text(toml_text, encoding="utf-8")
    monkeypatch.setenv("AUTO_CODER_CONFIG_PATH", str(config_path))
    monkeypatch.setenv("HOME", str(tmp_path))


def invoke_only(repo_name: str, issue_number: int, extra_args=()):
    return CliRunner().invoke(
        process_issues,
        ["--repo", repo_name, "--github-token", "token", "--only", f"https://github.com/{repo_name}/issues/{issue_number}", *extra_args],
        catch_exceptions=False,
    )


def ordinary_issue_github(issue_number: int) -> MagicMock:
    issue = {
        "number": issue_number,
        "title": "Ordinary dispatch route",
        "body": "## Requirements\nREQ-001: Route this ordinary Issue.",
        "state": "open",
        "labels": [{"name": "implementation-ready"}],
    }
    github = MagicMock(token="token")
    github.get_item_type_strict.return_value = "issue"
    github.get_issue_dispatch_snapshot_strict.return_value = issue
    github.get_issue.return_value = issue
    github.get_issue_details.return_value = issue
    github.get_all_sub_issues.return_value = []
    github.get_direct_sub_issues_strict.return_value = []
    github.get_parent_issue_details_strict.return_value = None
    github.get_parent_issue_details.return_value = None
    github.get_issue_comments_strict.return_value = []
    github.get_open_issue_declarations.return_value = []
    github.try_add_labels.return_value = True
    return github
