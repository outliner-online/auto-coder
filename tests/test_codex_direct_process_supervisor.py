"""Real non-root Codex-policy launcher regressions, without an LLM call."""

import os
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.auto_coder.invocation_process_supervisor as invocation_module
from src.auto_coder.invocation_process_supervisor import InvocationLaunch, InvocationOutcome, InvocationProcessSupervisor, PolicyInstallation, WriterState
from src.auto_coder.local_execution_boundary import EvidenceStatus, LocalExecutionBoundary
from tests.test_local_execution_boundary import _binding
from tests.test_repository_readiness import _repository


def launch(tmp_path: Path, code: str, **kwargs):
    binding = _binding(tmp_path)
    binding.workspace.mkdir(exist_ok=True, parents=True)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    boundary = LocalExecutionBoundary(binding, "codex", editable=False)
    request = InvocationLaunch(binding.invocation_id, "codex", "no-edit", binding.workspace, (runtime,), sys.executable, ("-c", code), cwd=binding.workspace, **kwargs)
    return request, boundary


def test_real_nonroot_noedit_preserves_files_and_reports_direct_only(tmp_path):
    sentinel = tmp_path / "protected"
    sentinel.write_text("original")
    code = f"import pathlib; p=pathlib.Path({str(sentinel)!r});\ntry: p.write_text('corrupt')\nexcept PermissionError: print('DENIED', flush=True)\n"
    request, boundary = launch(tmp_path, code)
    runner = InvocationProcessSupervisor()
    result = runner.run(request, boundary=boundary)
    assert result.outcome is InvocationOutcome.SUCCEEDED, result
    assert result.stdout.strip() == "DENIED"
    assert result.policy_violation
    assert "filesystem policy denied" in result.detail
    assert sentinel.read_text() == "original"
    assert result.writer_state is WriterState.DIRECT_PROCESS_STOPPED
    assert not result.writer_complete
    assert result.direct_process_complete
    assert "unproven" in result.detail
    evidence = boundary.evidence()
    assert evidence.writer_completion is EvidenceStatus.UNKNOWN
    assert evidence.direct_process_completion is EvidenceStatus.ESTABLISHED
    assert evidence.confined_result_authorized
    assert not runner.authorize_replacement(result, controller_decision=False)
    assert runner.authorize_replacement(result, controller_decision=True)
    assert runner.run(request, boundary=boundary).outcome is InvocationOutcome.PRESTART_UNAVAILABLE


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_cancel_reaps_direct_child_without_success(tmp_path, cancel):
    cancellation = threading.Event()
    request, boundary = launch(
        tmp_path,
        "import time; print('READY', flush=True); time.sleep(60)",
        timeout_seconds=20 if cancel else 0.1,
        cancellation=cancellation,
        stdout_observer=(lambda chunk: cancellation.set()) if cancel else None,
    )
    result = InvocationProcessSupervisor().run(request, boundary=boundary)
    assert result.outcome is (InvocationOutcome.CANCELLED if cancel else InvocationOutcome.TIMED_OUT)
    if cancel:
        assert result.stdout == "READY\n"
    assert result.returncode != 0
    assert result.writer_state is WriterState.DIRECT_PROCESS_STOPPED
    assert result.direct_process_complete
    assert not result.writer_complete
    assert boundary.evidence().writer_completion is EvidenceStatus.UNKNOWN
    assert not boundary.evidence().confined_result_authorized


