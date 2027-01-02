"""Managed Cloud transport with real Git objects and offline remote readback."""

import json
import os
import re
import shlex
import shutil
import subprocess
from contextlib import closing
from contextvars import copy_context
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from auto_coder.local_job_handoff import LocalJobStore
from auto_coder.local_session_continuation import LocalContinuationError
from auto_coder.muse_background_observation import bind_muse_job_observation
from auto_coder.utils import CommandExecutor, bind_command_execution_cwd
from auto_coder.worktree_utils import WorkspaceHandoffError, isolated_local_llm_worktree
from tests.test_codex_exec_cloud_client import DONE, THREAD, THREAD_ID, _message, _result, _stream_results, client  # noqa: F401
from tests.test_codex_exec_cloud_continuation import SUMMARY, cumulative_responses  # noqa: F401
from tests.test_codex_exec_cloud_edits import _git, repo  # noqa: F401
from tests.test_codex_exec_cloud_progress import _bound_job

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def _route_fixture_git_transfers(monkeypatch, tmp_path, remote, url):
    # Route transfers alone. The production URL checks see the actual configured origin.
    executable = shutil.which("git")
    assert executable
    shim = tmp_path / "git"
    shim.write_text("""#!/bin/bash
set -eu
case "$1" in
    push) echo "$*" >> "$FIXTURE/pushes" ;;
    ls-remote) if [ "$2" = --get-url ]; then exec "$REAL_GIT" "$@"; fi ;;
    fetch) ;;
    *) exec "$REAL_GIT" "$@" ;;
esac
exec "$REAL_GIT" -c "url.$FIXTURE_REMOTE.insteadOf=$FIXTURE_URL" "$@"
""")
    shim.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("REAL_GIT", executable)
    monkeypatch.setenv("FIXTURE", str(tmp_path))
    monkeypatch.setenv("FIXTURE_URL", url)
    monkeypatch.setenv("FIXTURE_REMOTE", str(remote))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")


def _assert_bootstrap(prompt, source, base, repository="owner/repo", *, review=False):
    if review:
        assert f"BASE_COMMIT: {base}\nACTION_SUMMARY: your explanation\n<<<PATCH>>>\n<<<END_PATCH>>>" in prompt
        assert "Leave the reserved ref unused. Do not commit or push." in prompt
    else:
        assert "<<<PATCH>>>" not in prompt
    assert "Never inspect, read, use,\nedit or reconfigure the initial checkout or its origin" in prompt
    assert "Do not retry or use another route" in prompt
    assert "Never inspect or\nchange credentials, switch transports, change origin" in prompt
    assert "Only if there is no checkout" not in prompt
    before, marker, rest = prompt.partition("set -e\n")
    assert marker and "git " not in before.lower()
    setup, after = rest.split("\n\n", 1)
    create, enter, guard, init, origin, fetch_url, push_url, fetch, fetched, detach, head, report = setup.splitlines()
    assert create == "scratch=$(mktemp -d /tmp/auto-coder-cloud.XXXXXXXX)"
    assert enter == 'cd -- "$scratch"'
    assert guard.startswith('test -z "') and "GIT_DIR" in guard and "git " not in guard
    assert init == "git init"
    url = f"https://github.com/{repository}.git"
    assert origin == f"git remote add origin {url}"
    assert fetch_url == f'test "$(git remote get-url --all origin)" = "{url}"'
    assert push_url == f'test "$(git remote get-url --push --all origin)" = "{url}"'
    assert shlex.split(fetch) == ["git", "fetch", "--no-tags", "--no-recurse-submodules", "origin", source]
    assert fetched == f'test "$(git rev-parse FETCH_HEAD)" = "{base}"'
    assert detach == f"git switch --detach {base}"
    assert head == f'test "$(git rev-parse HEAD)" = "{base}"'
    assert report == "pwd"
    assert "Use only that printed scratch path" in after
    ref = prompt.split("Reserved new ref: ")[1].splitlines()[0]
    assert [line for line in after.splitlines() if line.startswith("git push ")] == [f"git push --porcelain --no-follow-tags --force-with-lease={ref}: origin HEAD:{ref}"]
    assert "An up-to-date result is not creation." in after
    return marker + setup


def _initial_checkout_preflight(prompt):
    assert "Your first repository action is to invoke the Cloud runtime shell tool" in prompt
    assert "mktemp" not in prompt
    assert "git fetch" not in prompt
    assert "git remote add" not in prompt
    _, marker, rest = prompt.partition("set -e\n")
    assert marker
    preflight, _ = rest.split("\n\n", 1)
    assert "git switch" not in prompt
    assert "git symbolic-ref" not in preflight
    assert 'cd -- "$root" 2>/dev/null' in preflight
    assert "--no-optional-locks" in preflight
    return marker + preflight


