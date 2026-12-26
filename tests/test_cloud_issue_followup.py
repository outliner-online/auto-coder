"""Operator entry and authenticated readback refusals without provider tasks."""

from contextlib import nullcontext

import grpc
import pytest
from click.testing import CliRunner

from auto_coder import codex_exec_cloud_history as history
from auto_coder.cli import main
from auto_coder.cloud_followup_history import CommandEntry, read_history
from auto_coder.cloud_issue_followup import CloudFollowup, _marked_check
from auto_coder.lock_manager import LockManager
from tests.test_codex_exec_cloud_client import THREAD_ID

ARGS = ["--force", "process-issues", "--repo", "owner/repo", "--only", "https://github.com/owner/repo/issues/42", "--retry", "--cloud-followup", "a" * 64, "-"]
PR_ARGS = ARGS[:5] + ["https://github.com/owner/repo/pull/6282"] + ARGS[6:]


def test_followup_keeps_live_checkout_lock(tmp_path, monkeypatch):
    path = tmp_path / "controller.lock"
    monkeypatch.setattr(LockManager, "_get_lock_file_path", lambda _: path)
    lock = LockManager()
    assert lock.acquire_lock()
    try:
        before = path.read_bytes()
        with monkeypatch.context() as isolated:
            isolated.setattr("auto_coder.auth_utils.verify_github_access", lambda: pytest.fail("live lock must stop before authentication"))
            result = CliRunner().invoke(main, ARGS, input="follow up")
        assert result.exit_code == 1, result.output
        assert path.read_bytes() == before
    finally:
        lock.release_lock()


@pytest.mark.parametrize(
    "args,instruction,diagnostic",
    [
        (ARGS, " \n", "nonempty follow-up"),
        (PR_ARGS, "go", "PR CI follow-up requires --no-auto-merge"),
        (PR_ARGS + ["--no-auto-merge", "--hosted-check", ".github/workflows/test.yml::Test"], "go", "cannot request a hosted check"),
        (PR_ARGS + ["--no-auto-merge", "--no-skip-main-update"], "go", "cannot request a hosted check, base update"),
        (ARGS + ["--only", "https://github.com/owner/repo/issues/42"], "go", "one matching canonical Issue URL"),
        (ARGS + ["--hosted-check", " "], "go", "Name one hosted check"),
        (ARGS + ["--hosted-check", "unqualified name"], "go", "Name one hosted check"),
        (ARGS[:5] + ["https://github.com/other/repo/issues/42"] + ARGS[6:], "go", "one matching canonical Issue URL"),
    ],
)
def test_followup_rejects_incomplete_selector_before_dispatch(monkeypatch, tmp_path, args, instruction, diagnostic):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("auto_coder.auth_utils.verify_github_access", lambda: True)
    monkeypatch.setattr("auto_coder.cli.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.cli.record_startup_options", lambda *_: None)
    monkeypatch.setattr(LockManager, "_get_lock_file_path", lambda _: tmp_path / "lock")
    result = CliRunner().invoke(main, args, input=instruction)
    assert result.exit_code == 2, result.output
    assert diagnostic in result.output