@pytest.mark.parametrize("state", ["clean", "unstaged", "staged", "deleted"])
def test_supervised_codex_checks_exact_head_and_tracked_state(tmp_path, state, _use_real_commands):
    request, original = launch(tmp_path, "")
    repository = _repository(tmp_path / "fixture")
    git = ("/usr/bin/git", "--no-replace-objects")
    head = subprocess.check_output((*git, "rev-parse", "HEAD"), cwd=repository, text=True).strip()
    marker = repository / "marker.txt"
    if state == "deleted":
        marker.unlink()
    elif state != "clean":
        marker.write_text("changed\n")
        if state == "staged":
            subprocess.run((*git, "add", "--", marker.name), cwd=repository, check=True)
            assert subprocess.check_output((*git, "diff", "--"), cwd=repository) == b""
    boundary = LocalExecutionBoundary(replace(original.binding, workspace=repository), "codex", editable=True)
    code = """import subprocess, sys
git = ('/usr/bin/git', '--no-replace-objects')
assert subprocess.check_output((*git, 'rev-parse', 'HEAD'), text=True).strip() == sys.argv[1]
if subprocess.check_output((*git, 'diff', 'HEAD', '--')):
    sys.exit('tracked differences')
print('EXACT_HEAD_AND_TRACKED_CLEAN')
"""
    result = InvocationProcessSupervisor().run(
        replace(request, effective_mode="editable", result_root=repository, cwd=repository, arguments=("-I", "-B", "-c", code, head), timeout_seconds=20),
        boundary=boundary,
    )
    assert result.direct_process_complete, result
    assert not result.writer_complete
    assert boundary.evidence().writer_completion is EvidenceStatus.UNKNOWN
    assert result.stdout_complete and result.stderr_complete
    assert not result.policy_violation
    if state == "clean":
        assert (result.outcome, result.returncode, result.stdout, result.stderr) == (InvocationOutcome.SUCCEEDED, 0, "EXACT_HEAD_AND_TRACKED_CLEAN\n", "")
    else:
        assert (result.outcome, result.returncode, result.stdout, result.stderr) == (InvocationOutcome.FAILED, 1, "", "tracked differences\n")


@pytest.mark.parametrize(
    ("backend", "mode", "interval"),
    [("codex", "editable", 0.001), ("codex", "no-edit", 0.001), ("opencode", "no-edit", 0.001), ("codex-exec-cloud", "no-edit", 0.01)],
)
def test_monitored_direct_supervisor_sleeps_between_pumps(tmp_path, monkeypatch, backend, mode, interval):
    sleeps = []
    monkeypatch.setattr(invocation_module, "time", SimpleNamespace(monotonic=invocation_module.time.monotonic, sleep=sleeps.append))

    class Monitor:
        root_returncode = None

        def attach(self, process):
            self.process = process

        def pump(self):
            if sleeps:
                self.root_returncode = self.process.wait(timeout=5)
            return ()

    class Policy:
        def install(self, context):
            return PolicyInstallation(True, establishes_filesystem_enforcement=True, denial_monitor=Monitor())

    request, _ = launch(tmp_path, "print('completed')")
    result = InvocationProcessSupervisor().run(replace(request, backend_type=backend, effective_mode=mode), policies=(Policy(),))
    assert result.outcome is InvocationOutcome.SUCCEEDED
    assert result.stdout == "completed\n"
    assert sleeps == [interval]


def test_root_controller_rejected_before_start(tmp_path, monkeypatch):
    request, boundary = launch(tmp_path, "print(1)")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    result = InvocationProcessSupervisor().run(request, boundary=boundary)
    assert result.outcome is InvocationOutcome.PRESTART_UNAVAILABLE
    assert not result.direct_process_complete


def test_editable_opencode_still_requires_cgroup_owner(tmp_path):
    request, _ = launch(tmp_path, "print(1)")
    result = InvocationProcessSupervisor().run(replace(request, backend_type="opencode", effective_mode="editable"))
    assert result.outcome is InvocationOutcome.PRESTART_UNAVAILABLE
    assert not result.direct_process_complete