@pytest.mark.parametrize("initial", ["kitamura-tetsuo/outliner", "unrelated/other", "outliner-online/outliner", None])
@pytest.mark.parametrize("outcome", ["exact", "changed", "denied", "wrong_fetch", "wrong_push", "suffixless_fetch", "suffixless_push"])
def test_rendered_setup_never_uses_initial_checkout(repo, tmp_path, initial, outcome):  # noqa: F811
    from auto_coder.prompt_loader import render_prompt

    if initial:
        _git(repo, "remote", "add", "origin", f"https://github.com/{initial}")
    original = (repo / ".git/config").read_bytes()
    base = _git(repo, "rev-parse", "HEAD").strip()
    mirror = tmp_path / "source.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(mirror))
    source = "refs/heads/development"
    tip = _git(mirror, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", "HEAD^{tree}", "-p", base, "-m", "development").strip()
    _git(mirror, "update-ref", source, tip)
    expected = base if outcome == "changed" else tip
    repository = "outliner-online/outliner"
    setup = render_prompt("codex_exec_cloud.scratch_setup", include_header=False, base=expected, source_ref=source, repository=repository)
    prompt = render_prompt("codex_exec_cloud.push", checkout_setup=setup, checkout_kind="scratch", include_header=False, repository=repository, base=expected, source_ref=source, ref="refs/heads/auto-coder/staging/" + "a" * 64, task_prompt="git status")
    setup = _assert_bootstrap(prompt, source, expected, repository)
    assert prompt.index(setup) < prompt.index("git status")
    # Run only the rendered setup. Confine temporary files to the fixture,
    # trace every Git cwd and route the fetch to a local bare mirror only.
    clone_url = "https://github.com/outliner-online/outliner.git"
    mismatch = clone_url.removesuffix(".git") if outcome.startswith("suffixless_") else "https://github.com/other/project.git"
    harness = """
    mktemp() { command mktemp -d "$FIXTURE/auto-coder-cloud.XXXXXXXX"; }
    git() {
        printf '%s %s\\n' "$PWD" "$1" >> "$FIXTURE/trace"
        if [ "$1" = fetch ]; then
            if [ "$OUTCOME" = denied ]; then return 1; fi
            command git -c "url.$FIXTURE/source.git.insteadOf=$CLONE_URL" "$@"
        elif [ "$1" = remote ] && [ "$2" = get-url ] && [[ "$OUTCOME" == *_fetch ]]; then
            command git -c "url.$MISMATCH.insteadOf=$CLONE_URL" "$@"
        elif [ "$1" = remote ] && [ "$2" = get-url ] && [[ "$OUTCOME" == *_push ]]; then
            command git -c "remote.origin.pushurl=$MISMATCH" "$@"
        else
            command git "$@"
        fi
    }
    """
    env = dict(os.environ, FIXTURE=str(tmp_path), OUTCOME=outcome, CLONE_URL=clone_url, MISMATCH=mismatch, GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(["bash", "-c", harness + setup], cwd=repo, env=env, text=True, capture_output=True, timeout=15)
    (scratch,) = tmp_path.glob("auto-coder-cloud.*")
    trace = (tmp_path / "trace").read_text().splitlines()
    commands = ["init", "remote", "remote"]
    if not outcome.endswith("_fetch"):
        commands.append("remote")
    if outcome in {"exact", "changed", "denied"}:
        commands.append("fetch")
    if outcome in {"exact", "changed"}:
        commands.append("rev-parse")
    if outcome == "exact":
        commands.extend(["switch", "rev-parse"])
    assert trace == [f"{scratch} {command}" for command in commands]
    assert (repo / ".git/config").read_bytes() == original
    assert _git(repo, "rev-parse", "HEAD").strip() == base
    assert _git(scratch, "remote", "get-url", "origin").strip() == clone_url
    assert _git(scratch, "remote", "get-url", "--push", "origin").strip() == clone_url
    if outcome == "exact":
        assert result.returncode == 0, result.stderr
        assert result.stdout.splitlines()[-1] == str(scratch)
        assert (scratch / ".git/HEAD").read_text().strip() == tip != base
        assert (scratch / "tracked").read_text() == "before\n"
    else:
        assert result.returncode != 0
        assert not (scratch / "tracked").exists()


@pytest.mark.parametrize("case", ["success", "disconnect", "malformed", "stale_receipt", "late_owner", "missing", "wrong_ref", "wrong_sha", "wrong_parent", "advanced", "occupied", "permission", "legacy", "wrong_repo", "wrong_push", "stale_owner", "collision", "noedit"])
def test_managed_delivery(client, repo, tmp_path, monkeypatch, case):  # noqa: F811
    store, job, remote = _bound_job(repo, tmp_path, monkeypatch)
    base = job.source_commit
    blob = _git(remote, "rev-parse", "HEAD:other").strip()
    _git(remote, "read-tree", base)
    _git(remote, "update-index", "--add", "--cacheinfo", f"100644,{blob},tracked")
    tree = _git(remote, "write-tree").strip()
    parents = [] if case == "wrong_parent" else ["-p", base]
    sha = _git(remote, "-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", tree, *parents, "-m", "change").strip()
    if case in {"late_owner", "stale_receipt"}:
        from auto_coder.codex_exec_cloud_push import CloudDelivery

        fetch = CloudDelivery.fetch

        def change_after_verification(delivery, message):
            result = fetch(delivery, message)
            with store._connect() as db:
                if case == "late_owner":
                    db.execute("UPDATE local_jobs SET runner_owner='replacement' WHERE job_id=?", (job.job_id,))
                else:
                    db.execute("UPDATE codex_cloud_starts SET status='invalid', thread_id=NULL WHERE job_id=?", (job.job_id,))
            return result

        monkeypatch.setattr(CloudDelivery, "fetch", change_after_verification)
    if case == "wrong_repo":
        _git(repo, "remote", "set-url", "origin", "https://github.com/other/repo")
    if case == "wrong_push":
        _git(repo, "remote", "set-url", "--push", "origin", "https://github.com/other/repo")
    if case == "collision":
        from auto_coder import codex_exec_cloud_push

        git = codex_exec_cloud_push._git

        def occupied(root, *args):
            if args[:2] == ("ls-remote", "--refs"):
                _git(remote, "update-ref", args[4], base)
            return git(root, *args)

        monkeypatch.setattr(codex_exec_cloud_push, "_git", occupied)
    if case == "occupied":
        _git(remote, "update-ref", "refs/heads/issue-3215", base)
    answer = f"PUSHED_COMMIT: {base if case == 'wrong_sha' else sha}\n{SUMMARY}"
    calls = []

    def run(*args, **kwargs):
        prompt = kwargs["stdin_text"]
        calls.append(prompt)
        assert "<<<PATCH>>>" not in prompt
        if case == "noedit":
            assert "git push" not in prompt
            return _stream_results(_result(THREAD, _message("answer"), DONE))(*args, **kwargs)
        ref = re.search(r"Reserved new ref: (refs/heads/auto-coder/staging/[a-f0-9]{64})\n", prompt)[1]
        assert f"Exact source commit: {base}" in prompt
        _initial_checkout_preflight(prompt)
        if case not in {"missing", "permission"}:
            _git(remote, "update-ref", ref + ("-other" if case == "wrong_ref" else ""), sha, "0" * 40)
        if case == "advanced":
            _git(remote, "update-ref", "refs/heads/main", sha, base)
        message = {"permission": "CANNOT_FIX", "malformed": answer + "\nPUSHED_COMMIT: " + sha, "legacy": f"BASE_COMMIT: {base}\n{SUMMARY}\n<<<PATCH>>>\n<<<END_PATCH>>>"}.get(case, answer)
        result = _stream_results(_result(THREAD, _message(message), DONE))(*args, **kwargs)
        if case == "disconnect":
            return replace(result, success=False, returncode=1)
        if case == "stale_owner":
            with store._connect() as db:
                db.execute("UPDATE local_jobs SET runner_owner='another' WHERE job_id=?", (job.job_id,))
        return result

    with isolated_local_llm_worktree(repo, is_noedit=False) as directory, bind_muse_job_observation(store, job, job.runner_owner), patch.object(CommandExecutor, "run_command", run):
        if case == "disconnect":
            with pytest.raises(RuntimeError, match="codex exec --cloud failed"):
                client._run_llm_cli("implement")
            assert client.get_last_session_id() is None
        elif case in {"late_owner", "stale_receipt"}:
            with pytest.raises(RuntimeError, match="running job owner" if case == "late_owner" else "lost its start receipt"):
                client._run_llm_cli("implement")
            assert client.get_last_session_id() is None
        elif case in {"success", "permission", "noedit"}:
            assert client._run_llm_cli("implement", is_noedit=case == "noedit") == {"permission": "CANNOT_FIX", "noedit": "answer"}.get(case, SUMMARY)
        else:
            with pytest.raises(WorkspaceHandoffError, match="Cloud delivery"):
                client._run_llm_cli("implement")
            assert client.get_last_session_id() is None
        assert len(calls) == (0 if case in {"wrong_repo", "wrong_push", "collision", "occupied"} else 1)
        assert (Path(directory) / "tracked").read_text() == ("unrelated\n" if case == "success" else "before\n")
        assert _git(Path(directory), "rev-parse", "HEAD").strip() == base
        if case == "success":
            with patch.object(CommandExecutor, "run_command", side_effect=_stream_results(_result(THREAD, _message("read"), DONE))) as resume:
                assert client.continue_session(THREAD_ID, "inspect", is_noedit=True) == "read"
                assert "git push" not in resume.call_args.kwargs["stdin_text"]
                with pytest.raises(LocalContinuationError, match="Editable Cloud push resumes are unsupported"):
                    client.continue_session(THREAD_ID, "edit again")
                resume.assert_called_once()
                assert (Path(directory) / "tracked").read_text() == "unrelated\n"


@pytest.mark.pr_repair_contract
@pytest.mark.parametrize("case", ["success", "permission", "advanced", "source", "remote"])
def test_ci_bound_head_and_refusal(client, tmp_path, monkeypatch, case):  # noqa: F811
    from auto_coder import pr_processor
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.backend_manager import BackendManager
    from auto_coder.local_ci_repair_execution import CICorrectionRefused
    from auto_coder.local_execution_boundary import get_current_local_execution_boundary
    from auto_coder.pr_processing_evidence import EditingInvocationEvidence, begin_invocation_observation, observed_invocations
    from auto_coder.pr_repair_workspace import PRRepairSource, PRRepairWorkspaceProducer
    from tests.test_z_local_ci_repair_job import Harness

    harness = Harness.create(tmp_path)
    job_id = harness.offer_from_pr_handler("hosted")
    claim = harness.store.claim(job_id, "controller")
    prepared = PRRepairWorkspaceProducer(harness.store, tmp_path / "workspaces").prepare(claim, PRRepairSource(harness.controller))
    assert harness.store.mark_provider_entered(claim)
    job = harness.store.get(job_id)
    assert (job.source_ref, job.publication_remote, job.cloud_edit_transport) == (f"feature@{harness.head};main@{harness.base}", str(harness.remote), "push")
    if case in {"source", "remote"}:
        with harness.store._connect() as db:
            if case == "source":
                db.execute("UPDATE local_jobs SET source_ref='feature' WHERE job_id=?", (job_id,))
            else:
                db.execute("UPDATE local_jobs SET publication_remote='origin' WHERE job_id=?", (job_id,))
        job = harness.store.get(job_id)
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(harness.remote))
    monkeypatch.setattr(pr_processor, "get_commit_log", lambda **_: "")
    monkeypatch.setattr(pr_processor, "get_linked_issues_context", lambda *_: "")
    monkeypatch.setattr(pr_processor, "_is_automatic_test_fix_enabled", lambda *_: True)
    (harness.controller / "feature.txt").write_text("repaired\n")
    _git(harness.controller, "add", "feature.txt")
    tree = _git(harness.controller, "write-tree").strip()
    sha = _git(harness.controller, "commit-tree", tree, "-p", harness.head, "-m", "repair").strip()
    _git(harness.remote, "fetch", str(harness.controller), sha)

    def run(*args, **kwargs):
        prompt = kwargs["stdin_text"]
        _assert_bootstrap(prompt, "refs/heads/feature", harness.head)
        assert "CI diagnostics" in prompt
        ref = prompt.split("Reserved new ref: ")[1].splitlines()[0]
        assert ref.startswith("refs/heads/auto-coder/staging/")
        answer = "CANNOT_FIX"
        if case != "permission":
            _git(harness.remote, "update-ref", ref, sha, "0" * 40)
            answer = f"PUSHED_COMMIT: {sha}\n{SUMMARY}"
        if case == "advanced":
            newer = _git(harness.controller, "commit-tree", tree, "-p", harness.head, "-m", "independent advance").strip()
            _git(harness.remote, "fetch", str(harness.controller), newer)
            _git(harness.remote, "update-ref", "refs/heads/feature", newer, harness.head)
        result = _stream_results(_result(THREAD, _message(answer), DONE))(*args, **kwargs)
        boundary = get_current_local_execution_boundary()
        assert boundary is not None
        if result.direct_process_complete:
            boundary.record_direct_process_completion(boundary.binding.invocation_id)
        boundary.record_violation_observation(boundary.binding.invocation_id)
        return result

    manager = BackendManager(
        default_backend="hosted",
        default_client=client,
        factories={"hosted": lambda: client},
        automatic_session_resume=False,
        factory_types={"hosted": "codex-exec-cloud"},
    )
    with closing(manager), bind_muse_job_observation(harness.store, job, job.runner_owner), patch.object(CommandExecutor, "run_command", side_effect=run) as cli:
        invocation_context = copy_context()
        invocation_context.run(bind_command_execution_cwd, str(prepared.workspace))
        invocation_context.run(begin_invocation_observation)

        def invoke():
            return invocation_context.run(pr_processor._apply_github_actions_fix, job.repository, {"number": 17}, AutomationConfig(), "CI diagnostics", backend_manager=manager)

        if case in {"source", "remote"}:
            with pytest.raises(WorkspaceHandoffError, match="CI source mismatch" if case == "source" else "lost job or workspace authority"):
                invoke()
            cli.assert_not_called()
            assert invocation_context.run(observed_invocations) == ()
            return
        if case == "success":
            assert invoke() == [f"Applied GitHub Actions fix: {SUMMARY}..."]
        elif case == "permission":
            with pytest.raises(CICorrectionRefused):
                invoke()
            assert not _git(harness.remote, "for-each-ref", "refs/heads/auto-coder/staging/").strip()
            assert _git(harness.remote, "rev-parse", "refs/heads/feature").strip() == harness.head
        else:
            with pytest.raises(RuntimeError, match="remote refs changed"):
                invoke()
        expected_evidence = (EditingInvocationEvidence("hosted", "codex-exec-cloud", "example", "local-ci-repair"),) if case in {"success", "permission"} else ()
        assert invocation_context.run(observed_invocations) == expected_evidence
        assert (prepared.workspace / "feature.txt").read_text() == ("repaired\n" if case == "success" else "broken\n")
        cli.assert_called_once()


@pytest.mark.parametrize("advanced", [False, True, "patch"])
def test_ordinary_review_binds_cloud_job_without_recovery(client, repo, tmp_path, monkeypatch, advanced):  # noqa: F811
    from auto_coder.durable_repair_allowance import RepairAllowanceLedger
    from auto_coder.local_review_repair import LocalReviewRepairStore, admit_local_repair_allowance
    from auto_coder.muse_background_observation import current_muse_job_observation
    from auto_coder.pr_correction_job import PRCorrectionJobAdapter, offer_pr_correction_job
    from tests.test_pr_correction_job import _request

    monkeypatch.chdir(repo)
    request = replace(_request(), head_sha=_git(repo, "rev-parse", "HEAD").strip())
    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    repairs = LocalReviewRepairStore(tmp_path / "reviews.sqlite3")
    ledger = RepairAllowanceLedger(tmp_path / "allowance.sqlite3")
    assert admit_local_repair_allowance(request, ledger)[0] is not None
    job = offer_pr_correction_job(request, "hosted", store=jobs, repair_store=repairs, allowance_ledger=ledger)
    if advanced == "patch":
        with jobs._connect() as db:
            db.execute("UPDATE local_jobs SET cloud_edit_transport='patch' WHERE job_id=?", (job.job_id,))
    claim = jobs.claim(job.job_id, "controller")
    observed = []
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(remote))
    _git(remote, "update-ref", "refs/heads/repair", request.head_sha)
    _git(repo, "remote", "add", "origin", str(remote))
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
    refused = []

    def dispatch(*args, **kwargs):
        answer = "CANNOT_FIX"
        if advanced == "patch":
            answer = f"BASE_COMMIT: {request.head_sha}\n{SUMMARY}\n<<<PATCH>>>\n<<<END_PATCH>>>"
        elif advanced:
            ref = kwargs["stdin_text"].split("Reserved new ref: ")[1].splitlines()[0]
            commit = ["-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", "HEAD^{tree}", "-p", request.head_sha]
            staged = _git(remote, *commit, "-m", "review").strip()
            tip = _git(remote, *commit, "-m", "independent advance").strip()
            _git(remote, "update-ref", ref, staged, "0" * 40)
            _git(remote, "update-ref", "refs/heads/repair", tip, request.head_sha)
            answer = f"PUSHED_COMMIT: {staged}\n{SUMMARY}"
        return _stream_results(_result(THREAD, _message(answer), DONE))(*args, **kwargs)

    cli = Mock(side_effect=dispatch)

    def executor(current, worktree):
        observed.append((current_muse_job_observation(), worktree))
        with isolated_local_llm_worktree(worktree), patch.object(CommandExecutor, "run_command", cli):
            try:
                return client._run_llm_cli(current.prompt)
            except WorkspaceHandoffError as exc:
                refused.append(str(exc))
                raise

    adapter = PRCorrectionJobAdapter(Mock(), lambda *_: executor, jobs)
    with (
        patch.object(adapter, "_authority_is_current", return_value=True),
        patch("auto_coder.pr_correction_job.LocalReviewRepairStore", return_value=repairs),
        patch("auto_coder.pr_correction_job.RepairAllowanceLedger", return_value=ledger),
    ):
        assert adapter.authorize_provider_entry(claim.record)
        result = adapter.invoke(claim.record)
    assert refused == (["Cloud delivery remote refs changed or unavailable"] if advanced is True else [])
    ((context, path),) = observed
    assert context.job == jobs.get(job.job_id)
    assert (context.job.workspace_path, context.job.source_commit, context.job.source_ref, context.executor_token) == (path, request.head_sha, request.head_ref, "controller")
    assert (context.job.publication_remote, context.job.cloud_edit_transport) == ("origin", "patch" if advanced == "patch" else "push")
    cli.assert_called_once()
    if advanced == "patch":
        artifact = json.loads(result.output)
        assert artifact["phase"] == "completed_no_change" and artifact["terminal_response"] == SUMMARY
        assert _git(remote, "rev-parse", "refs/heads/repair").strip() == request.head_sha
    else:
        _assert_bootstrap(cli.call_args.kwargs["stdin_text"], "refs/heads/repair", request.head_sha, review=True)