class NativeHistory:
    def __init__(self, monkeypatch, thread_id=THREAD_ID):
        self.thread_id = thread_id
        self.rows = {}
        self.split = False
        self.status = 1
        self.calls = []
        monkeypatch.setattr(history, "_metadata", lambda: ())
        monkeypatch.setattr(grpc, "secure_channel", lambda *args, **kwargs: nullcontext(self))

    def unary_unary(self, path):
        def rpc(body, metadata, timeout):
            assert metadata == () and timeout == 5
            cursor = ""
            service = "/oaiproto.codex_app_server_backend.ThreadService/"
            if path == service + "ListTurns":
                request = history.TurnsRequest.deserialize(body)
                assert (request.limit, request.order) == (4, 2)
                rows = [history.Turn.serialize(history.Turn(id=k, status=self.status)) for k in reversed(self.rows)]
                self.calls.append("list")
            else:
                assert path == service + "ListItems"
                request = history.ItemsRequest.deserialize(body)
                assert (request.limit, request.order) == (50, 1)
                rows = self.rows[request.turn_id]
                if self.split:
                    if request.cursor == "next":
                        rows = rows[1:]
                    else:
                        rows = rows[:1]
                        cursor = "next"
                self.calls.append(request.turn_id)
            assert request.thread_id == self.thread_id
            return history.Page.serialize(history.Page(data={"values": rows}, next_cursor=cursor))

        return rpc

    def __call__(self, key, request, answer, check=None):
        def entry(item):
            return history.Entry.serialize(history.Entry(turn_id=key, item=item))

        rows = [entry({"user": {"id": "user", "content": {"values": [{"text": {"text": request}}]}}})]
        if check:
            empty = check == "empty_check"
            if empty:
                check = "completed"
            execution = request.split("Controller follow-up execution: ")[1].splitlines()[0]
            command = {"id": "cmd", "command": f"AUTO_CODER_LOCAL_CHECK={execution} bash scripts/test.sh tests/test_example.py", "status": {"completed": 2, "failed": 3, "declined": 4}[check], "exit_code": 0 if check == "completed" else 1}
            if empty:
                command["command"] = f"AUTO_CODER_LOCAL_CHECK={execution} # no check ran"
            rows.append(history.Entry.serialize(history.Entry(turn_id=key)) + CommandEntry.serialize(CommandEntry(item={"command": command})))
        rows.append(entry({"agent": {"id": "agent", "text": answer, "phase": {"final": 1}}}))
        self.rows[key] = rows


@pytest.mark.parametrize("fault", ["active", "foreign", "duplicate", "auth", "truncated", "changed"])
def test_followup_requires_authoritative_native_read(monkeypatch, fault):
    native = NativeHistory(monkeypatch)
    native("old", "original", "CANNOT_FIX")
    native("ui", "explain", "reply")
    before, key, turn = read_history(THREAD_ID)
    assert (before, key, turn.answer) == (("ui", "old"), "old", "CANNOT_FIX")
    assert native.calls == ["list", "old", "list"]
    native("new", "exact", "response")
    if fault == "active":
        native.status = 2
    elif fault == "foreign":
        native.rows["new"] = native.rows["old"]
    elif fault == "duplicate":
        native("second", "exact", "response")
    elif fault == "truncated":
        native.rows["new"].pop()
    elif fault == "changed":
        del native.rows["ui"]
    else:

        def refuse():
            raise ValueError("private failure")

        monkeypatch.setattr(history, "_metadata", refuse)
    with pytest.raises(RuntimeError, match="Do not resend") as exc:
        read_history(THREAD_ID, before=before, expected="exact")
    assert "private failure" not in str(exc.value)


def test_followup_selector_is_one_use_per_job():
    first = CloudFollowup("a" * 64, "first")
    assert first.request_id == CloudFollowup("a" * 64, "different").request_id
    assert first.request_id != CloudFollowup("b" * 64, "first").request_id


def test_native_paged_request_and_final(monkeypatch):
    native = NativeHistory(monkeypatch)
    native.split = True
    native("old", "original", "CANNOT_FIX")
    assert read_history(THREAD_ID)[2].answer == "CANNOT_FIX"
    assert native.calls == ["list", "old", "old", "list"]


def test_marked_local_check():
    check = "AUTO_CODER_LOCAL_CHECK=new bash scripts/test.sh tests/test_example.py"
    assert _marked_check(f"/bin/bash -lc '{check}'", "new")
    assert _marked_check("AUTO_CODER_LOCAL_CHECK=new CI=1 python -m unittest", "new")
    for command in ["echo " + check, check + " || true", check + "; exit 0", check.replace("new", "old")]:
        assert not _marked_check(command, "new")


@pytest.mark.parametrize("suffix", ["# no command", "VAR=value", "VAR=value # comment", "> /dev/null", "/usr/bin/true", "/bin/echo ok", "''", "bash -c true"])
def test_empty_local_check_is_not_evidence(suffix):
    assert not _marked_check(f"AUTO_CODER_LOCAL_CHECK=new {suffix}", "new")


