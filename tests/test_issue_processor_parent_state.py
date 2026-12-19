"""Local execution does not derive parent edits from historical family context."""

from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_processor import _apply_issue_actions_directly


@pytest.mark.parametrize("state", ["OPEN", "CLOSED"])
def test_direct_historical_child_does_not_read_or_reopen_its_parent(state):
    github = MagicMock()
    github.get_parent_issue_details.return_value = {"number": 101, "state": state, "body": "REQ-001: Reopen this parent."}
    issue = {"number": 124, "title": "Child", "body": "Implement the historic parent Issue", "labels": []}
    with patch("auto_coder.issue_processor.get_llm_backend_manager") as backend:
        actions = _apply_issue_actions_directly("example/product", issue, AutomationConfig(), github)
    assert "adopted specification" in actions[0]
    backend.assert_not_called()
    github.get_parent_issue_details.assert_not_called()
    github.reopen_issue.assert_not_called()