@pytest.mark.parametrize("legacy_admission", [True, False])
def test_patch_session_stays_cumulative_under_managed_context(client, repo, tmp_path, monkeypatch, cumulative_responses, legacy_admission):  # noqa: F811
    from contextlib import nullcontext

    client.environment_id = None
    store, job, _ = _bound_job(repo, tmp_path, monkeypatch)
    if legacy_admission:
        # Reopen an actual running job in the pre-cutover SQLite schema.
        with store._connect() as db:
            db.execute("ALTER TABLE local_jobs DROP COLUMN cloud_edit_transport")
        store = LocalJobStore(store.path)
        job = store.get(job.job_id)
        assert job.cloud_edit_transport == "patch"
    else:
        assert job.cloud_edit_transport == "push"
    first, second = cumulative_responses
    replies = _stream_results(*(_result(THREAD, _message(text), DONE) for text in (first, "read", second, second)))
    with isolated_local_llm_worktree(repo) as directory, patch.object(CommandExecutor, "run_command", side_effect=replies) as cli:
        with bind_muse_job_observation(store, job, job.runner_owner) if legacy_admission else nullcontext():
            assert client._run_llm_cli("first") == SUMMARY
        assert (Path(directory) / "tracked").read_text() == "first\n"
        with bind_muse_job_observation(store, job, job.runner_owner):
            assert client.continue_session(THREAD_ID, "inspect", is_noedit=True) == "read"
            assert client.continue_session(THREAD_ID, "extend") == SUMMARY
            assert client.continue_session(THREAD_ID, "unchanged") == SUMMARY
        assert (Path(directory) / "new file").read_bytes() == b"\x00second\xff"
        assert (Path(directory) / "second file").read_text() == "second turn addition\n"
        assert cli.call_count == 4
        assert all("--env" not in call.args[0] for call in cli.call_args_list)
        prompts = [call.kwargs["stdin_text"] for call in cli.call_args_list]
        assert ["<<<PATCH>>>" in prompt for prompt in prompts] == [True, False, True, True]
        assert all("Reserved new ref:" not in prompt for prompt in prompts)
        assert all("complete cumulative Git" in prompt for prompt in prompts[2:])