def test_direct_exit_cleans_known_child_without_claiming_descendant_proof(tmp_path):
    request, boundary = launch(tmp_path, "import os,time; pid=os.fork(); print('child', pid, flush=True) if pid else time.sleep(60)")
    result = InvocationProcessSupervisor().run(request, boundary=boundary)
    assert result.outcome is InvocationOutcome.SUCCEEDED
    assert result.direct_process_complete
    assert not result.writer_complete
    child_pid = int(result.stdout.strip().split()[-1])
    assert child_pid > 0
    assert not Path(f"/proc/{child_pid}").exists()
    assert boundary.evidence().writer_completion is EvidenceStatus.UNKNOWN


def test_nonroot_git_readiness_uses_current_identity(tmp_path):
    from src.auto_coder.repository_readiness import verify_worker_repository

    root = _repository(tmp_path / "repo")
    observed = verify_worker_repository(root, worker_uid=os.geteuid(), worker_gid=os.getegid(), environment=os.environ)
    assert observed.root == root.resolve()
    assert observed.worker_uid == os.geteuid()
    assert observed.readable_regular_files == 1


def test_concurrent_same_invocation_is_rejected_while_preparing(tmp_path):
    entered = threading.Event()
    release = threading.Event()

    class BlockingPolicy:
        def install(self, context):
            entered.set()
            assert release.wait(5)
            return PolicyInstallation(True, establishes_filesystem_enforcement=True)

        def close(self):
            pass

    request, _ = launch(tmp_path, "print('one-launch')")
    supervisor = InvocationProcessSupervisor(filesystem_policy_factory=BlockingPolicy)
    results = []
    thread = threading.Thread(target=lambda: results.append(supervisor.run(request)))
    thread.start()
    try:
        assert entered.wait(5)
        duplicate = supervisor.run(request)
        assert duplicate.outcome is InvocationOutcome.PRESTART_UNAVAILABLE
        assert "reserved" in duplicate.detail
    finally:
        release.set()
        thread.join(5)
    assert not thread.is_alive()
    assert len(results) == 1
    assert results[0].outcome is InvocationOutcome.SUCCEEDED
    assert results[0].stdout == "one-launch\n"


def test_cleanup_only_denial_is_retained_in_boundary_and_diagnostics(tmp_path):
    class CleanupMonitor:
        def attach(self, process):
            self.process = process

        @property
        def root_returncode(self):
            return self.process.poll()

        def pump(self):
            return ()

        def terminate_remaining(self):
            return ("cleanup-only write denial",)

    class Policy:
        def install(self, context):
            return PolicyInstallation(True, establishes_filesystem_enforcement=True, denial_monitor=CleanupMonitor())

        def close(self):
            pass

    request, boundary = launch(tmp_path, "print('ok')")
    result = InvocationProcessSupervisor(filesystem_policy_factory=Policy).run(request, boundary=boundary)
    assert result.outcome is InvocationOutcome.SUCCEEDED
    assert "cleanup-only write denial" in result.detail
    assert boundary.evidence().policy_violation
    assert boundary.evidence().writer_completion is EvidenceStatus.UNKNOWN


def test_nonroot_opencode_review_uses_direct_completion(tmp_path):
    sentinel = tmp_path / "protected"
    sentinel.write_text("original")
    code = f"import pathlib; p=pathlib.Path({str(sentinel)!r});\ntry: p.write_text('corrupt')\nexcept PermissionError: print('DENIED', flush=True)\n"
    request, original = launch(tmp_path, code)
    binding = original.binding
    boundary = LocalExecutionBoundary(binding, "opencode", editable=False)
    result = InvocationProcessSupervisor().run(replace(request, backend_type="opencode"), boundary=boundary)
    assert result.outcome is InvocationOutcome.SUCCEEDED, result
    assert result.stdout.strip() == "DENIED"
    assert sentinel.read_text() == "original"
    assert result.direct_process_complete and not result.writer_complete
    assert boundary.evidence().writer_completion is EvidenceStatus.UNKNOWN
    assert boundary.evidence().confined_result_authorized
    assert not boundary.evidence().handoff_authorized
