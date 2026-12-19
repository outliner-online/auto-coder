"""Historical parent/child settings cannot bypass the adopted specification."""

from typing import Any, Optional

import pytest

from auto_coder.automation_config import Candidate
from auto_coder.specification_work_state import WorkStateStore
from tests.test_managed_issue_intake import NEW, installation
from tests.test_managed_specification_workflow import PRODUCT

PARENT_BODY = "## Objective\n\nPreserve the tested issue behavior.\n\n## Requirements\n- REQ-001: Parent feature specification."
CHILD1_BODY = "## Objective\n\nPreserve the tested issue behavior.\n\nParent-Issue: #10\n\n## Requirements\n- REQ-001: First child specification."
REVIEWER_LOGIN = "auto-coder-reviewer[bot]"
REVIEWER_APP_ID = 990001


def make_parent(
    number: int = 10,
    title: str = "Parent Issue",
    body: str = PARENT_BODY,
    ready: bool = True,
    state: str = "open",
    total_sub_issues: int = 1,
) -> dict:
    return {
        "id": number,
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": "implementation-ready"}] if ready else [],
        "sub_issues_summary": {"total": total_sub_issues},
        "user": {"id": 1},
    }


def make_child(
    number: int = 11,
    parent_number: int = 10,
    title: str = "Child Issue",
    body: str = CHILD1_BODY,
    ready: bool = False,
    state: str = "open",
) -> dict:
    return {
        "id": number,
        "number": number,
        "title": title,
        "body": body,
        "state": state,
        "labels": [{"name": "implementation-ready"}] if ready else [],
        "parent_issue_url": f"https://api.github.com/repos/owner/repo/issues/{parent_number}",
        "parent_issue_number": parent_number,
        "sub_issues_summary": {"total": 0},
        "user": {"id": 1},
    }


class DecompositionGitHubFlow:
    """Mock GitHub client returning authoritative parent/child snapshots."""

    def __init__(self, parent: dict, children: list[dict], all_issues: Optional[list[dict]] = None):
        self.parent = dict(parent)
        self.children = [dict(c) for c in children]
        self.comments: list[dict] = []
        self.removed_labels: list[tuple[int, list[str]]] = []
        issues = list(all_issues) if all_issues is not None else [parent, *children]
        self._all_issues = {i["number"]: dict(i) for i in issues}

    def get_direct_sub_issues_strict(self, _repo: str, number: int) -> list[dict]:
        if number == self.parent["number"]:
            return [dict(c) for c in self.children]
        return []

    def get_parent_issue_details_strict(self, _repo: str, number: int) -> Optional[dict]:
        if any(c["number"] == number for c in self.children):
            return dict(self.parent)
        if number in self._all_issues:
            issue = self._all_issues[number]
            if issue.get("parent_issue_number") == self.parent["number"]:
                return dict(self.parent)
        return None

    def get_issue_dispatch_snapshot_strict(self, _repo: str, number: int) -> dict:
        if number in self._all_issues:
            return dict(self._all_issues[number])
        if number == self.parent["number"]:
            return dict(self.parent)
        for c in self.children:
            if c["number"] == number:
                return dict(c)
        raise ValueError(f"Issue {number} not found")

    def get_issue_comments_strict(self, _repo: str, _number: int) -> list[dict]:
        return list(self.comments)

    def add_comment_to_issue(self, _repo: str, number: int, body: str) -> None:
        self.comments.append({"number": number, "body": body})

    def publish_issue_review_comment(self, _repo: str, number: int, body: str, authorize_fn) -> Any:
        from auto_coder.issue_review_publication import PublicationReceipt

        comment_id = len(self.comments) + 1
        self.comments.append({"id": comment_id, "number": number, "body": body, "user": {"login": REVIEWER_LOGIN}, "performed_via_github_app": {"id": REVIEWER_APP_ID}})
        return PublicationReceipt(comment_id, REVIEWER_LOGIN, REVIEWER_APP_ID)

    def reviewer_app_identity(self, _repo: str) -> Any:
        from auto_coder.github_app_reviewer import ReviewerAppIdentity

        return ReviewerAppIdentity(login=REVIEWER_LOGIN, app_id=REVIEWER_APP_ID)

    def remove_labels(self, _repo: str, number: int, labels: list[str], item_type: str = "issue") -> None:
        assert item_type == "issue"
        self.removed_labels.append((number, list(labels)))

    def get_open_sub_issues(self, _repo: str, _number: int) -> list[int]:
        return []

    def clear_sub_issue_cache(self) -> None:
        pass

    def has_linked_pr(self, _repo: str, _number: int) -> bool:
        return False

    def get_issue_timeline(self, _repo: str, _number: int) -> list[dict]:
        return []


@pytest.mark.parametrize("enabled", [True, False])
def test_historical_decomposition_switch_never_grants_child_implementation(tmp_path, monkeypatch, _use_real_commands, enabled):
    env = installation(tmp_path, monkeypatch, children=(17, 19))
    env.config.issue_decomposition_validation = enabled
    for issue in env.github.issues.values():
        issue.update(created_at=NEW, updated_at=NEW)
    root = env.engine.observe_managed_issue(PRODUCT, 7)
    assert root.status == "tracking", root
    plan = env.workflow.plans.for_issue(PRODUCT, 17)
    assert plan.member_numbers == (17, 19)
    assert len(env.planning.pulls) == 1
    for n in (17, 19):
        result = env.engine._process_single_candidate_unified(PRODUCT, Candidate("issue", dict(env.github.issues[n]), 0), env.config)
        assert not result.success and "adoption" in result.target_reason
        assert not WorkStateStore().work(PRODUCT, n).adopted
    assert env.engine.implementation_slots is None or not env.engine.implementation_slots.active_owners()