@pytest.mark.parametrize("drift", ["none", "source", "remote"])
def test_issue_producer_supplies_exact_source_to_saved_environment(client, repo, tmp_path, monkeypatch, drift):  # noqa: F811
    from auto_coder.issue_dispatch import CandidateHandoff, IssueAttemptIdentity, IssueDispatchGuard
    from auto_coder.issue_job_workspace import IssueJobCannotFix, IssueJobSource, IssueJobWorkspaceProducer
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobOffer

    jobs = LocalJobStore(tmp_path / "jobs.sqlite3")
    branch = "development/owner's-build"
    guard = IssueDispatchGuard(tmp_path / "dispatch.sqlite3")
    identity = IssueAttemptIdentity("owner", "repo", 42, "attempt")
    assert guard.reserve(identity, CandidateHandoff("hosted", "codex-exec-cloud")).admitted
    offer = LocalJobOffer(LocalJobKind.ISSUE_IMPLEMENTATION, "owner/repo", 42, "attempt", "hosted", "implement", implementation_target_branch=branch)
    assert jobs.offer_issue(offer, identity, guard)
    admitted = jobs.claim(offer.job_id, "controller")
    assert admitted.acquired
    base = _git(repo, "rev-parse", "HEAD").strip()
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(remote))
    _git(remote, "update-ref", "refs/heads/" + branch, base)
    _git(repo, "remote", "add", "origin", str(remote))
    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", lambda *_: str(remote))
    cli = Mock(side_effect=_stream_results(_result(THREAD, _message("CANNOT_FIX"), DONE)))

    def invoke(workspace, prompt):
        assert jobs.mark_provider_entered(admitted)
        job = jobs.get(admitted.record.job_id)
        assert (job.source_ref, job.source_commit, job.publication_remote) == ("refs/remotes/origin/" + branch, base, str(remote))
        if drift != "none":
            with jobs._connect() as db:
                if drift == "source":
                    db.execute("UPDATE local_jobs SET source_ref='refs/remotes/origin/main' WHERE job_id=?", (job.job_id,))
                else:
                    db.execute("UPDATE local_jobs SET publication_remote='origin' WHERE job_id=?", (job.job_id,))
            job = jobs.get(job.job_id)
        with isolated_local_llm_worktree(workspace), bind_muse_job_observation(jobs, job, job.runner_owner), patch.object(CommandExecutor, "run_command", cli):
            return client._run_llm_cli(prompt)

    producer = IssueJobWorkspaceProducer(jobs, tmp_path / "jobs")
    source = IssueJobSource("owner/repo", repo, branch, "issue-42")
    if drift != "none":
        with pytest.raises(WorkspaceHandoffError, match="Issue source mismatch" if drift == "source" else "lost job or workspace authority"):
            producer.execute(admitted, source, invoke)
        cli.assert_not_called()
        return
    with pytest.raises(IssueJobCannotFix):
        producer.execute(admitted, source, invoke)
    cli.assert_called_once()
    command = cli.call_args.args[0]
    assert command[command.index("--env") + 1] == "asenvcfg_example"
    setup = _initial_checkout_preflight(cli.call_args.kwargs["stdin_text"])
    checkout = tmp_path / "provided"
    _git(tmp_path, "clone", "--branch", branch, str(remote), str(checkout))
    _git(checkout, "remote", "set-url", "origin", "https://github.com/owner/repo.git")
    result = subprocess.run(["bash", "-c", setup], cwd=checkout, check=True, capture_output=True, text=True, timeout=15)
    assert result.stdout.splitlines() == [str(checkout.resolve())]


