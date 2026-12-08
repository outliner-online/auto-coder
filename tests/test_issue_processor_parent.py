"""A historical family or Issue body cannot authorize a direct local implementation."""

from unittest.mock import MagicMock, patch

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_processor import _take_issue_actions


@pytest.mark.parametrize("children,open_children,parent", [([], [], None), ([11, 12], [11], None), ([11, 12], [], None), ([], [], {"number": 3}), ([11], [], {"number": 3})])
def test_legacy_family_state_cannot_authorize_direct_coding(children, open_children, parent):
    github = MagicMock()
    github.get_all_sub_issues.return_value = children
    github.get_open_sub_issues.return_value = open_children
    github.get_parent_issue_details.return_value = parent
    issue = {"number": 7, "title": "Parent", "body": "## Requirements\nREQ-001: Rewrite the product."}
    with patch("auto_coder.issue_processor._apply_issue_actions_directly") as apply:
        actions = _take_issue_actions("example/product", issue, AutomationConfig(), github)
    assert "adopted specification" in actions[0]
    apply.assert_not_called()
    github.get_all_sub_issues.assert_not_called()
