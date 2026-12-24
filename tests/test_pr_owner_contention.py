"""Exercise linked-owner waits through ordinary PR intake, admission and review."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from auto_coder.automation_engine import AutomationEngine
from auto_coder.cli_helpers import AdversarialValidationAvailability
from auto_coder.dashboard_detail import evidence_rows
from auto_coder.entity_invalidation import EntityIdentity
from auto_coder.execution_trace import TraceCollector, get_trace_collector
from auto_coder.github_app_reviewer import ReviewerAppIdentity
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.utils import CommandExecutor, CommandResult
from tests.test_pr_adversarial_review_audit import ISSUE_NUMBER, PASS_PAYLOAD, PR_NUMBER, REPO_NAME, MockReviewerClient, _build_backend_manager, _build_config, _build_github_client, _build_pr_data, audit_store  # noqa: F401
from tests.test_pr_lifecycle_contract import _simulated_pr_review_worktree


@pytest.mark.parametrize("case", ["same", "changed", "red", "restart", "active", "other"])
def test_linked_owner_wait(tmp_path, monkeypatch, audit_store, case):
    monkeypatch.setattr(TraceCollector, "_instance", None)
    monkeypatch.setenv("AUTO_CODER_INVALIDATION_DB", str(tmp_path / "queue.db"))
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    monkeypatch.chdir(tmp_path)
    pr = EntityIdentity(REPO_NAME, "pr", PR_NUMBER)
    owner = ImplementationOwner("issue", ISSUE_NUMBER)
    busy = ImplementationOwner("issue", 7) if case == "other" else owner
    slots = ImplementationSlotRepository(REPO_NAME, 2, tmp_path / "slots.json")
    execution = slots.start_execution(busy)
    assert execution and slots.available_normal_slots() == 1
    head = "a" * 40
    base = "c" * 40
    github = _build_github_client(head, base_sha=base)
    github.get_issue_strict.return_value = github.get_issue.return_value
    github.get_issue_details.return_value = github.get_issue.return_value
    github.get_connected_prs.return_value = [PR_NUMBER]
    github.has_unresolved_review_threads.return_value = False

    def metadata(*args, **kwargs):
        return dict(_build_pr_data(head, base_sha=base), mergeable=True, mergeStateStatus="clean")

    for read in (github.get_pull_request_metadata_strict, github.get_pull_request_routing_metadata_strict, github.get_pull_request_repair_metadata_strict, github.get_pull_request, github.get_pr_details):
        read.side_effect = metadata

    run = CommandExecutor.run_command

    def git_read(command, *args, **kwargs):
        if command == ["git", "rev-parse", "HEAD"] and kwargs.get("cwd") == str(tmp_path / "review"):
            return CommandResult(True, head, "", 0)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(git_read))
    ci = []
    published = []
    red = False

    def checks(*args, ref, **kwargs):
        ci.append((ref, red))
        return {"check_runs": [{"id": 1, "name": "PR Tests", "status": "completed", "conclusion": "failure" if red else "success", "head_sha": ref, "app": {"id": 1}}]}

    api = SimpleNamespace(pulls=SimpleNamespace(get=metadata), checks=SimpleNamespace(list_for_ref=checks), actions=SimpleNamespace(list_workflow_runs_for_repo=lambda *a, **kw: {"workflow_runs": []}))
    reviewer = MockReviewerClient("reviewer", [PASS_PAYLOAD])
    manager = _build_backend_manager(monkeypatch, {"reviewer": reviewer}, "reviewer")
    monkeypatch.setattr("auto_coder.cli_helpers.resolve_adversarial_validation_availability", lambda **kw: AdversarialValidationAvailability(backend_manager=manager))
    identity = ReviewerAppIdentity("auto-coder-reviewer[bot]", 1)

    def request(_self, method, path, _token, json=None):
        if method == "GET" and path == f"/repos/{REPO_NAME}/pulls/{PR_NUMBER}":
            return SimpleNamespace(json=metadata)
        if method == "GET" and path.startswith(f"/repos/{REPO_NAME}/pulls/{PR_NUMBER}/comments?"):
            return SimpleNamespace(json=lambda: [])
        assert method == "POST"
        published.append((path, json["commit_id"], json["event"]))
        return SimpleNamespace(json=lambda: {"id": 1})

    def admissions():
        return [e for e in get_trace_collector().get_snapshot(repository=REPO_NAME, item_type="pr", item_number=PR_NUMBER).events if e.stage_id == "pr.implementation-admission" and e.kind == "stage-result"]

    def engine_for_store():
        engine = AutomationEngine(github, _build_config())
        engine.implementation_slots = slots
        return engine

    def assert_exclusive():
        assert slots.active_execution_ids(owner) == (execution,)
        assert not ci and not reviewer.calls and not published
        assert all(call[0].startswith(("get_", "has_", "is_")) for call in github.method_calls), github.method_calls

    async def scenario():
        nonlocal head, red
        engine = engine_for_store()
        await engine.invalidate_entity(REPO_NAME, "pr", PR_NUMBER, delivery_id="initial")
        worker = asyncio.create_task(engine._worker_loop(REPO_NAME, 0))
        tasks = [worker]
        try:
            await asyncio.wait_for(engine.queue.join(), 5)
            if case != "other":
                assert [(e.outcome, e.facts["owner"], e.facts["reason"]) for e in admissions()] == [("deferred", owner.key, "active execution already exists")]
                assert_exclusive()
                wait = engine.invalidations.get_deferred(pr)
                assert wait is not None
                assert (wait.identity, wait.generation, wait.reason, wait.api_origin) == (pr, 1, "active execution already exists", "pr-processing-cycle")
                assert admissions()[0].facts["retry_not_before"] == wait.retry_not_before
                row = evidence_rows(admissions())[0]
                assert row["outcome"] == "deferred" and "retry_not_before:" in row["facts"]
                assert 55 < engine.invalidations.seconds_until_next_ready(REPO_NAME) <= 60
                assert 55 < wait.retry_not_before - time.time() <= 60
                assert engine.invalidations.pending_count(REPO_NAME) == 1
                if case == "restart":
                    assert not await engine.invalidate_entity(REPO_NAME, "pr", PR_NUMBER, delivery_id="initial")
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
                    engine = engine_for_store()
                    engine.invalidations.recover(REPO_NAME)
                    assert engine.invalidations.get_deferred(pr) == wait
                    tasks.append(asyncio.create_task(engine._worker_loop(REPO_NAME, 0)))
                if case != "active":
                    slots.finish_execution(owner, execution)
                if case == "changed":
                    head = "b" * 40
                    github.get_pull_request_metadata_strict.return_value = metadata()
                    github.get_pull_request_head_sha_strict.return_value = head
                red = case == "red"
                # Advance wall time to just before expiry. The scheduler owns the wake.
                now = time.time
                offset = wait.retry_not_before - now() - 0.1
                monkeypatch.setattr(time, "time", lambda: now() + offset)
                tasks.append(asyncio.create_task(engine._invalidation_loop(REPO_NAME)))
                async with asyncio.timeout(5):
                    while len(admissions()) < 2:
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(engine.queue.join(), 5)
                if case == "active":
                    assert_exclusive()
                    assert [event.outcome for event in admissions()] == ["deferred", "deferred"]
                    retained = engine.invalidations.get_deferred(pr)
                    assert retained and retained.retry_not_before > wait.retry_not_before + 59
                    return
            assert [event.outcome for event in admissions()] == (["completed"] if case == "other" else ["deferred", "completed"])
            assert admissions()[-1].facts["owner"] == owner.key
            assert engine.invalidations.pending_count(REPO_NAME) == 0
            assert ci and set(ci) == {(head, red)}
            assert reviewer.calls == ([] if red else ["fresh"])
            assert published == ([] if red else [(f"/repos/{REPO_NAME}/pulls/{PR_NUMBER}/reviews", head, "APPROVE")])
            if case == "other":
                assert slots.active_execution_ids(busy) == (execution,)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    with (
        patch("auto_coder.util.gh_cache.get_ghapi_client", return_value=api),
        patch("auto_coder.util.github_action._ci_api_for", return_value=api),
        patch("auto_coder.util.github_action._ci_authority_key", return_value="controlled-token"),
        patch("auto_coder.pr_processor.resolve_reviewer_app_identity", return_value=identity),
        patch("auto_coder.github_app_reviewer.load_reviewer_app_config", return_value=SimpleNamespace(app_id="1")),
        patch("auto_coder.github_app_reviewer.GitHubAppReviewer.get_identity", return_value=identity),
        patch("auto_coder.github_app_reviewer.GitHubAppReviewer._installation_token", return_value="reviewer-token"),
        patch("auto_coder.github_app_reviewer.GitHubAppReviewer._request", side_effect=request, autospec=True),
        patch("auto_coder.pr_processor.isolated_pr_head_worktree", side_effect=lambda repo, number, sha: _simulated_pr_review_worktree(tmp_path / "review", sha)),
    ):
        asyncio.run(scenario())