def _admit_followup(client, store, slots, repo, tmp_path, history, competing_pending=False, *, include_ui=True):
    from auto_coder.automation_config import AutomationConfig
    from auto_coder.cloud_issue_followup import CloudFollowup, check_history
    from auto_coder.implementation_slots import ImplementationOwner
    from auto_coder.issue_dispatch import DispatchOutcome
    from auto_coder.issue_job_workspace import IssueJobCannotFix, IssueJobSource, IssueJobWorkspaceProducer
    from auto_coder.issue_processor import _dispatch_issue_candidates
    from auto_coder.issue_retry_admission import IssueRetryAdmissionService, IssueRetryDisposition, IssueRetryOrigin
    from auto_coder.issue_stage_routing import IssueStageRoutingStore
    from auto_coder.local_job_handoff import InvocationOutcome
    from auto_coder.specification_repository import SpecificationPairStore
    from tests.test_issue_job_finalizer import _finalizer, admitted_job

    issue = admitted_job("owner/repo", 42)
    issue.github.get_repository = lambda name: {"id": 1 if name == "owner/repo" else 2, "full_name": name}
    issue.github.get_repository_branch = lambda *_: {}
    issue.github.get_issue_comments_strict = lambda *_: []
    owner = ImplementationOwner("issue", 42)
    config = AutomationConfig()
    config.SPECIFICATION_REPOSITORY = "owner/spec"
    config.SPECIFICATION_TARGET_BRANCH = "planning"
    routing = IssueStageRoutingStore(tmp_path / ".auto-coder/issue-stage-routing.sqlite3")

    def dispatch(execution, retry=None):
        SpecificationPairStore().bind(42, retry.attempt_id if retry else "0", issue.pair)
        result = _dispatch_issue_candidates("owner/repo", {"number": 42}, config, issue.github, ["hosted", "codex"], local_job_store=store, implementation_execution_id=execution, retry_authority=retry)
        assert result.result.outcome == DispatchOutcome.LOCAL_ACCEPTED, result.actions
        accepted = store.claim(result.result.provider_reference, runner_owner="fixture-runner")
        assert accepted.acquired
        return accepted

    from tests.test_implementation_slots import AuthoritativeHierarchy

    hierarchy = AuthoritativeHierarchy()
    assert slots.reserve_new(ImplementationOwner("issue", 43))
    first = dispatch(slots.start_execution(owner, generation="generation", github_client=hierarchy))
    producer = IssueJobWorkspaceProducer(store, tmp_path / "jobs", slots)

    def refuse(workspace, prompt):
        assert store.mark_provider_entered(first)
        job = store.get(first.record.job_id)
        with isolated_local_llm_worktree(workspace), bind_muse_job_observation(store, job, job.runner_owner), patch.object(CommandExecutor, "run_command", side_effect=_stream_results(_result(THREAD, _message("CANNOT_FIX"), DONE))) as cli:
            answer = client._run_llm_cli(prompt)
            assert "resume" not in cli.call_args.args[0]
            history("original", cli.call_args.kwargs["stdin_text"], answer)
            return answer

    with pytest.raises(IssueJobCannotFix):
        producer.execute(first, IssueJobSource("owner/repo", repo, "main", "issue-42-attempt-0"), refuse)
    artifact = store.persist_result_artifact(first, InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
    assert store.record_result(first, artifact.outcome, artifact.artifact_id)
    assert _finalizer(store, slots, None, None).finalize(first.record.job_id).disposition == "cannot_fix"
    old = store.get(first.record.job_id)
    if include_ui:
        history("ui", "Explain the previous result", "Local runner unavailable")
    assert check_history(store.path, "owner/repo", 42, old.job_id) == (THREAD_ID, ("ui", "original") if include_ui else ("original",))
    request = CloudFollowup(old.job_id, "Deliver the candidate with local checks.", ".github/workflows/product.yml::Hosted platform tests")
    retained = slots.snapshot()
    (row,) = (item for item in retained.owners if item.owner == owner)
    assert (row.admission_pending, row.admission_established, row.executions, row.implementation_prs, row.provider_sessions) == (True, True, (), (), ())
    assert (retained.normal_usage, retained.normal_available, row.incarnation) == (2, 0, old.owner_incarnation)
    if competing_pending:
        slots.release(owner)
        active = slots.start_execution(owner, generation="generation", github_client=hierarchy)
        assert active
        (pending,) = (entry for entry in slots.snapshot().owners if entry.owner == owner)
        assert pending.admission_pending is True and pending.admission_established is None
        assert pending.incarnation != old.owner_incarnation
        with pytest.raises(ValueError, match="competing lifetime reservation"):
            request.preflight(store, slots, issue.github, "owner/repo", 42)
        service = IssueRetryAdmissionService(routing, slots, store)
        assert service.admit("owner/repo", 42, "generation", request.request_id, IssueRetryOrigin.MANUAL, github_client=hierarchy).disposition == IssueRetryDisposition.DEFERRED
        assert slots.active_execution_ids(owner) == (active,)
        assert routing.retry_request(request.request_id) is None
        assert store.get(old.job_id) == old
        return
    request.preflight(store, slots, issue.github, "owner/repo", 42)
    config.cloud_followup = request
    service = IssueRetryAdmissionService(routing, slots, store)
    args = ("owner/repo", 42, "generation", request.request_id, IssueRetryOrigin.MANUAL)
    admission = service.admit(*args, github_client=hierarchy)
    assert admission.disposition == IssueRetryDisposition.OWNED, admission
    assert service.admit(*args, github_client=hierarchy).disposition == IssueRetryDisposition.DEFERRED
    from auto_coder.execution_trace import get_trace_collector

    collector = get_trace_collector()
    with collector.start_execution("owner/repo", "issue", 42, "explicit-single-target"):
        claim = dispatch(admission.authority.ownership_reference, admission.authority)
    events = collector.get_snapshot(repository="owner/repo", item_type="issue", item_number=42).events
    event = next(event for event in events if event.stage_id == "issue.dispatch.local-job" and event.facts.get("job_id") == claim.record.job_id)
    assert event.facts["cloud_predecessor"] == old.job_id
    assert event.facts["hosted_check_pending"] is True
    assert request.instruction not in repr(event.facts)
    assert slots.snapshot().normal_usage == retained.normal_usage
    assert slots.owner_incarnation(owner) == old.owner_incarnation
    assert slots.active_execution_ids(owner) == (claim.record.implementation_execution_id,)
    assert claim.record.cloud_predecessor == old.job_id
    assert claim.record.job_id != old.job_id
    from auto_coder.issue_local_job import IssueJobAuthorizationPorts, IssueLocalJobAdapter

    ports = IssueJobAuthorizationPorts(issue.github, "main", lambda _: True, lambda repo, number, snapshot: snapshot, lambda *_: "generation")
    adapter = IssueLocalJobAdapter(ports, "owner/repo", store, slots, repo)
    assert adapter.authorize_provider_entry(claim.record)
    return claim, old, adapter


@pytest.mark.parametrize(
    "race,followup",
    [
        (None, False),
        ("parent", False),
        ("same_target", False),
        (None, True),
        ("stage_advanced", False),
        *[(case, True) for case in ("stage_advanced", "stage_missing", "stage_diverged", "stage_readback", "stage_finalizer", "stage_branch", "stage_pr")],
        *[(case, True) for case in ("fetch_advanced", "pending_intake", "lost_reply", "lost_ui", "uncertain", "ui", "foreign", "stale_attempt", "stale_source", "stale_contract", "occupied", "competing", "missing_checks", "failed", "declined", "empty_check", "absent")],
    ],
)
def test_issue_test_only_push_reaches_controller_publication(client, repo, tmp_path, monkeypatch, race, followup):  # noqa: F811
    """Exercise the rendered commands against a file-only remote, including the final work branch."""
    import hashlib

    from auto_coder.codex_exec_cloud_client import logger
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.issue_job_workspace import IssueJobCannotFix, IssueJobSource, IssueJobWorkspaceProducer
    from tests.test_issue_job_finalizer import _finalizer, _pr_snapshot, admitted_job
    from tests.test_issue_job_workspace import claim

    drift = race if race and race.startswith("stage_") else None
    if drift:
        race = None
    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    admitted = None if followup else claim(store, 42, specification_repository="owner/spec", specification_branch="planning", admitted_issue=admitted_job("owner/repo", 42), backend_name="hosted")
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json", tmp_path / "retired.json")
    assert followup or slots.reserve_new(ImplementationOwner("issue", 42))
    base = _git(repo, "rev-parse", "HEAD").strip()
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(remote))
    url = "https://github.com/owner/repo.git"
    _git(repo, "remote", "add", "origin", url)

    hook = remote / "hooks/post-receive"
    hook.write_text('#!/bin/sh\ncat >> "$GIT_DIR/writes"\n')
    hook.chmod(0o755)

    _route_fixture_git_transfers(monkeypatch, tmp_path, remote, url)
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Fixture")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "fixture@example.org")
    sentinel = "synthetic-auth-value-which-must-stay-local"
    monkeypatch.setenv("GH_TOKEN", sentinel)
    path = "tests/test_example.py"
    contents = "def test_example():\n    assert 1 + 1 == 2\n"

    if followup:
        import sqlite3

        from tests.test_cloud_issue_followup import NativeHistory

        history = NativeHistory(monkeypatch)
        monkeypatch.setattr("auto_coder.issue_processor.get_current_attempt", lambda *_: 0)
        monkeypatch.chdir(repo)
        if race == "pending_intake":
            assert _admit_followup(client, store, slots, repo, tmp_path, history, True) is None
            assert not (tmp_path / "pushes").exists()
            return
        admitted, old, adapter = _admit_followup(client, store, slots, repo, tmp_path, history)
        if race == "stale_attempt":
            adapter._ports.github.get_issue_comments_strict = lambda *_: [{"body": "Auto-Coder Attempt: 2"}]
        if race == "stale_source":
            _git(repo, "commit", "--allow-empty", "-m", "advanced base")
            _git(remote, "fetch", str(repo), "HEAD:refs/heads/main")
        if race == "stale_contract":
            with sqlite3.connect(store.path) as db:
                db.execute("UPDATE local_jobs SET adopted_specification_id='obsolete' WHERE job_id=?", (admitted.record.job_id,))
        if race == "occupied":
            from auto_coder.codex_exec_cloud_push import staging_ref

            monkeypatch.setattr("auto_coder.codex_exec_cloud_client.uuid4", lambda: Mock(hex="fixture"))
            _git(remote, "update-ref", staging_ref(admitted.record, "fixture"), base)
        if race == "competing":
            from tests.test_implementation_slots import AuthoritativeHierarchy

            assert slots.start_execution(ImplementationOwner("issue", 42), bypass_active_execution=True, github_client=AuthoritativeHierarchy())

    def move_target():
        if drift == "stage_missing":
            _git(remote, "update-ref", "-d", "refs/heads/main", base)
            return
        parents = [] if drift == "stage_diverged" else ["-p", base]
        tree = _git(remote, "rev-parse", "main^{tree}").strip()
        tip = _git(remote, "commit-tree", tree, *parents, "-m", "unrelated change").strip()
        _git(remote, "update-ref", "refs/heads/main", tip, base)

    def dispatch(*args, **kwargs):
        prompt = kwargs["stdin_text"]
        if followup:
            assert args[0][1:] == ["exec", "--cloud", "--json", "resume", THREAD_ID, "-"]
            assert "Required hosted check still pending: .github/workflows/product.yml::Hosted platform tests" in prompt
            assert "Deliver the candidate with local checks." in prompt
            assert "Controller follow-up execution:" in prompt
            if race in ("lost_reply", "lost_ui"):
                from dataclasses import replace

                reply = "PUSHED_COMMIT: " + base + "\n" + SUMMARY + " [local checks passed | hosted pending: .github/workflows/product.yml::Hosted platform tests]"
                history("late", prompt if race == "lost_reply" else "explain", reply, "completed" if race == "lost_reply" else None)
                return _stream_results(replace(_result(THREAD), success=False, returncode=1, stderr="Cloud stream ended. Reopen the conversation to reconnect."))(*args, **kwargs)
            if race == "uncertain":
                raise TimeoutError("dispatch uncertain")
            if race == "foreign":
                from tests.test_codex_exec_cloud_client import SECOND_THREAD_ID

                return _stream_results(_result(dict(THREAD, thread_id=SECOND_THREAD_ID), _message("CANNOT_FIX"), DONE))(*args, **kwargs)
            if race in ("ui", "missing_checks", "failed", "declined", "empty_check", "absent"):
                reply = "PUSHED_COMMIT: " + base + "\n" + SUMMARY
                if race != "missing_checks":
                    reply += " [local checks passed | hosted pending: .github/workflows/product.yml::Hosted platform tests]"
                history("ui2", "Explain again" if race == "ui" else prompt, reply, None if race in ("absent", "ui") else race if race in ("failed", "declined", "empty_check") else "completed")
                return _stream_results(_result(THREAD, _message(reply), DONE))(*args, **kwargs)
        assert sentinel not in prompt
        assert sentinel not in repr(args)
        assert sentinel not in repr(kwargs["env_overrides"])
        setup = _assert_bootstrap(prompt, "refs/heads/main", base) if followup else _initial_checkout_preflight(prompt)
        ref = prompt.split("Reserved new ref: ")[1].splitlines()[0]
        push = [line for line in prompt.splitlines() if line.startswith("git push ")]
        assert re.fullmatch(r"refs/heads/auto-coder/staging/[0-9a-f]{64}", ref)
        harness = 'mktemp() { command mktemp -d "$FIXTURE/cloud.XXXXXXXX"; }\n'
        if race == "fetch_advanced":
            # Dispatch occurs after the controller verified the original tip.
            tree = _git(remote, "rev-parse", "main^{tree}").strip()
            tip = _git(remote, "commit-tree", tree, "-p", base, "-m", "advance").strip()
            _git(remote, "update-ref", "refs/heads/main", tip, base)
            result = subprocess.run(["bash", "-c", harness + setup + '\ntouch "$FIXTURE/implemented"'], cwd=repo, timeout=15)
            (scratch,) = tmp_path.glob("cloud.*")
            assert _git(scratch, "rev-parse", "FETCH_HEAD").strip() == tip
            assert result.returncode == 1
            assert not (tmp_path / "implemented").exists()
            assert not _git(remote, "for-each-ref", ref)
            history("followup", prompt, "CANNOT_FIX")
            return _stream_results(_result(THREAD, _message("CANNOT_FIX"), DONE))(*args, **kwargs)
        if followup:
            subprocess.run(["bash", "-c", harness + setup], cwd=repo, check=True, timeout=15)
            (scratch,) = tmp_path.glob("cloud.*")
            assert (scratch / ".git/HEAD").read_text().strip() == base
        else:
            scratch = tmp_path / "provided"
            _git(tmp_path, "clone", "--branch", "main", str(remote), str(scratch))
            _git(scratch, "remote", "set-url", "origin", url)
            subprocess.run(["bash", "-c", setup], cwd=scratch, check=True, timeout=15)
            assert _git(scratch, "symbolic-ref", "HEAD").strip() == "refs/heads/main"
            assert not list(tmp_path.glob("cloud.*"))
        assert _git(scratch, "rev-parse", "HEAD").strip() == base
        assert _git(scratch, "status", "--porcelain") == ""
        (scratch / "tests").mkdir()
        (scratch / path).write_text(contents)
        _git(scratch, "add", path)
        _git(scratch, "commit", "-m", "test only")
        assert not _git(scratch, "ls-remote", "--refs", "origin", ref)
        if race == "same_target":
            _git(remote, "fetch", "--no-tags", str(scratch), f"HEAD:{ref}")
        elif race == "parent":
            _git(remote, "update-ref", ref, base, "0" * 40)
        result = subprocess.run(shlex.split(push[0]), cwd=scratch, capture_output=True, text=True, timeout=15)
        if race:
            same = race == "same_target"
            assert _git(remote, "rev-parse", ref).strip() == (_git(scratch, "rev-parse", "HEAD").strip() if same else base)
            assert (result.returncode == 0) == same
            assert [line.split("\t")[:2] for line in result.stdout.splitlines() if "\t" in line] == [["=" if same else "!", f"HEAD:{ref}"]]
            assert not (remote / "writes").exists()
            return _stream_results(_result(THREAD, _message("CANNOT_FIX"), DONE))(*args, **kwargs)
        assert result.returncode == 0, result.stderr
        assert [line.split("\t")[:2] for line in result.stdout.splitlines() if "\t" in line] == [["*", f"HEAD:{ref}"]]
        staged = _git(remote, "rev-parse", ref).strip()
        assert (remote / "writes").read_text().splitlines() == [f"{'0' * 40} {staged} {ref}"]
        assert _git(remote, "rev-list", "-1", "--parents", staged).strip() == f"{staged} {base}"
        if drift in {"stage_advanced", "stage_missing", "stage_diverged"}:
            move_target()
        if drift == "stage_readback":
            from auto_coder import codex_exec_cloud_push as delivery

            read = delivery._git

            def fetch_then_move(root, *arguments):
                value = read(root, *arguments)
                if arguments[0] == "fetch":
                    move_target()
                return value

            monkeypatch.setattr(delivery, "_git", fetch_then_move)
        answer = f"PUSHED_COMMIT: {staged}\n{SUMMARY}"
        if followup:
            answer += " [local checks passed | hosted pending: .github/workflows/product.yml::Hosted platform tests]"
            history("followup", prompt, answer, "completed")
            history("ui3", "Explain progress", "Unrelated message")
        return _stream_results(_result(THREAD, _message(answer), DONE))(*args, **kwargs)

    cli = Mock(side_effect=dispatch)

    def invoke(workspace, prompt):
        assert store.mark_provider_entered(admitted)
        job = store.get(admitted.record.job_id)
        with isolated_local_llm_worktree(workspace) as directory, bind_muse_job_observation(store, job, job.runner_owner, authorize_entry=adapter.authorize_provider_entry if followup else None), patch.object(CommandExecutor, "run_command", cli):
            answer = client._run_llm_cli(prompt)
            execution = client.get_cloud_start_receipt().identity.execution_id
            digest = hashlib.sha256(f"{job.job_id}:{job.execution_incarnation}:{execution}".encode()).hexdigest()
            ref = "refs/heads/auto-coder/staging/" + digest
            if followup:
                with sqlite3.connect(store.path) as db:
                    assert db.execute("SELECT job_id,execution_id,thread_id,native_turn,staging_ref FROM cloud_issue_sends").fetchall() == [(job.job_id, execution, THREAD_ID, "followup", ref)]
                assert store.get(old.job_id) == old
                with pytest.raises(RuntimeError, match="already resumed"):
                    client._run_llm_cli(prompt)
            if race == "fetch_advanced":
                assert answer == "CANNOT_FIX"
                assert not (tmp_path / "pushes").exists()
                return answer
            assert (tmp_path / "pushes").read_text().splitlines() == [f"push --porcelain --no-follow-tags --force-with-lease={ref}: origin HEAD:{ref}"]
            if race:
                assert answer == "CANNOT_FIX"
                assert not _git(Path(directory), "for-each-ref", "refs/auto-coder/")
                assert not (Path(directory) / path).exists()
            else:
                assert _git(Path(directory), "rev-parse", "refs/auto-coder/" + digest) == _git(remote, "rev-parse", ref)
            assert _git(Path(directory), "rev-parse", "HEAD").strip() == base
            assert not _git(Path(directory), "diff", "--cached")
            assert not _git(remote, "for-each-ref", "refs/heads/issue-42")
            return answer

    logs = []
    sink = logger.add(logs.append, level="DEBUG")
    try:
        producer = IssueJobWorkspaceProducer(store, tmp_path / "jobs", slots)
        source = IssueJobSource("owner/repo", repo, "main", "issue-42")
        if followup and drift in {"stage_advanced", "stage_missing", "stage_diverged", "stage_readback"}:
            with patch("auto_coder.codex_exec_cloud_client.apply_cloud_edit", side_effect=AssertionError("stale stage reached materialization")) as materialize:
                with pytest.raises(WorkspaceHandoffError, match="source changed|failed Git fetch|remote refs changed"):
                    producer.execute(admitted, source, invoke)
                materialize.assert_not_called()
            cli.assert_called_once()
            assert store.get(old.job_id) == old
            assert not store.get(admitted.record.job_id).result_reference
            assert not LocalJobStore(store.path).claim(admitted.record.job_id).acquired
            assert not _git(remote, "for-each-ref", "refs/heads/issue-42")
            assert len((remote / "writes").read_text().splitlines()) == 1
            return
        if followup and race and race != "fetch_advanced":
            error, pattern = {
                "lost_reply": (RuntimeError, "Readback only"),
                "lost_ui": (RuntimeError, "matching native turn"),
                "uncertain": (TimeoutError, "dispatch uncertain"),
                "foreign": (LocalContinuationError, "different thread"),
                "ui": (RuntimeError, "matching native turn"),
                **{case: (RuntimeError, "successful native local check") for case in ("failed", "declined", "empty_check", "absent")},
                "missing_checks": (RuntimeError, "local check confirmation"),
                "stale_contract": (ValueError, "source, contract or execution"),
                "stale_attempt": (ValueError, "attempt is stale"),
                "stale_source": (ValueError, "source, contract or execution"),
                "occupied": (WorkspaceHandoffError, "remote refs changed"),
                "competing": (LocalContinuationError, "lost Issue authority"),
            }[race]
            with pytest.raises(error, match=pattern):
                producer.execute(admitted, source, invoke)
            if race in {"lost_reply", "lost_ui", "uncertain", "foreign", "ui", "missing_checks", "failed", "declined", "empty_check", "absent"}:
                cli.assert_called_once()
                reopened = LocalJobStore(store.path)
                assert not reopened.claim(admitted.record.job_id).acquired
                with sqlite3.connect(store.path) as db:
                    assert db.execute("SELECT readback_commit FROM cloud_issue_sends").fetchall() == [(base if race == "lost_reply" else None,)]
                    assert db.execute("SELECT thread_id,native_turn FROM cloud_issue_sends").fetchall() == [(THREAD_ID, "late" if race == "lost_reply" else "ui2" if race in ("missing_checks", "failed", "declined", "empty_check", "absent") else None)]
            else:
                cli.assert_not_called()
            assert store.get(old.job_id) == old
            assert not store.get(admitted.record.job_id).result_reference
            assert not (tmp_path / "pushes").exists()
            return
        if race:
            with pytest.raises(IssueJobCannotFix):
                producer.execute(admitted, source, invoke)
            cli.assert_called_once()
            assert _git(remote, "rev-parse", "main^" if race == "fetch_advanced" else "main").strip() == base
            assert not _git(remote, "for-each-ref", "refs/heads/issue-42")
            return
        checkpoint = producer.execute(admitted, source, invoke)
    finally:
        logger.remove(sink)
    cli.assert_called_once()
    assert logs and sentinel not in "".join(logs)
    assert (checkpoint.workspace / path).read_text() == contents
    assert not _git(checkpoint.workspace, "for-each-ref", "refs/auto-coder/")
    created = []

    def create(record, summary):
        assert (record.source_commit, record.work_branch, record.implementation_target_branch) == (base, "issue-42", "main")
        created.append(_pr_snapshot(93, record.work_branch, 42))

    def lookup(*_):
        if drift == "stage_pr":
            move_target()
        return created[0] if created else None

    if drift == "stage_finalizer":
        move_target()
    if drift == "stage_branch":
        from auto_coder import issue_job_finalizer

        commit = issue_job_finalizer.git_commit_with_retry

        def commit_then_move(*args, **kwargs):
            result = commit(*args, **kwargs)
            move_target()
            return result

        monkeypatch.setattr(issue_job_finalizer, "git_commit_with_retry", commit_then_move)
    result = _finalizer(store, slots, lookup, create).finalize(checkpoint.job_id)
    if drift in {"stage_finalizer", "stage_branch", "stage_pr"}:
        assert result.disposition == "pending" and "source changed" in result.diagnostic
        assert not created
        assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "pr_dispatch") is None
        assert len((tmp_path / "pushes").read_text().splitlines()) == (2 if drift == "stage_pr" else 1)
        return
    assert result.disposition == "published", result.diagnostic
    assert len(created) == 1
    if followup:
        assert store.get(old.job_id) == old
        assert store.get_effect(checkpoint.job_id, checkpoint.execution_incarnation, "product_verification") is None
    assert _git(remote, "rev-parse", "main^" if drift else "main").strip() == base
    assert _git(remote, "rev-parse", "issue-42^").strip() == base
    assert _git(remote, "diff", "--name-only", base, "issue-42").splitlines() == [path]
    assert _git(remote, "show", "issue-42:" + path) == contents
    assert len((tmp_path / "pushes").read_text().splitlines()) == 2


