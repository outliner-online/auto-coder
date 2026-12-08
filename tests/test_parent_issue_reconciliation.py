from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest

from src.auto_coder.automation_config import AutomationConfig, Candidate
from src.auto_coder.automation_engine import AutomationEngine
from src.auto_coder.decomposition_analyzer import DecompositionAnalysisResult
from src.auto_coder.decomposition_validation_lifecycle import DecompositionValidationLifecycle
from src.auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from src.auto_coder.parent_issue_reconciliation import ParentDeclarationStatus, parse_parent_declaration
from src.auto_coder.specification_analyzer import SpecificationAnalysisResult
from src.auto_coder.specification_validation_lifecycle import SpecificationValidationLifecycle
from src.auto_coder.util.gh_cache import GitHubClient
from tests.objective_submission_fakes import record_owner_submission


class GraphGitHub(GitHubClient):
    def __init__(self, issues, parents, children):
        self.issues = issues
        self.parents = parents
        self.children = children
        self.events = []
        self.comments = []
        self.removals = []

    def get_issue_dispatch_snapshot_strict(self, _repo, number):
        return dict(self.issues[number])

    def get_open_entities_strict(self, _repo):
        return SimpleNamespace(issues=[SimpleNamespace(number=number) for number, issue in self.issues.items() if issue["state"] == "open"])

    def get_open_issue_declarations(self, _repo):
        return [dict(issue) for issue in self.issues.values() if issue["state"] == "open"]

    def get_open_issues_json(self, _repo):
        return [dict(issue) for issue in self.issues.values() if issue["state"] == "open"]

    def get_parent_issue_details_strict(self, _repo, number):
        parent = self.parents.get(number)
        return dict(self.issues[parent]) if parent is not None else None

    def get_direct_sub_issues_strict(self, _repo, number):
        return [dict(self.issues[child]) for child in self.children.get(number, [])]

    def add_sub_issue_strict(self, _repo, parent, child, _child_id):
        self.events.append("linked")
        self.parents[child] = parent
        self.children.setdefault(parent, []).append(child)

    def get_issue_comments_strict(self, _repo, _number):
        return list(self.comments)

    def add_comment_to_issue(self, _repo, number, body):
        self.comments.append({"number": number, "body": body})

    def remove_labels(self, _repo, number, labels, item_type="issue"):
        self.removals.append((number, labels, item_type))
        self.issues[number]["labels"] = []

    def close_issue(self, _repo, number, comment=None):
        self.events.append("closed")
        self.issues[number]["state"] = "closed"


def graph_issue(number, body, ready=False, state="open", created_at=None):
    return {
        "id": number * 100,
        "number": number,
        "title": f"Issue {number}",
        "body": body,
        "state": state,
        "labels": [{"name": "implementation-ready"}] if ready else [],
        "user": {"id": 1},
        "created_at": created_at or "2020-01-01T00:00:00Z",
    }


def test_family_discovery_refreshes_only_related_issues_and_records_scope():
    from src.auto_coder.execution_trace import get_trace_collector

    github = GraphGitHub(
        {100: graph_issue(100, ""), 101: graph_issue(101, "Parent-Issue: #100"), 102: graph_issue(102, ""), 900: graph_issue(900, "Parent-Issue: #899")},
        {102: 100},
        {100: [102]},
    )
    github.get_open_entities_strict = MagicMock(side_effect=AssertionError("Repository-wide cache bypass is forbidden"))
    github.get_issue_dispatch_snapshot_strict = MagicMock(wraps=github.get_issue_dispatch_snapshot_strict)
    engine = AutomationEngine(github, AutomationConfig())
    collector = get_trace_collector()
    with collector.start_execution("o/r", "issue", 100, origin="worker"):
        engine._reconcile_declared_family("o/r", 100)

    assert github.parents == {101: 100, 102: 100}
    assert {call.args[1] for call in github.get_issue_dispatch_snapshot_strict.call_args_list} <= {100, 101, 102}
    assert {101, 102} <= {call.args[1] for call in github.get_issue_dispatch_snapshot_strict.call_args_list}
    github.get_open_entities_strict.assert_not_called()
    events = [event for event in collector.get_snapshot(item_type="issue", item_number=100).events if event.stage_id == "issue.family-discovery"]
    assert events[-1].outcome == "completed"
    assert events[-1].facts == {"discovery_source": "cached-open-issue-list", "discovery_payload": "issue-bodies", "relationship_reads": "http-cache-freshness", "live_scope": "related-declarations-and-native-children", "declared_issue_numbers": [101], "authorizes_execution": False}


@pytest.mark.parametrize("fresh_body,state", [("Parent-Issue: #200", "open"), ("", "open"), ("Parent-Issue: #100", "closed")])
def test_stale_cached_declaration_cannot_materialize_child(fresh_body, state):
    github = GraphGitHub({100: graph_issue(100, ""), 101: graph_issue(101, fresh_body, state=state)}, {}, {})
    github.get_open_issue_declarations = MagicMock(return_value=[graph_issue(101, "Parent-Issue: #100")])
    engine = AutomationEngine(github, AutomationConfig())

    engine._reconcile_declared_family("o/r", 100)

    assert github.parents == {}
    assert github.events == []


def test_native_member_missing_from_cache_still_rejects_conflicting_declaration():
    from src.auto_coder.parent_issue_reconciliation import ParentSpecificationError

    github = GraphGitHub({100: graph_issue(100, ""), 101: graph_issue(101, "Parent-Issue: #200")}, {101: 100}, {100: [101]})
    github.get_open_issue_declarations = MagicMock(return_value=[])
    engine = AutomationEngine(github, AutomationConfig())

    with pytest.raises(ParentSpecificationError, match="conflicts with native parent #100"):
        engine._reconcile_declared_family("o/r", 100)

    assert github.events == []




