"""Ordinary Issue admission and runner replay with an offline native CLI stream."""

import sqlite3
from dataclasses import replace

import pytest

from auto_coder import cli_helpers, codex_exec_cloud_push
from auto_coder.codex_exec_cloud_progress import CloudProgressStore
from auto_coder.invocation_process_supervisor import InvocationOutcome as SupervisedOutcome
from auto_coder.invocation_process_supervisor import InvocationProcessSupervisor, SupervisedInvocationResult, WriterState
from auto_coder.issue_job_workspace import IssueJobWorkspaceProducer
from auto_coder.local_job_handoff import InvocationOutcome, LocalJobState, StartNotificationState
from tests.test_codex_exec_cloud_client import DONE, SECOND_THREAD_ID, START, THREAD, THREAD_ID, _message
from tests.test_codex_exec_cloud_progress import _line
from tests.test_local_issue_destination import REPO, LocalRoute, git
from tests.test_local_issue_start_notification import DefinitelyUnsentError, RecordingGitHub, _wait_for_state, notification_marker

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.mark.parametrize("case", ["cannot_fix", "failed_exit", "missing", "conflicting", "foreign_receipt", "incomplete", "restart"])
def test_ordinary_cloud_issue_start_notification(tmp_path, monkeypatch, case):
    number = 6240
    build = cli_helpers.build_backend_manager
    route = LocalRoute(tmp_path, monkeypatch, issue_numbers=(number,))
    backend = route.llm_config.backends["controlled-local"]
    backend.backend_type = "codex-exec-cloud"
    backend.environment_id = "asenvcfg_synthetic"
    backend.environment_repository = REPO
    monkeypatch.setattr(cli_helpers, "get_llm_config", lambda: route.llm_config)
    monkeypatch.setattr("auto_coder.codex_exec_cloud_client.get_llm_config", lambda **_: route.llm_config)
    monkeypatch.setattr(cli_helpers, "build_backend_manager", build)
    monkeypatch.setenv("AUTO_CODER_DEFER_LOCAL_TESTS", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    url = f"https://github.com/{REPO}.git"
    git(route.source, "remote", "set-url", "origin", url)
    workspace_git = IssueJobWorkspaceProducer._git
    delivery_git = codex_exec_cloud_push._git

    def fetch_workspace(root, *args, **kwargs):
        if args[:3] == ("fetch", "--no-tags", "origin"):
            args = (*args[:2], str(route.remote), *args[3:])
        return workspace_git(root, *args, **kwargs)

    def cloud_git(root, *args):
        if args[:2] == ("ls-remote", "--refs"):
            assert args[2] == url
            args = (*args[:2], str(route.remote), *args[3:])
        return delivery_git(root, *args)

    monkeypatch.setattr(IssueJobWorkspaceProducer, "_git", staticmethod(fetch_workspace))
    monkeypatch.setattr(codex_exec_cloud_push, "_git", cloud_git)
    events = [THREAD]
    if case == "conflicting":
        events.append(dict(THREAD, thread_id=SECOND_THREAD_ID))
    events.extend([START, _message("CANNOT_FIX"), DONE])
    calls = []
    monkeypatch.setenv("AUTOCODER_CODEX_CLI", "/synthetic/codex")

    def cloud_transport(_supervisor, request, *, boundary):
        calls.append(request)
        assert request.executable == "/synthetic/codex"
        assert request.arguments == ("exec", "--cloud", "--json", "--env", backend.environment_id, "--model", "test", "-")
        assert "Reserved new ref: refs/heads/auto-coder/staging/" in request.prompt
        assert route.jobs.get_start_notification(job_id) is None
        lines = [] if case == "missing" else [_line(event) for event in events]
        for line in lines:
            request.stdout_observer(line.encode())
            assert route.jobs.get_start_notification(job_id) is None
        failed = case == "failed_exit"
        boundary.record_direct_process_completion(request.invocation_id)
        if failed:
            boundary.record_backend_failure(request.invocation_id, "synthetic provider failure")
        else:
            boundary.record_backend_success(request.invocation_id)
            boundary.record_violation_observation(request.invocation_id)
        return SupervisedInvocationResult(
            request.invocation_id,
            SupervisedOutcome.FAILED if failed else SupervisedOutcome.SUCCEEDED,
            WriterState.DIRECT_PROCESS_STOPPED,
            int(failed),
            "".join(lines),
            "",
            direct_process_complete=True,
            started=True,
            completed=True,
            stdout_complete=case != "incomplete",
        )

    monkeypatch.setattr(InvocationProcessSupervisor, "run", cloud_transport)
    if case == "foreign_receipt":
        read = CloudProgressStore.read

        def foreign_receipt(store, execution_id, *, owner=None):
            proof = read(store, execution_id, owner=owner)
            return replace(proof, identity=replace(proof.identity, invocation_id="other-invocation")) if proof else None

        monkeypatch.setattr(CloudProgressStore, "read", foreign_receipt)
    comments = RecordingGitHub()

    def post(repository, target, body):
        assert (repository, target) == (REPO, number)
        if case == "restart" and route.github.add_comment_to_issue.call_count == 1:
            raise DefinitelyUnsentError("offline pre-send deferral")
        comments.add_comment_to_issue(repository, target, body)

    route.github.add_comment_to_issue.side_effect = post
    route.github.get_issue_comments_strict.side_effect = comments.get_issue_comments_strict

    job_id = route.admit(number)
    assert route.jobs.get_start_notification(job_id) is None
    assert calls == []
    route.github.add_comment_to_issue.assert_not_called()
    job = route.run(job_id)
    assert job.backend_name == "controlled-local"
    assert job.cloud_edit_transport == "push"
    assert job.invocation_outcome == (InvocationOutcome.CANNOT_FIX if case in {"cannot_fix", "incomplete", "restart"} else InvocationOutcome.FAILED)
    with sqlite3.connect(route.jobs.path) as db:
        ((execution, invocation, workspace, job_id, repo, target, incarnation, owner, resumed, thread, status),) = db.execute("SELECT * FROM codex_cloud_starts").fetchall()
    assert execution and invocation and execution != invocation
    assert (job_id, repo, target, incarnation, owner, resumed) == (job.job_id, REPO, number, job.execution_incarnation, job.runner_owner, "")
    assert (thread, status) == {"missing": (None, "unobserved"), "conflicting": (None, "invalid")}.get(case, (THREAD_ID, "observed"))
    (request,) = calls
    assert (str(request.result_root), request.invocation_id) == (workspace, invocation)
    _wait_for_state(route.jobs, job.job_id, StartNotificationState.DEFINITELY_UNSENT if case == "restart" else StartNotificationState.CONFIRMED)
    assert comments.posts == (0 if case == "restart" else 1)

    assert route.finalize(job.job_id).disposition == job.invocation_outcome.value
    assert route.jobs.get(job.job_id).state is LocalJobState.SETTLED
    route.reopen()
    runner = route.runtime().new_runner(capacity=1, job_ids=frozenset({job.job_id}))
    try:
        assert runner.poll() == runner.poll() == 0
    finally:
        runner.close(wait=True)
    _wait_for_state(route.jobs, job.job_id, StartNotificationState.CONFIRMED)
    assert route.github.add_comment_to_issue.call_count == (2 if case == "restart" else 1)
    (comment,) = comments.comments
    body = comment["body"]
    assert all(call.args == (REPO, number, body) for call in route.github.add_comment_to_issue.call_args_list)
    assert body.startswith("Auto-Coder started a Codex Cloud Issue implementation client dispatch.\n\n")
    assert f"Implementation attempt: `{job.job_id}`" in body
    assert body.count(notification_marker(job.job_id)) == 1
    if case in {"cannot_fix", "failed_exit", "restart"}:
        assert f"Codex thread URL: `codex://threads/{THREAD_ID}?hostId=durable`" in body
    else:
        assert "Codex thread URL:" not in body
    assert SECOND_THREAD_ID not in body
    with sqlite3.connect(route.jobs.path) as db:
        assert db.execute("SELECT execution_id FROM codex_cloud_starts").fetchall() == [(execution,)]
    assert calls == [request]
    assert route.pushes == route.creates == []