@pytest.mark.parametrize("case", ["missing", "global_only", "blank", "wrong_repo", "wrong_backend", "removed", "valid"])
def test_managed_push_requires_explicit_repository_environment(repo, tmp_path, monkeypatch, case):  # noqa: F811
    from auto_coder.codex_exec_cloud_client import CodexExecCloudClient
    from auto_coder.llm_backend_config import active_repo_context

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AUTOCODER_CODEX_CLI", "fixture-codex")
    root = tmp_path / ".auto-coder"
    override = root / "owner/repo/llm_config.toml"
    override.parent.mkdir(parents=True, exist_ok=True)
    base = root / "llm_config.toml"
    monkeypatch.setenv("AUTO_CODER_LLM_CONFIG_PATH", str(base))
    monkeypatch.delenv("AUTO_CODER_CONFIG_PATH", raising=False)
    inherited = 'environment_id = "global"\n' if case == "global_only" else ""
    base.write_text('[backends.hosted]\nbackend_type = "codex-exec-cloud"\n' + inherited + '[backends.other]\nbackend_type = "codex-exec-cloud"\n')
    if case != "missing":
        env = 'environment_id = "   "' if case == "blank" else 'environment_id = "explicit"'
        if case == "global_only":
            env = 'model = "inherited"'
        override.write_text(f"[backends.hosted]\n{env}\n[backends.other]\n{env}\n")
    if case == "wrong_repo":
        other = root / "owner/other/llm_config.toml"
        other.parent.mkdir()
        other.write_text(override.read_text())
    with active_repo_context("owner/other" if case == "wrong_repo" else "owner/repo"):
        configured = CodexExecCloudClient("other" if case == "wrong_backend" else "hosted")
    if case == "removed":
        override.write_text("[backends.hosted]\n")
    store, job, _ = _bound_job(repo, tmp_path, monkeypatch)
    with isolated_local_llm_worktree(repo), bind_muse_job_observation(store, job, job.runner_owner), patch.object(CommandExecutor, "run_command", side_effect=_stream_results(_result(THREAD, _message("CANNOT_FIX"), DONE))) as cli:
        if case == "valid":
            assert configured._run_llm_cli("implement") == "CANNOT_FIX"
            cli.assert_called_once()
            assert cli.call_args.args[0] == ["fixture-codex", "exec", "--cloud", "--json", "--env", "explicit", "-"]
            assert cli.call_args.kwargs["env_overrides"] == {}
            _initial_checkout_preflight(cli.call_args.kwargs["stdin_text"])
        else:
            with patch("auto_coder.codex_exec_cloud_client.CloudDelivery.prepare") as prepare, patch("auto_coder.codex_exec_cloud_client._project_environment") as infer:
                with pytest.raises(ValueError, match="repository-specific environment_id"):
                    configured._run_llm_cli("implement")
                infer.assert_not_called()
                prepare.assert_not_called()
                cli.assert_not_called()
                assert configured.get_cloud_start_receipt() is None