def test_development_followup_cli_reaches_single_issue(monkeypatch, tmp_path):
    import json
    from unittest.mock import MagicMock, Mock

    from auto_coder import cli_commands_main as commands
    from auto_coder.backend_manager import LLMBackendManager
    from auto_coder.llm_backend_config import active_repo_context

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(LockManager, "_get_lock_file_path", lambda _: tmp_path / "lock")
    auth = Mock(return_value=True)
    monkeypatch.setattr("auto_coder.auth_utils.verify_github_access", auth)
    monkeypatch.setattr("auto_coder.cli.check_for_updates_and_restart", lambda: None)
    monkeypatch.setattr("auto_coder.cli.record_startup_options", lambda *_: None)
    for name in ("setup_logger", "setup_progress_footer_logging", "start_health_monitoring", "check_backend_prerequisites", "create_controller_client", "build_backend_manager_from_config"):
        monkeypatch.setattr(commands, name, MagicMock())
    monkeypatch.setattr(commands, "is_cloud_mode_enabled", lambda **kw: True)
    monkeypatch.setattr(commands, "build_models_map", lambda: {})
    monkeypatch.setattr(LLMBackendManager, "get_llm_instance", Mock())
    monkeypatch.setattr(LLMBackendManager, "reset_noedit_singleton", Mock())
    config = MagicMock()
    config.get_ordinary_priority_groups.return_value = [["codex", "hosted"]]
    config.resolve_backend_type.return_value = "codex-exec-cloud"
    config.get_active_noedit_backends.return_value = []
    monkeypatch.setattr(commands, "get_llm_config", lambda **kw: config)
    stopped = Mock(return_value=Mock(backend_name="hosted"))
    monkeypatch.setattr(CloudFollowup, "stopped", stopped)
    engine = MagicMock()
    engine.return_value.process_single.return_value = {"target_type": "issue", "target_number": 42, "target_outcome": "success", "errors": []}
    monkeypatch.setattr(commands, "AutomationEngine", engine)
    receipt = tmp_path / "result.json"
    with active_repo_context("owner/repo"):
        result = CliRunner().invoke(main, ARGS + ["--hosted-check", ".github/workflows/product.yml::Hosted tests", "--no-auto-merge", "--disable-webhook", "--result-file", str(receipt)], input="implement", catch_exceptions=False)
    assert result.exit_code == 0, result.output
    auth.assert_called_once_with()
    stopped.assert_called_once()
    commands.check_backend_prerequisites.assert_called_once_with(["hosted"])
    engine.return_value.process_single.assert_called_once_with("owner/repo", "issue", 42, cloud_mode=True, explicit_only=True, force=True, retry=True)
    assert engine.call_args.kwargs["config"].cloud_followup == CloudFollowup("a" * 64, "implement", ".github/workflows/product.yml::Hosted tests")
    assert json.loads(receipt.read_text())["configured_primary_backend"] == "hosted"


def test_outliner_6195_rejects_main_after_6196(tmp_path, monkeypatch):
    """Frozen source observations only. Never contact the product repository."""
    from unittest.mock import Mock

    from auto_coder.cloud_issue_followup import OriginalThread
    from auto_coder.local_job_handoff import LocalJobKind, LocalJobRecord, LocalJobState

    remote = "https://github.com/outliner-online/outliner.git"
    job = LocalJobRecord(
        job_id="a" * 64,
        kind=LocalJobKind.ISSUE_IMPLEMENTATION,
        repository="outliner-online/outliner",
        target_number=6195,
        upstream_attempt="0",
        upstream_incarnation="original",
        backend_name="hosted",
        input_identity="fixture",
        invocation_input="fixture",
        state=LocalJobState.SETTLED,
        source_commit="98643cad0651266ea1a803b692ac4f6442e3f118",
        implementation_target_branch="main",
        publication_remote=remote,
        work_branch="issue-6195",
    )
    original = OriginalThread(THREAD_ID, job, "refs/heads/auto-coder/staging/fixture")
    monkeypatch.setattr("auto_coder.cloud_issue_followup._origin", lambda *_: remote)
    read = Mock(return_value="8fccd87a347d34b997348039d10aef869e6cf27e\trefs/heads/main")
    monkeypatch.setattr("auto_coder.cloud_issue_followup._git", read)
    with pytest.raises(ValueError, match="Cloud source moved"):
        original.check_source(tmp_path)
    read.assert_called_once_with(tmp_path, "ls-remote", "--refs", remote, "refs/heads/main", original.ref, "refs/heads/issue-6195")
