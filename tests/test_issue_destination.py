"""Exercise the real Issue dispatch store, route seam and adopted implementation pair."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from urllib.error import HTTPError

import pytest

from auto_coder.automation_config import AutomationConfig
from auto_coder.issue_destination import IssueDestination, Selection, select_destination
from auto_coder.issue_dispatch import CandidateHandoff, DispatchOutcome, IssueAttemptIdentity, IssueDispatchGuard
from auto_coder.ordinary_issue_adapter import OrdinaryIssueAdapterComposition, OrdinaryIssueAdapterEffects, OrdinaryIssueAdapterInput
from tests.test_managed_implementation_contract import Scenario
from tests.test_specification_candidate_publication import PAIR, PRODUCT

pytestmark = pytest.mark.usefixtures("_use_real_commands")
IDENTITY = IssueAttemptIdentity("example", "application", 17, "first")
TARGET = "Target-Branch: release/R"


class Branches:
    def __init__(self):
        self.heads = {"release/R": "a" * 40, "main": "b" * 40}
        self.calls = []

    def get_repository_branch(self, repository, branch):
        self.calls.append((repository, branch))
        if branch == "unavailable":
            raise TimeoutError
        if branch == "redirect":
            return {"name": "main", "commit": {"sha": "b" * 40}}
        if branch not in self.heads:
            raise HTTPError("https://example.test", 404, "missing", None, None)
        return {"name": branch, "commit": {"sha": self.heads[branch]}}


@pytest.mark.parametrize("example", ["~~~\nTarget-Branch: ignored\n~~~", "\x60\x60\x60text\nTarget-Branch: ignored\n\x60\x60\x60", "> Target-Branch: ignored", "<!--\nTarget-Branch: ignored\n-->", " Target-Branch: ignored", "target-branch: ignored"])
def test_authored_only(example):
    assert select_destination(example, "main") == IssueDestination(Selection.SELECTED, "main")
    assert select_destination(example + "\n\n" + TARGET + "  ", "main") == IssueDestination(Selection.SELECTED, "release/R", True)


@pytest.mark.parametrize("value", ["", "one two", "main~", "main..other", "refs/heads/main", "-bad", "one\nTarget-Branch: one", "a.lock", "@{-1}"])
def test_invalid(value):
    assert select_destination("Target-Branch: " + value, "main").state == Selection.INVALID


def test_two_writers_contend_for_one_issue(tmp_path, monkeypatch):
    path = tmp_path / "guard.db"
    first, second = IssueDispatchGuard(path), IssueDispatchGuard(path)
    client = Branches()
    held, contending, release = Event(), Event(), Event()

    def observe(guard, trace):
        connect = guard._connect

        def traced():
            db = connect()
            db.set_trace_callback(trace)
            return db

        monkeypatch.setattr(guard, "_connect", traced)

    def pause(sql):
        if sql.startswith("INSERT INTO issue_destinations"):
            held.set()
            release.wait(10)

    observe(first, pause)
    observe(second, lambda sql: contending.set() if sql == "BEGIN IMMEDIATE" else None)
    retry = replace(IDENTITY, implementation_attempt_id="retry", repository_owner="Example")
    with ThreadPoolExecutor(2) as pool:
        winner = pool.submit(first.resolve_destination, IDENTITY, TARGET, "main", client, lambda: False)
        assert held.wait(5)
        rival = pool.submit(second.resolve_destination, retry, "Target-Branch: main", "main", client, lambda: False)
        try:
            assert contending.wait(5)
            assert not rival.done()
        finally:
            release.set()
        assert winner.result() == rival.result() == IssueDestination(Selection.SELECTED, "release/R", True)
    reopened = IssueDispatchGuard(path)
    client.heads["release/R"] = "c" * 40
    assert reopened.resolve_destination(retry, "", "main", client, lambda: True) == winner.result()
    assert client.calls[-1] == ("Example/application", "release/R")
    del client.heads["release/R"]
    assert reopened.resolve_destination(retry, "", "main", client, lambda: True).state == Selection.MISSING
    assert reopened.resolve_destination(replace(retry, issue_number=18), "", "main", client, lambda: False).branch == "main"


def test_legacy_and_untargeted(tmp_path):
    guard = IssueDispatchGuard(tmp_path / "guard.db")
    client = Branches()
    assert guard.reserve(IDENTITY, CandidateHandoff("codex", "codex")).admitted
    retry = replace(IDENTITY, implementation_attempt_id="new")
    assert guard.resolve_destination(retry, TARGET, "main", client, lambda: False).state == Selection.UNAVAILABLE
    assert guard.bound_destination(retry) is None
    assert guard.resolve_destination(retry, "", "main", client, lambda: True) == IssueDestination(Selection.SELECTED, "main")
    assert IssueDispatchGuard(guard.database_path).resolve_destination(retry, TARGET, "main", client, lambda: True) == IssueDestination(Selection.SELECTED, "main")
    assert not client.calls


def test_route_waits_for_explicit_support_and_reopens(tmp_path, monkeypatch):
    scenario = Scenario(tmp_path, runtime=True)
    client = Branches()
    monkeypatch.setattr(scenario.github, "get_repository_branch", client.get_repository_branch, raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("provider or workspace entered")

    request = OrdinaryIssueAdapterInput(
        PRODUCT, {"number": 17, "body": TARGET, "parent_issue_body": "Target-Branch: parent"}, AutomationConfig(), scenario.github, ["codex", "codex-cloud"], IDENTITY, 1, OrdinaryIssueAdapterEffects(unexpected, unexpected, unexpected, unexpected), specification_pair=PAIR
    )
    adapter = OrdinaryIssueAdapterComposition(scenario.dispatch)
    for value, reason in [("", "valid short"), ("tag-only", "Missing remote"), ("unavailable", "Cannot verify"), ("redirect", "exact remote")]:
        execution = adapter.dispatch(replace(request, issue_data={"number": 17, "body": "Target-Branch: " + value}))
        assert execution.result.outcome == DispatchOutcome.DEFERRED
        assert reason in execution.result.diagnostic
        assert scenario.dispatch.bound_destination(IDENTITY) is None
    with scenario.dispatch._connect() as db:
        db.execute("CREATE TRIGGER reject_write BEFORE INSERT ON issue_destinations BEGIN SELECT RAISE(ABORT,'write failed'); END")
    assert "IntegrityError" in adapter.dispatch(request).result.diagnostic
    assert scenario.dispatch.bound_destination(IDENTITY) is None
    with sqlite3.connect(scenario.dispatch.database_path) as db:
        db.execute("DROP TRIGGER reject_write")
    held = adapter.dispatch(request)
    assert held.result.outcome == DispatchOutcome.DEFERRED and "route cannot yet verify Target-Branch release/R" in held.result.diagnostic
    reopened = IssueDispatchGuard(scenario.dispatch.database_path)
    assert reopened.inspect(IDENTITY, import_legacy=False) is None
    assert reopened.bound_destination(IDENTITY) == IssueDestination(Selection.SELECTED, "release/R", True)
    received = []
    next_adapter = OrdinaryIssueAdapterComposition(reopened)

    def capable(req, destination):
        received.append((req.identity, destination))
        return held

    monkeypatch.setattr(next_adapter, "_targeted_dispatch", capable)
    retry = replace(IDENTITY, implementation_attempt_id="retry")
    next_adapter.dispatch(replace(request, identity=retry, authorize_new_attempt=True, issue_data={"number": 17, "body": "Target-Branch: main"}))
    assert received == [(retry, IssueDestination(Selection.SELECTED, "release/R", True))]
    assert PAIR.implementation.target_branch == "main"


def test_initial_default_survives_an_edited_retry_without_remote_read(tmp_path):
    client = Branches()
    guard = IssueDispatchGuard(tmp_path / "guard.db")
    default = guard.resolve_destination(IDENTITY, "", "main", client, lambda: False)
    assert default == IssueDestination(Selection.SELECTED, "main")
    retry = replace(IDENTITY, implementation_attempt_id="another")
    assert IssueDispatchGuard(guard.database_path).resolve_destination(retry, TARGET, "changed", client, lambda: True) == default
    assert not client.calls


def test_incomplete_legacy_history_blocks_only_targeted_work(tmp_path):
    client = Branches()
    guard = IssueDispatchGuard(tmp_path / "guard.db")
    decision = guard.resolve_destination(IDENTITY, TARGET, "main", client, lambda: True)
    assert decision.state == Selection.UNAVAILABLE and "pre-upgrade" in decision.diagnostic
    assert guard.bound_destination(IDENTITY) is None
    assert guard.resolve_destination(IDENTITY, "", "main", client, lambda: True) == IssueDestination(Selection.SELECTED, "main")
    assert not client.calls