@pytest.mark.parametrize(
    "entry,case",
    [
        *[("checkout", case) for case in ("unchanged", "nested", "nested_dirty", "fast_forward", "wrong_sha", "wrong_repo", "wrong_push", "detached", "dirty", "untracked", "staged", "wrong_root", "unavailable", "permission")],
        *[("parent", case) for case in ("unchanged", "missing_child", "symlink_child", "not_git_child", "wrong_start", "wrong_repo", "wrong_push", "wrong_sha", "dirty", "permission")],
        ("workspace_checkout", "unchanged"),
        ("workspace_checkout", "wrong_repo"),
    ],
)
def test_issue_checkout_after_dispatch(client, repo, tmp_path, monkeypatch, entry, case):  # noqa: F811
    from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
    from auto_coder.issue_job_workspace import IssueJobCannotFix, IssueJobSource, IssueJobWorkspaceProducer
    from tests.test_issue_job_finalizer import _finalizer, _pr_snapshot, admitted_job
    from tests.test_issue_job_workspace import claim

    store = LocalJobStore(tmp_path / "jobs.sqlite3")
    admitted = claim(store, 42, specification_repository="owner/spec", specification_branch="planning", admitted_issue=admitted_job("owner/repo", 42), backend_name="hosted")
    slots = ImplementationSlotRepository("owner/repo", 2, tmp_path / "slots.json", tmp_path / "retired.json")
    assert slots.reserve_new(ImplementationOwner("issue", 42))
    base = _git(repo, "rev-parse", "HEAD").strip()
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")

    def local_origin(root, repository):
        assert repository == "owner/repo"
        assert _git(root, "remote", "get-url", "origin").strip() == str(remote)
        return str(remote)

    monkeypatch.setattr("auto_coder.codex_exec_cloud_push._origin", local_origin)
    source = "refs/heads/main"
    url = "https://github.com/owner/repo.git"
    identity = ["-c", "user.name=Fixture", "-c", "user.email=test@example.org"]
    tree = subprocess.check_output(["git", "mktree"], cwd=remote, input=b"").decode().strip()
    marker = tmp_path / "implemented"
    matches = case in {"unchanged", "nested", "fast_forward", "detached"}

    def dispatch(*args, **kwargs):
        prompt = kwargs["stdin_text"]
        assert args[0][args[0].index("--env") + 1] == "asenvcfg_example"
        assert f"Authoritative source ref (shell quoted): {source}" in prompt
        setup = _initial_checkout_preflight(prompt)
        ref = re.search(r"Reserved new ref: (refs/heads/auto-coder/staging/[a-f0-9]{64})\n", prompt)[1]
        push = [line for line in prompt.splitlines() if line.startswith("git push ")]
        assert push == [f"git push --porcelain --no-follow-tags --force-with-lease={ref}: origin HEAD:{ref}"]
        assert _git(remote, "rev-parse", source).strip() == base
        workspace = tmp_path / "workspace"
        target = workspace / "owner/repo"
        checkout = tmp_path / "provided"
        if entry == "workspace_checkout":
            checkout = workspace
        elif entry == "parent":
            checkout = target.with_name("peer") if case in {"missing_child", "symlink_child", "not_git_child"} else target
        checkout.parent.mkdir(parents=True, exist_ok=True)
        _git(tmp_path, "clone", "--branch", "main", str(remote), str(checkout))
        _git(checkout, "remote", "set-url", "origin", url)
        _git(checkout, "branch", "-m", "work")
        _git(checkout, "update-ref", "-d", "refs/remotes/origin/main")
        assert _git(checkout, "symbolic-ref", "HEAD").strip() == "refs/heads/work"
        assert not _git(checkout, "for-each-ref", source, "refs/remotes/origin/main")
        feed = workspace if entry == "parent" else checkout
        if case == "symlink_child":
            target.symlink_to(checkout, target_is_directory=True)
        elif case == "not_git_child":
            target.mkdir()
        elif case == "wrong_start":
            feed = target.parent
        expected_failure = {
            "missing_child": "platform checkout unavailable",
            "symlink_child": "platform checkout path is a symlink",
            "not_git_child": "Git checkout unavailable",
            "wrong_start": "Git checkout unavailable",
            "wrong_sha": "source commit mismatch",
            "wrong_repo": "origin mismatch",
            "wrong_push": "origin mismatch",
            "wrong_root": "initial directory is outside the checkout",
            "unavailable": "Git checkout unavailable",
            "permission": "worktree status unavailable",
        }.get(case, "worktree is dirty or status reported a warning")
        if case == "fast_forward":
            tip = _git(remote, *identity, "commit-tree", tree, "-p", base, "-m", "new source").strip()
            _git(remote, "update-ref", source, tip, base)
        elif case == "wrong_sha":
            _git(checkout, *identity, "commit", "--allow-empty", "-m", "different Cloud HEAD")
        elif case == "wrong_repo":
            _git(checkout, "remote", "set-url", "origin", "https://secret@example.org/another/repo.git")
        elif case == "wrong_push":
            _git(checkout, "remote", "set-url", "--push", "origin", "https://github.com/another/repo.git")
        elif case == "detached":
            _git(checkout, "switch", "--detach", base)
        elif case in {"dirty", "staged"}:
            (checkout / "tracked").write_text("preexisting work\n")
            if case == "staged":
                _git(checkout, "add", "tracked")
        elif case == "untracked":
            (checkout / "preexisting").write_text("preexisting work\n")
        elif case in {"nested", "nested_dirty"}:
            feed = checkout / "nested"
            feed.mkdir()
            if case == "nested_dirty":
                (checkout / "tracked").write_text("preexisting work\n")
        elif case == "wrong_root":
            feed = tmp_path / "provided-lookalike"
            feed.mkdir()
        elif case == "unavailable":
            feed = tmp_path / "no-checkout"
            feed.mkdir()

        # Map the platform path to a fixture without rewriting the rendered
        # block. All Git checks operate on actual Git fixture repositories.
        harness = """
        cloud_path() {
            case "$1" in
                "$WORKSPACE"|"$WORKSPACE"/*) printf '/workspace%s\n' "${1#"$WORKSPACE"}" ;;
                *) printf '%s\n' "$1" ;;
            esac
        }
        pwd() { cloud_path "$(builtin pwd "$@")"; }
        cd() {
            if [ "$1" = -- ] && [[ "$2" == /workspace || "$2" == /workspace/* ]]; then
                builtin cd -- "$WORKSPACE${2#/workspace}"
            else
                builtin cd "$@"
            fi
        }
        git() {
            if [ "$CASE" = wrong_root ] && [ "$1" = rev-parse ] && [ "$2" = --show-toplevel ]; then
                printf '%s\n' "$CHECKOUT"
                return
            fi
            if [ "$CASE" = permission ] && [ "$1" = --no-optional-locks ]; then
                printf 'Permission denied: private fixture detail\n' >&2
                return 126
            fi
            if [ "$1" = rev-parse ] && [ "$2" = --show-toplevel ]; then
                local root
                root=$(command git "$@") || return
                cloud_path "$root"
            else
                command git "$@"
            fi
        }
        """
        env = dict(os.environ, LC_ALL="C", CASE=case, CHECKOUT=str(checkout), WORKSPACE=str(workspace.resolve()), GIT_ALLOW_PROTOCOL="file")
        original = {str(path.relative_to(checkout)): path.read_bytes() for path in checkout.rglob("*") if path.is_file()}
        result = subprocess.run(["bash", "-c", harness + setup], cwd=feed, env=env, capture_output=True, text=True, timeout=15)
        assert {str(path.relative_to(checkout)): path.read_bytes() for path in checkout.rglob("*") if path.is_file()} == original
        assert not list(tmp_path.glob("cloud.*"))
        message = "CANNOT_FIX"
        if matches:
            verified_root = str(checkout.resolve()) if entry == "checkout" else "/workspace" + str(checkout).removeprefix(str(workspace))
            assert result.returncode == 0 and result.stdout.splitlines() == [verified_root], result.stderr
            assert not result.stderr
            marker.touch()
            assert not _git(remote, "for-each-ref", ref)
            (checkout / "tracked").write_text("implemented\n")
            _git(checkout, *identity, "commit", "-am", "implement")
            assert not _git(checkout, "for-each-ref", source, "refs/remotes/origin/main")
            sent = subprocess.run(["git", "-c", f"url.{remote}.insteadOf={url}", *shlex.split(push[0])[1:]], cwd=checkout, env=env, check=True, capture_output=True, text=True, timeout=15)
            assert [line.split("\t")[:2] for line in sent.stdout.splitlines() if "\t" in line] == [["*", f"HEAD:{ref}"]]
            sha = _git(remote, "rev-parse", ref).strip()
            assert _git(remote, "rev-list", "--parents", "-1", ref).strip() == f"{sha} {base}"
            message = f"PUSHED_COMMIT: {sha}\n{SUMMARY}"
        else:
            assert result.returncode == 1 and not marker.exists()
            assert not result.stdout
            assert result.stderr == f"Cloud checkout preflight failed: {expected_failure}\n"
            assert not _git(remote, "for-each-ref", ref)
        return _stream_results(_result(THREAD, _message(message), DONE))(*args, **kwargs)

    cli = Mock(side_effect=dispatch)

    def invoke(workspace, prompt):
        assert store.mark_provider_entered(admitted)
        job = store.get(admitted.record.job_id)
        assert (job.source_commit, job.source_ref) == (base, "refs/remotes/origin/main")
        _git(workspace, "config", "user.name", "Fixture")
        _git(workspace, "config", "user.email", "test@example.org")
        with isolated_local_llm_worktree(workspace), bind_muse_job_observation(store, job, job.runner_owner), patch.object(CommandExecutor, "run_command", cli):
            return client._run_llm_cli(prompt)

    producer = IssueJobWorkspaceProducer(store, tmp_path / "jobs", slots)
    origin = IssueJobSource("owner/repo", repo, "main", "issue-42")
    if not matches:
        with pytest.raises(IssueJobCannotFix):
            producer.execute(admitted, origin, invoke)
        cli.assert_called_once()
        assert not _git(remote, "for-each-ref", "refs/heads/issue-42")
        return

    checkpoint = producer.execute(admitted, origin, invoke)
    cli.assert_called_once()
    assert _git(checkpoint.workspace, "rev-parse", "HEAD").strip() == base
    assert (checkpoint.workspace / "tracked").read_text() == "implemented\n"
    current = _git(remote, "rev-parse", source).strip()
    assert (current != base) == (case == "fast_forward")
    created = []

    def create(record, summary):
        assert (record.source_commit, record.work_branch, record.implementation_target_branch) == (base, "issue-42", "main")
        created.append(_pr_snapshot(93, record.work_branch, 42))

    result = _finalizer(store, slots, lambda *_: created[0] if created else None, create).finalize(checkpoint.job_id)
    assert result.disposition == "published", result.diagnostic
    assert len(created) == 1
    assert _git(remote, "rev-parse", source).strip() == current
    assert _git(remote, "rev-parse", "issue-42^").strip() == base
    assert _git(remote, "show", "issue-42:tracked") == "implemented\n"