def test_family_discovery_reuses_valid_production_list_cache():
    github = GraphGitHub({100: graph_issue(100, ""), 101: graph_issue(101, "Parent-Issue: #100")}, {101: 100}, {100: [101]})
    github._open_issues_cache_lock = RLock()
    github._open_issues_cache_repo = "o/r"
    github._open_issues_cache_time = datetime.now() - timedelta(minutes=59)
    github._open_issues_cache = [dict(issue) for issue in github.issues.values()]
    github.get_open_issue_declarations = GitHubClient.get_open_issue_declarations.__get__(github)
    github.get_issue_dispatch_snapshot_strict = MagicMock(wraps=github.get_issue_dispatch_snapshot_strict)
    engine = AutomationEngine(github, AutomationConfig())

    with patch("src.auto_coder.util.gh_cache.get_ghapi_client", side_effect=AssertionError("The valid list cache must not be refreshed")):
        engine._reconcile_declared_family("o/r", 100)

    assert github.parents == {101: 100}
    assert {call.args[1] for call in github.get_issue_dispatch_snapshot_strict.call_args_list} == {101}










@pytest.mark.parametrize("key", ["Parent-Issue", "parent_issue", "PARENT ISSUE"])
def test_parser_accepts_all_supported_keys_and_equivalent_repetitions(key: str):
    declaration = parse_parent_declaration(f" {key}: #17 \nparent-issue: 17")
    assert declaration.status is ParentDeclarationStatus.SUPPORTED
    assert declaration.parent_number == 17


@pytest.mark.parametrize(
    "body",
    [
        "Parent-Issue: #abc",
        "Parent-Issue: 0",
        "Parent-Issue: #1 trailing",
        "Parent-Issue: #1\nparent issue: #2",
    ],
)
def test_parser_rejects_every_malformed_or_ambiguous_candidate(body: str):
    declaration = parse_parent_declaration(body)
    assert declaration.status is ParentDeclarationStatus.INVALID
    assert declaration.parent_number is None










































@pytest.mark.parametrize("body", ["Blocked-By:", "", "blocked-by:   "])
def test_standalone_dependency_reconciliation_accepts_empty_declaration(body):
    from src.auto_coder.sibling_dependencies import DependencySatisfaction

    issue = graph_issue(1998, body, ready=True)
    github = GraphGitHub({1998: issue}, {}, {})
    engine = AutomationEngine(github, AutomationConfig())
    assert engine._reconcile_sibling_dependencies("o/r", 1998, issue) is DependencySatisfaction.SATISFIED
    assert github.events == []
    assert github.comments == []
    assert github.removals == []


def test_empty_dependency_declaration_does_not_bypass_native_child_validation():
    from src.auto_coder.sibling_dependencies import DependencySatisfaction

    issue = graph_issue(1998, "Blocked-By:", ready=True)
    github = GraphGitHub({1998: issue, 100: graph_issue(100, "## Objective\nTrack work.", ready=True)}, {1998: 100}, {100: [1998]})
    engine = AutomationEngine(github, AutomationConfig())
    assert engine._reconcile_sibling_dependencies("o/r", 1998, issue) is DependencySatisfaction.INVALID
    assert [number for number, _, _ in github.removals] == [1998, 100]
    assert len(github.comments) == 1


def test_empty_dependency_declaration_requires_available_parent_evidence():
    issue = graph_issue(1998, "Blocked-By:", ready=True)
    github = GraphGitHub({1998: issue}, {}, {})
    github.get_parent_issue_details_strict = MagicMock(side_effect=RuntimeError("read unavailable"))
    engine = AutomationEngine(github, AutomationConfig())
    with pytest.raises(RuntimeError, match="read unavailable"):
        engine._reconcile_sibling_dependencies("o/r", 1998, issue)
    assert github.removals == []






@pytest.mark.parametrize("role", ["standalone", "parent", "child"])
@pytest.mark.parametrize("state", ["open", "closed"])
def test_ordinary_or_explicit_observation_of_an_unsubmitted_graph_never_writes_native_relationships(tmp_path, role, state):
    body = "## Objective\nCoordinate work.\n\n## Requirements\nREQ-001: Historical text."
    parent = graph_issue(100, body, ready=True)
    child = graph_issue(101, "Parent-Issue: #100\n" + body)
    native = {100: parent, 101: child}
    for n, row in native.items():
        row.update(id=n*10, url=f"https://api.github.com/repos/owner/repo/issues/{n}", created_at="2020-01-01T00:00:00Z", updated_at="2020-01-01T00:00:00Z", user={"id": 7, "login": "owner"})
    target = 101 if role == "child" else 100
    native[target]["state"] = state
    github = GraphGitHub(native, {} if role=="standalone" else {101:100}, {} if role=="standalone" else {100:[101]})
    github.invalidate_issue_reads_for_adjudication = lambda *_: None
    github.get_issue_timeline_strict = lambda *_: []
    engine = AutomationEngine(github, AutomationConfig())
    engine._process_single_candidate_reserved = Mock()
    before = {n: dict(row) for n,row in native.items()}
    for explicit in (False, True):
        current = engine._preflight_explicit_issue_relationships("owner/repo", target)
        assert current == native[target]
        result = engine._process_single_candidate_unified("owner/repo", Candidate("issue", current, 0), engine.config, explicit_only=explicit, force=explicit)
        assert not result.success and result.target_reason
    assert github.issues == before
    assert not github.comments and not github.removals and not github.events
    engine._process_single_candidate_reserved.assert_not_called()