@pytest.mark.parametrize(
    "case,error",
    [
        ("before_dispatch", "remote refs changed"),
        ("rewrite", "failed Git merge-base"),
        ("missing_source", "failed Git fetch"),
        ("ancestry_error", "failed Git merge-base"),
        ("source_race", "remote refs changed"),
        ("staging_race", "remote refs changed"),
        ("work_branch", "remote refs changed"),
        ("already_merged", "source already contains"),
    ],
)
def test_issue_delivery_rejects_conflicting_evidence(client, repo, tmp_path, monkeypatch, case, error):  # noqa: F811
    from auto_coder import codex_exec_cloud_push

    store, job, remote = _bound_job(repo, tmp_path, monkeypatch)
    base = job.source_commit
    source = "refs/heads/main"
    identity = ["-c", "user.name=Fixture", "-c", "user.email=test@example.org", "commit-tree", "HEAD^{tree}"]
    staged = _git(remote, *identity, "-p", base, "-m", "staged").strip()
    parents = [] if case == "rewrite" else ["-p", staged if case == "already_merged" else base]
    tip = _git(remote, *identity, *parents, "-m", "source").strip()
    if case == "before_dispatch":
        _git(remote, "update-ref", source, tip, base)

    def dispatch(*args, **kwargs):
        ref = kwargs["stdin_text"].split("Reserved new ref: ")[1].splitlines()[0]
        _git(remote, "update-ref", ref, staged, "0" * 40)
        if case == "missing_source":
            _git(remote, "update-ref", "-d", source, base)
        else:
            _git(remote, "update-ref", source, tip, base)
        if case == "work_branch":
            _git(remote, "update-ref", "refs/heads/" + job.work_branch, base)
        return _stream_results(_result(THREAD, _message(f"PUSHED_COMMIT: {staged}\n{SUMMARY}"), DONE))(*args, **kwargs)

    git = codex_exec_cloud_push._git
    fetches = []

    def observe(root, *args):
        if args[0] != "fetch":
            return git(root, *args)
        fetches.append(args)
        assert args[-1].startswith(source + ":refs/auto-coder/")
        result = git(root, *args)
        if case == "source_race":
            newer = _git(remote, *identity, "-p", tip, "-m", "later").strip()
            _git(remote, "update-ref", source, newer, tip)
        if case == "staging_race":
            _git(remote, "update-ref", args[-2].split(":")[0], base, staged)
        if case == "ancestry_error":
            # Make the fetched commit unreadable to the real ancestry command.
            _git(root, "update-ref", args[-1].split(":")[1], _git(root, "rev-parse", "HEAD:tracked").strip())
        return result

    monkeypatch.setattr(codex_exec_cloud_push, "_git", observe)
    with isolated_local_llm_worktree(repo), bind_muse_job_observation(store, job, job.runner_owner), patch.object(CommandExecutor, "run_command", side_effect=dispatch) as cli:
        with pytest.raises(WorkspaceHandoffError, match=error):
            client._run_llm_cli("implement")
    assert cli.call_count == len(fetches) == (0 if case == "before_dispatch" else 1)
    assert (repo / "tracked").read_text() == "before\n"
    assert client.get_last_session_id() is None
