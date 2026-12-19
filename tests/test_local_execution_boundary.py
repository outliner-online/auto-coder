import contextlib
import functools
import http.server
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src.auto_coder.backend_manager import BackendManager
from src.auto_coder.exceptions import LocalWriterSettlementError, SessionWorkspaceCompatibilityError
from src.auto_coder.invocation_process_supervisor import InvocationOutcome, InvocationProcessSupervisor, SupervisedInvocationResult, WriterState
from src.auto_coder.local_execution_boundary import (
    BackendOutcome,
    EvidenceStatus,
    LocalBoundaryError,
    LocalExecutionBoundary,
    bind_local_execution_boundary,
    get_current_local_execution_boundary,
)
from src.auto_coder.local_session_continuation import LocalContinuationError
from src.auto_coder.utils import CommandExecutor, bind_command_execution_cwd, bind_supervised_command_execution, reset_command_execution_cwd
from src.auto_coder.worktree_utils import LocalWorkspaceBinding, LocalWorkspaceOwnership, bind_retained_local_workspace
from tests.utils.workspace import write_target_test_script


def _binding(tmp_path: Path) -> LocalWorkspaceBinding:
    caller = tmp_path / "caller"
    workspace = tmp_path / "private" / "repository"
    git_dir = caller / ".git"
    workspace.mkdir(parents=True)
    git_dir.mkdir(parents=True)
    write_target_test_script(workspace)
    return LocalWorkspaceBinding(
        invocation_id="invocation-1",
        caller_root=caller,
        caller_git_dir=git_dir,
        caller_common_dir=git_dir,
        initial_head="refs/heads/main",
        initial_commit="a" * 40,
        index_checksum="index",
        file_snapshot_checksum="files",
        workspace=workspace,
        ownership=LocalWorkspaceOwnership(),
    )


def test_incomplete_evidence_cannot_authorize_confined_result(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "opencode", editable=True)
    invocation_id = boundary.binding.invocation_id
    boundary.record_backend_success(invocation_id)

    with pytest.raises(LocalBoundaryError, match="lacks complete"):
        boundary.require_promotable()

    evidence = boundary.evidence()
    assert evidence.backend_outcome is BackendOutcome.SUCCEEDED
    assert evidence.filesystem_enforcement is EvidenceStatus.UNKNOWN
    assert evidence.publication_enforcement is EvidenceStatus.UNKNOWN
    assert evidence.writer_completion is EvidenceStatus.UNKNOWN
    assert evidence.violation_observation is EvidenceStatus.UNKNOWN
    assert evidence.confined_result_authorized is False


def test_complete_matching_evidence_authorizes_with_recorded_denial(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "muse", editable=True)
    invocation_id = boundary.binding.invocation_id
    boundary.record_backend_success(invocation_id)
    boundary.record_enforcement(
        invocation_id,
        filesystem=EvidenceStatus.ESTABLISHED,
        publication=EvidenceStatus.ESTABLISHED,
        writers=EvidenceStatus.ESTABLISHED,
        violations_observed=EvidenceStatus.ESTABLISHED,
    )
    assert boundary.require_promotable().confined_result_authorized is True
    boundary.report_policy_violation(invocation_id, "external publication denied")
    boundary.record_backend_success(invocation_id)

    assert boundary.require_promotable().confined_result_authorized is True
    assert boundary.evidence().policy_violation is True
    assert boundary.evidence().failure is None
    assert boundary.evidence().promotable is True


@pytest.mark.parametrize("failure", ["backend", "filesystem", "writers", "observation"])
def test_policy_denial_does_not_override_execution_failure(tmp_path: Path, failure: str) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "codex", editable=True)
    invocation_id = boundary.binding.invocation_id
    boundary.record_backend_success(invocation_id)
    boundary.record_enforcement(
        invocation_id,
        filesystem=EvidenceStatus.FAILED if failure == "filesystem" else EvidenceStatus.ESTABLISHED,
        publication=EvidenceStatus.UNKNOWN,
        writers=EvidenceStatus.UNKNOWN if failure == "writers" else EvidenceStatus.ESTABLISHED,
        violations_observed=EvidenceStatus.UNKNOWN if failure == "observation" else EvidenceStatus.ESTABLISHED,
    )
    if failure == "backend":
        boundary.record_backend_failure(invocation_id, "provider failed")
    boundary.report_policy_violation(invocation_id, "filesystem policy denied /dev/tty")

    evidence = boundary.evidence()
    assert evidence.policy_violation is True
    assert evidence.confined_result_authorized is False
    assert evidence.handoff_authorized is False
    if failure == "backend":
        assert evidence.failure == "provider failed"
    elif failure == "filesystem":
        assert evidence.failure == "local execution enforcement failed"
    else:
        assert evidence.failure is None


def test_operational_success_does_not_require_retired_publication_certificate(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "codex", editable=True)
    invocation_id = boundary.binding.invocation_id
    boundary.record_backend_success(invocation_id)
    boundary.record_enforcement(
        invocation_id,
        filesystem=EvidenceStatus.ESTABLISHED,
        publication=EvidenceStatus.UNKNOWN,
        writers=EvidenceStatus.ESTABLISHED,
        violations_observed=EvidenceStatus.ESTABLISHED,
    )

    boundary.record_direct_process_completion(invocation_id)
    evidence = boundary.require_confined_result(invocation_id)
    assert evidence.confined_result_authorized is True
    assert evidence.publication_enforcement is EvidenceStatus.UNKNOWN


def test_provider_session_is_turn_scoped_metadata_not_edit_authority(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "codex", editable=False)
    invocation_id = boundary.binding.invocation_id
    boundary.record_provider_session(invocation_id, " session-1 ")
    boundary.record_backend_success(invocation_id)
    boundary.record_enforcement(
        invocation_id,
        filesystem=EvidenceStatus.ESTABLISHED,
        publication=EvidenceStatus.UNKNOWN,
        writers=EvidenceStatus.ESTABLISHED,
        violations_observed=EvidenceStatus.ESTABLISHED,
    )

    boundary.record_direct_process_completion(invocation_id)
    evidence = boundary.require_confined_result(invocation_id)
    assert evidence.provider_session_id == "session-1"
    assert evidence.turn_id != evidence.invocation_id
    with pytest.raises(LocalBoundaryError, match="no-edit evidence"):
        boundary.require_confined_result(invocation_id, for_edit_promotion=True)
    with pytest.raises(LocalBoundaryError, match="session identity changed"):
        boundary.record_provider_session(invocation_id, "session-2")


def test_supervised_command_uses_bound_root_and_removes_git_overrides(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "codex", editable=True)

    class RecordingSupervisor:
        def __init__(self) -> None:
            self.request = None

        def run(self, request, *, boundary):
            self.request = request
            boundary.record_filesystem_enforcement(request.invocation_id, EvidenceStatus.ESTABLISHED)
            boundary.record_writer_completion(request.invocation_id)
            boundary.record_violation_observation(request.invocation_id)
            boundary.record_backend_success(request.invocation_id)
            return SupervisedInvocationResult(
                request.invocation_id,
                InvocationOutcome.SUCCEEDED,
                WriterState.POSITIVELY_STOPPED,
                0,
                "provider output",
                "",
            )

    supervisor = RecordingSupervisor()
    environment = {"PATH": "/bin", "GIT_DIR": str(boundary.binding.caller_git_dir), "GIT_WORK_TREE": str(boundary.binding.caller_root)}
    with bind_supervised_command_execution(supervisor, boundary):  # type: ignore[arg-type]
        result = CommandExecutor.run_command(["provider", "--flag"], cwd=str(boundary.binding.workspace), env=environment, stdin_text="full prompt")

    assert result.success is True
    assert result.stdout == "provider output"
    assert supervisor.request is not None
    assert supervisor.request.cwd == boundary.binding.workspace
    assert supervisor.request.prompt == "full prompt"
    assert supervisor.request.arguments == ("--flag",)
    assert "GIT_DIR" not in supervisor.request.environment
    assert "GIT_WORK_TREE" not in supervisor.request.environment
    assert supervisor.request.protected_paths == (
        boundary.binding.caller_root,
        boundary.binding.caller_git_dir,
        boundary.binding.caller_common_dir,
    )


@pytest.mark.parametrize("cache_selection", ["home", "xdg", "explicit", "relative"])
def test_editable_codex_cache_is_bound_to_real_supervised_launch(tmp_path: Path, cache_selection: str, _use_real_commands: None) -> None:
    binding = _binding(tmp_path)
    boundary = LocalExecutionBoundary(binding, "codex", editable=True)
    original_home = tmp_path / "shared-home"
    original_home.mkdir()
    runtime_root = tmp_path / "runtime"
    environment = {"PATH": os.environ["PATH"], "HOME": str(original_home), "AUTO_CODER_RUNTIME_ROOT": str(runtime_root)}
    if cache_selection == "xdg":
        environment["XDG_CACHE_HOME"] = str(tmp_path / "xdg")
        cache = tmp_path / "xdg" / "uv"
    elif cache_selection == "explicit":
        environment["UV_CACHE_DIR"] = str(tmp_path / "explicit-uv")
        environment["XDG_CACHE_HOME"] = str(tmp_path / "ignored-xdg")
        cache = tmp_path / "explicit-uv"
    elif cache_selection == "relative":
        environment["UV_CACHE_DIR"] = "relative-cache"
        cache = binding.workspace / "relative-cache"
    else:
        cache = original_home / ".cache" / "uv"
    peer = tmp_path / "peer"
    peer.mkdir()
    sentinel = peer / "untouched"
    sentinel.write_text("original")
    uv = shutil.which("uv") or pytest.fail("uv is required for the supervised cache regression")
    code = (
        "import os, pathlib, subprocess, sys; "
        "cache = pathlib.Path(subprocess.check_output([sys.argv[1], 'cache', 'dir'], text=True).strip()); "
        "print(cache); print(os.environ['HOME']); print(os.environ['UV_LINK_MODE']); "
        "(cache / 'cache-marker').write_text('persisted'); "
        "\ntry: pathlib.Path(sys.argv[2]).write_text('wrong')\nexcept PermissionError: print('peer denied')\n"
    )
    with bind_supervised_command_execution(InvocationProcessSupervisor(), boundary):
        result = CommandExecutor.run_command([sys.executable, "-c", code, uv, str(sentinel)], cwd=str(binding.workspace), env=environment, timeout=30)
    private_home = runtime_root / "local-invocations" / binding.invocation_id / "home"
    assert result.success, result
    assert result.stdout.splitlines() == [str(cache), str(private_home), "copy", "peer denied"]
    assert (cache / "cache-marker").read_text() == "persisted"
    assert not private_home.exists()
    assert sentinel.read_text() == "original"


def test_editable_codex_reuses_locked_wheel_offline_in_fresh_workspace(tmp_path: Path, _use_real_commands: None) -> None:
    from tests.test_worker_versions_integration import _QuietHandler, _write_dependency_wheel

    uv = shutil.which("uv") or pytest.fail("uv is required for the supervised sync regression")
    original_home = tmp_path / "shared-home"
    original_home.mkdir()
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    wheel = _write_dependency_wheel(wheels)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_QuietHandler, directory=str(wheels)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    first = _binding(tmp_path / "first")
    second = _binding(tmp_path / "second")
    url = f"http://127.0.0.1:{server.server_port}/{wheel.name}"
    project = f'[project]\nname = "fixture-project"\nversion = "0.1.0"\nrequires-python = ">=3.12"\ndependencies = ["fixture-dependency @ {url}"]\n[tool.uv]\npackage = false\n'
    for binding in (first, second):
        (binding.workspace / "pyproject.toml").write_text(project)

    def sync(binding: LocalWorkspaceBinding, *, offline: bool):
        environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(original_home),
            "AUTO_CODER_RUNTIME_ROOT": str(binding.workspace.parent / "runtime"),
            "UV_PYTHON_DOWNLOADS": "never",
            "UV_OFFLINE": "1" if offline else "0",
        }
        boundary = LocalExecutionBoundary(binding, "codex", editable=True)
        command = [uv, "sync", "--python", sys.executable]
        if offline:
            command.append("--locked")
        with bind_supervised_command_execution(InvocationProcessSupervisor(), boundary):
            return CommandExecutor.run_command(command, cwd=str(binding.workspace), env=environment, timeout=45)

    try:
        initial = sync(first, offline=False)
        assert initial.success, initial
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    # A new private HOME and repository must reuse the cached wheel even when
    # the original download server is unavailable. Local edits cannot alter it.
    (second.workspace / "uv.lock").write_bytes((first.workspace / "uv.lock").read_bytes())
    first_package = next((first.workspace / ".venv").glob("lib/python*/site-packages/fixture_dependency/__init__.py"))
    first_package.write_text("VERSION = 'modified'\n")
    cached = sync(second, offline=True)
    assert cached.success, cached
    second_package = next((second.workspace / ".venv").glob("lib/python*/site-packages/fixture_dependency/__init__.py"))
    assert second_package.read_text() == "VERSION = '1.0'\n"
    assert first_package.read_text() == "VERSION = 'modified'\n"
    assert not os.path.samefile(first_package, second_package)


def test_editable_codex_cache_rejects_protected_caller_before_creation(tmp_path: Path, _use_real_commands: None) -> None:
    binding = _binding(tmp_path)
    boundary = LocalExecutionBoundary(binding, "codex", editable=True)
    cache = binding.caller_root / "new-cache"
    with bind_supervised_command_execution(InvocationProcessSupervisor(), boundary):
        result = CommandExecutor.run_command([sys.executable, "-c", "raise AssertionError('must not start')"], cwd=str(binding.workspace), env={"HOME": str(tmp_path), "UV_CACHE_DIR": str(cache)})
    assert not result.success
    assert "uv cache overlaps protected caller data" in result.stderr
    assert not cache.exists()


def test_noedit_codex_receives_invocation_owned_home_and_temp(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "codex", editable=False)
    original_codex_home = tmp_path / "shared-codex-home"
    original_codex_home.mkdir()
    (original_codex_home / "auth.json").write_text("credential copy")
    (original_codex_home / "config.toml").write_text("model = 'test-model'\n")

    class RecordingSupervisor:
        request = None

        def run(self, request, *, boundary):
            self.request = request
            assert Path(request.environment["HOME"]).is_dir()
            assert Path(request.environment["TMPDIR"]).is_dir()
            assert Path(request.environment["CODEX_HOME"]).parent == Path(request.environment["HOME"])
            assert (Path(request.environment["CODEX_HOME"]) / "auth.json").read_text() == "credential copy"
            assert (Path(request.environment["CODEX_HOME"]) / "config.toml").read_text() == "model = 'test-model'\n"
            return SupervisedInvocationResult(
                request.invocation_id,
                InvocationOutcome.SUCCEEDED,
                WriterState.POSITIVELY_STOPPED,
                0,
                "review output",
                "",
            )

    supervisor = RecordingSupervisor()
    environment = {"PATH": "/bin", "HOME": str(tmp_path), "CODEX_HOME": str(original_codex_home), "AUTO_CODER_RUNTIME_ROOT": str(tmp_path), "UV_CACHE_DIR": str(tmp_path / "unused-cache")}
    with bind_supervised_command_execution(supervisor, boundary):  # type: ignore[arg-type]
        result = CommandExecutor.run_command(["provider"], cwd=str(boundary.binding.workspace), env=environment)

    assert result.success is True
    assert supervisor.request is not None
    assert len(supervisor.request.runtime_paths) == 1
    assert not (tmp_path / "unused-cache").exists()
    runtime = supervisor.request.runtime_paths[0]
    assert supervisor.request.environment["HOME"] == str(runtime / "home")
    assert supervisor.request.environment["TMPDIR"] == str(runtime / "tmp")
    assert supervisor.request.environment["CODEX_HOME"] == str(runtime / "home" / ".codex")
    assert not runtime.exists()


@pytest.mark.parametrize("unsafe_output", [False, True])
def test_noedit_codex_final_message_is_written_outside_read_only_repository(tmp_path: Path, unsafe_output: bool) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "codex", editable=False)
    destination = boundary.binding.workspace / "final.txt"
    destination.touch()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside content")

    class RecordingSupervisor:
        def run(self, request, *, boundary):
            assert request.effective_mode == "no-edit"
            assert request.arguments[:2] == ("--sandbox", "danger-full-access")
            assert request.environment["GIT_OPTIONAL_LOCKS"] == "0"
            index = request.arguments.index("--output-last-message")
            provider_output = Path(request.arguments[index + 1])
            assert provider_output.parent == request.runtime_paths[0] / "tmp"
            assert provider_output != destination
            if unsafe_output:
                provider_output.symlink_to(outside)
            else:
                provider_output.write_text("final answer")
            return SupervisedInvocationResult(
                request.invocation_id,
                InvocationOutcome.SUCCEEDED,
                WriterState.POSITIVELY_STOPPED,
                0,
                "",
                "",
            )

    evidence = SimpleNamespace(
        worker_uid=65532,
        worker_gid=65532,
        root=boundary.binding.workspace,
        git_dir=boundary.binding.workspace / ".git",
        common_dir=boundary.binding.workspace / ".git",
        head="a" * 40,
        readable_regular_files=1,
        tracked_contents_checksum="checksum",
    )
    environment = {"PATH": "/bin", "HOME": str(tmp_path), "AUTO_CODER_RUNTIME_ROOT": str(tmp_path), "GIT_OPTIONAL_LOCKS": "1"}
    with (
        patch("src.auto_coder.repository_readiness.verify_worker_repository", return_value=evidence),
        bind_retained_local_workspace(boundary.binding, is_noedit=True),
        bind_local_execution_boundary(boundary.binding, backend_type="codex", editable=False) as current_boundary,
        bind_supervised_command_execution(RecordingSupervisor(), current_boundary),  # type: ignore[arg-type]
    ):
        result = CommandExecutor.run_command(
            ["codex", "--sandbox", "read-only", "exec", "--output-last-message", str(destination), "-"],
            cwd=str(boundary.binding.workspace),
            env=environment,
        )

    assert result.success is not unsafe_output
    assert destination.read_text() == ("" if unsafe_output else "final answer")
    assert outside.read_text() == "outside content"


def test_cross_invocation_and_late_evidence_are_rejected(tmp_path: Path) -> None:
    boundary = LocalExecutionBoundary(_binding(tmp_path), "opencode", editable=True)
    with pytest.raises(LocalBoundaryError, match="different local invocation"):
        boundary.record_backend_success("another-invocation")
    boundary.close()
    with pytest.raises(LocalBoundaryError, match="evidence is closed"):
        boundary.record_backend_success(boundary.binding.invocation_id)


def test_normal_manager_return_remains_legacy_and_uncertified(tmp_path: Path, _use_real_commands: None) -> None:
    class SuccessfulClient:
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def __init__(self) -> None:
            self.boundary: LocalExecutionBoundary | None = None

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            self.boundary = get_current_local_execution_boundary()
            assert self.boundary is not None
            return "plausible success"

        def get_last_session_id(self) -> None:
            return None

    repository = tmp_path / "real-repository"
    repository.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(repository)
    (repository / "tracked.txt").write_text("initial\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
    client = SuccessfulClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    token = bind_command_execution_cwd(str(repository))
    try:
        assert manager._run_llm_cli("implement") == "plausible success"
    finally:
        reset_command_execution_cwd(token)

    assert client.boundary is not None
    evidence = client.boundary.evidence()
    assert evidence.backend_outcome is BackendOutcome.SUCCEEDED
    assert evidence.writer_completion is EvidenceStatus.UNKNOWN
    assert evidence.filesystem_enforcement is EvidenceStatus.UNKNOWN
    assert evidence.publication_enforcement is EvidenceStatus.UNKNOWN
    assert evidence.confined_result_authorized is False


def test_boundary_is_invocation_local_and_rejects_nesting(tmp_path: Path) -> None:
    binding = _binding(tmp_path)
    assert get_current_local_execution_boundary() is None

    with bind_local_execution_boundary(binding, backend_type="codex", editable=False) as boundary:
        assert get_current_local_execution_boundary() is boundary
        with pytest.raises(LocalBoundaryError, match="already active"):
            with bind_local_execution_boundary(binding, backend_type="codex", editable=False):
                pass

    assert get_current_local_execution_boundary() is None


def test_boundary_rejects_workspace_aliasing_caller_authority(tmp_path: Path) -> None:
    binding = _binding(tmp_path)
    unsafe = LocalWorkspaceBinding(
        invocation_id=binding.invocation_id,
        caller_root=binding.caller_root,
        caller_git_dir=binding.caller_git_dir,
        caller_common_dir=binding.caller_common_dir,
        initial_head=binding.initial_head,
        initial_commit=binding.initial_commit,
        index_checksum=binding.index_checksum,
        file_snapshot_checksum=binding.file_snapshot_checksum,
        workspace=binding.caller_root,
        ownership=binding.ownership,
    )

    with pytest.raises(LocalBoundaryError, match="aliases caller-owned Git state"):
        LocalExecutionBoundary(unsafe, "opencode", editable=True)


def test_noedit_constructed_client_creates_read_only_boundary(tmp_path: Path) -> None:
    class NoEditClient:
        use_noedit_options = True
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            assert boundary.editable is False
            assert is_noedit is True
            return "read-only result"

        def get_last_session_id(self) -> None:
            return None

    repository = tmp_path / "repository"
    repository.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(repository)
    (repository / "tracked.txt").write_text("initial\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)

    client = NoEditClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    binding = _binding(tmp_path / "binding")
    with (
        patch("src.auto_coder.backend_manager.isolated_local_llm_worktree", return_value=contextlib.nullcontext()),
        patch("src.auto_coder.backend_manager.get_current_local_workspace", return_value=binding),
    ):
        token = bind_command_execution_cwd(str(repository))
        try:
            assert manager._run_llm_cli("inspect") == "read-only result"
        finally:
            reset_command_execution_cwd(token)


def test_dynamic_client_attribute_does_not_invent_noedit_mode(tmp_path: Path) -> None:
    """Mock/proxy clients without an explicit Boolean must not change mode."""
    from unittest.mock import MagicMock

    client = MagicMock(model_name="test-model")
    client.config_backend = SimpleNamespace(backend_type="opencode")
    client._run_llm_cli.return_value = "editable result"
    client.get_last_session_id.return_value = None
    binding = _binding(tmp_path)
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    with (
        patch("src.auto_coder.backend_manager.isolated_local_llm_worktree", return_value=contextlib.nullcontext()),
        patch("src.auto_coder.backend_manager.get_current_local_workspace", return_value=binding),
    ):
        assert manager._run_llm_cli("implement") == "editable result"

    client._run_llm_cli.assert_called_once_with("implement", is_noedit=False)


def test_local_continuations_are_refused_before_rebinding_session_workspace(tmp_path: Path) -> None:
    class ConcurrentClient:
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def __init__(self) -> None:
            self.entered = threading.Barrier(2)
            self.calls: dict[str, tuple[bool, bool]] = {}

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            self.entered.wait(timeout=5)
            self.calls[session_id] = (is_noedit, boundary.editable)
            return session_id

        def get_last_session_id(self) -> None:
            return None

    client = ConcurrentClient()
    binding = _binding(tmp_path)
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    manager._released_local_workspace_sessions.update({"read-only", "editable"})

    errors: list[BaseException] = []

    def run(session_id: str, is_noedit: bool) -> None:
        try:
            manager.continue_session(session_id, "continue", is_noedit=is_noedit)
        except BaseException as exc:
            errors.append(exc)

    with (
        patch("src.auto_coder.backend_manager.isolated_local_llm_worktree", return_value=contextlib.nullcontext()),
        patch("src.auto_coder.backend_manager.get_current_local_workspace", return_value=binding),
    ):
        first = threading.Thread(target=run, args=("read-only", True))
        second = threading.Thread(target=run, args=("editable", False))
        first.start()
        second.start()
        first.join(timeout=5)
        second.join(timeout=5)

    assert len(errors) == 2
    assert all(isinstance(error, SessionWorkspaceCompatibilityError) for error in errors)
    assert client.calls == {}


def test_successful_edit_session_is_refused_after_its_private_root_is_released(tmp_path: Path, _use_real_commands: None) -> None:
    class EditingClient:
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def __init__(self) -> None:
            self.fresh_calls = 0
            self.continued_calls = 0

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            self.fresh_calls += 1
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            (boundary.binding.workspace / "result.txt").write_text("accepted result\n")
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "fresh result"

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            self.continued_calls += 1
            return "incorrect continuation"

        def get_last_session_id(self) -> str:
            return "released-session"

    repository = tmp_path / "repository"
    repository.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(repository)
    (repository / "tracked.txt").write_text("initial\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
    client = EditingClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    token = bind_command_execution_cwd(str(repository))
    try:
        assert manager._run_llm_cli("first") == "fresh result"
        assert manager._run_llm_cli("second") == "fresh result"
    finally:
        reset_command_execution_cwd(token)

    assert client.fresh_calls == 2
    assert client.continued_calls == 0
    assert (repository / "result.txt").read_text() == "accepted result\n"


def test_retained_continuation_rejects_a_different_current_caller_before_submission(tmp_path: Path, _use_real_commands: None) -> None:
    class RetainedClient:
        supports_retained_local_continuation = True
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def __init__(self) -> None:
            self.continued_calls = 0

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "fresh"

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            self.continued_calls += 1
            return "must not run"

        def get_last_session_id(self) -> str:
            return "retained-session"

    def repository(path: Path) -> None:
        path.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
        write_target_test_script(path)
        (path / "tracked.txt").write_text("initial\n")
        subprocess.run(["git", "add", "tracked.txt"], cwd=path, check=True)
        subprocess.run(["git", "commit", "-qm", "initial"], cwd=path, check=True)

    import subprocess

    caller_a = tmp_path / "caller-a"
    caller_b = tmp_path / "caller-b"
    repository(caller_a)
    repository(caller_b)
    client = RetainedClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])

    token = bind_command_execution_cwd(str(caller_a))
    try:
        assert manager._run_llm_cli("first") == "fresh"
        manager.authorize_retained_local_session_reuse("retained-session")
        (caller_a / "tracked.txt").write_text("unrelated caller change\n")
        with pytest.raises(LocalContinuationError, match="checkpoint changed"):
            manager.continue_session("retained-session", "must not submit")
    finally:
        reset_command_execution_cwd(token)

    token = bind_command_execution_cwd(str(caller_b))
    try:
        with pytest.raises(LocalContinuationError, match="controller ownership"):
            manager.continue_session("retained-session", "second")
    finally:
        reset_command_execution_cwd(token)
    assert client.continued_calls == 0


def test_retained_continuation_survives_intervening_fresh_calls(tmp_path: Path, _use_real_commands: None) -> None:
    class InterleavedClient:
        supports_retained_local_continuation = True
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def __init__(self) -> None:
            self.session_id: str | None = None
            self.fresh_sessions = iter(("session-s1", "session-s2", "session-s3"))
            self.fresh_turns: list[tuple[str, str, str]] = []
            self.continued_turns: list[tuple[str, str, str, str]] = []

        def clear_last_session_id(self) -> None:
            self.session_id = None

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            self.session_id = next(self.fresh_sessions)
            self.fresh_turns.append((self.session_id, boundary.binding.invocation_id, boundary.turn_id))
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return f"fresh {self.session_id}"

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            self.session_id = session_id
            self.continued_turns.append(
                (
                    session_id,
                    prompt,
                    boundary.binding.invocation_id,
                    boundary.turn_id,
                )
            )
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "continued session-s1"

        def get_last_session_id(self) -> str | None:
            return self.session_id

    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(repository)
    (repository / "tracked.txt").write_text("initial\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
    client = InterleavedClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(
            default_backend="renamed-local",
            default_client=client,
            factories={"renamed-local": lambda: client},
            order=["renamed-local"],
        )

    token = bind_command_execution_cwd(str(repository))
    try:
        assert manager.run_prompt("create S1") == "fresh session-s1"
        s1_binding = manager._retained_local_sessions["session-s1"].binding
        manager.authorize_retained_local_session_reuse("session-s1")

        assert manager.run_prompt("create unrelated S2") == "fresh session-s2"
        assert manager.get_last_session_id() == "session-s2"
        assert manager.has_retained_local_session("session-s1")

        assert manager.continue_session("session-s1", "continue exact S1") == "continued session-s1"
        assert manager._last_continue_session_resumed is True
        assert client.continued_turns[0][:2] == ("session-s1", "continue exact S1")
        assert client.continued_turns[0][2] == s1_binding.invocation_id
        assert client.continued_turns[0][3] != client.fresh_turns[0][2]

        assert manager.run_prompt("create S3") == "fresh session-s3"
        assert manager.get_last_session_id() == "session-s3"
        assert manager._last_continue_session_resumed is False
        assert not manager.has_retained_local_session("session-s1")
        assert not manager.has_retained_local_session("session-s2")
        assert not s1_binding.workspace.parent.exists()
        assert set(manager._retained_local_sessions) == {"session-s3"}
    finally:
        reset_command_execution_cwd(token)

    assert [turn[0] for turn in client.fresh_turns] == [
        "session-s1",
        "session-s2",
        "session-s3",
    ]
    assert len(client.continued_turns) == 1


def test_retained_continuation_with_unknown_current_writer_settlement_is_incomplete(tmp_path: Path, _use_real_commands: None) -> None:
    class UnsettledContinuationClient:
        supports_retained_local_continuation = True
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "fresh"

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            assert (boundary.binding.workspace / "node_modules" / "initial-test-runs").read_text() == "initial\n"
            (boundary.binding.workspace / "tracked.txt").write_text("unsettled edit\n")
            return "textually successful but unsettled"

        def get_last_session_id(self) -> str:
            return "retained-session"

    import subprocess

    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(repository, "#!/bin/bash\nmkdir -p node_modules\nprintf 'initial\\n' >> node_modules/initial-test-runs\n")
    (repository / "tracked.txt").write_text("initial\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
    client = UnsettledContinuationClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    token = bind_command_execution_cwd(str(repository))
    try:
        assert manager._run_llm_cli("first") == "fresh"
        manager.authorize_retained_local_session_reuse("retained-session")
        with pytest.raises(LocalWriterSettlementError, match="settlement is uncertain"):
            manager.continue_session("retained-session", "second")
    finally:
        reset_command_execution_cwd(token)
    assert manager._last_continue_session_resumed is False
    assert (repository / "tracked.txt").read_text() == "initial\n"


def test_retained_continuation_policy_denial_allows_caller_handoff(tmp_path: Path, _use_real_commands: None) -> None:
    class ViolatingContinuationClient:
        supports_retained_local_continuation = True
        use_noedit_options = False
        model_name = "test-model"
        config_backend = SimpleNamespace(backend_type="opencode")

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "fresh"

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            (boundary.binding.workspace / "tracked.txt").write_text("denied continuation edit\n")
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.report_policy_violation(boundary.binding.invocation_id, "filesystem policy denied an operation")
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return "successful with denied operation"

        def get_last_session_id(self) -> str:
            return "retained-session"

    import subprocess

    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(repository)
    (repository / "tracked.txt").write_text("initial\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
    client = ViolatingContinuationClient()
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(default_backend="alias", default_client=client, factories={"alias": lambda: client}, order=["alias"])
    token = bind_command_execution_cwd(str(repository))
    try:
        assert manager._run_llm_cli("first") == "fresh"
        manager.authorize_retained_local_session_reuse("retained-session")
        assert manager.continue_session("retained-session", "second") == "successful with denied operation"
    finally:
        reset_command_execution_cwd(token)

    assert manager._last_continue_session_resumed is True
    assert (repository / "tracked.txt").read_text() == "denied continuation edit\n"


def test_codex_supervised_setup_failure_never_starts_provider(tmp_path: Path, _use_real_commands) -> None:
    from src.auto_coder.filesystem_confinement import LandlockFilesystemPolicy
    from src.auto_coder.invocation_process_supervisor import InvocationProcessSupervisor
    from tests.utils.supervised_local import ProcessGroupOwner

    binding = _binding(tmp_path)
    marker = tmp_path / "provider-started"
    executable = tmp_path / "codex"
    executable.write_text(f"#!/bin/sh\nprintf started > '{marker}'\n")
    executable.chmod(0o755)
    owner = ProcessGroupOwner()
    supervisor = InvocationProcessSupervisor(
        owner=owner,  # type: ignore[arg-type]
        filesystem_policy_factory=lambda: LandlockFilesystemPolicy(read_visibility=(tmp_path / "missing-policy-input",)),
    )
    with (
        patch(
            "src.auto_coder.repository_readiness.verify_worker_repository",
            return_value=SimpleNamespace(worker_uid=65532, worker_gid=65532, root=binding.workspace, git_dir=binding.workspace / ".git", common_dir=binding.workspace / ".git", head="a" * 40, readable_regular_files=1, tracked_contents_checksum="checksum"),
        ),
        bind_retained_local_workspace(binding, is_noedit=True),
        bind_local_execution_boundary(binding, backend_type="codex", editable=False) as boundary,
        bind_supervised_command_execution(supervisor, boundary),
    ):
        result = CommandExecutor.run_command(
            [str(executable), "--sandbox", "read-only", "exec", "-"],
            env={"PATH": "/bin", "HOME": str(tmp_path), "AUTO_CODER_RUNTIME_ROOT": str(tmp_path)},
        )
    assert result.success is False
    assert not marker.exists()
    assert result.stderr.startswith(
        (
            "the Linux runtime does not provide usable Landlock confinement",
            "visible runtime input is unavailable:",
        )
    )
    if result.stderr.startswith("visible runtime input is unavailable:"):
        assert str(tmp_path / "missing-policy-input") in result.stderr
    assert boundary.evidence().backend_outcome is BackendOutcome.UNKNOWN


def test_adversarial_validation_retains_and_authorizes_local_session_across_all_continuations(
    tmp_path: Path,
    _use_real_commands: None,
) -> None:
    import json
    import subprocess

    from src.auto_coder.adversarial_validator import (
        AdversarialValidationContext,
        FileDiffEvidence,
        IssueRequirement,
        _stable_test_oracle_gap_id,
        run_adversarial_validation,
    )
    from src.auto_coder.automation_config import AutomationConfig
    from src.auto_coder.reviewer_session_registry import ReviewerSessionRegistry, TestOracleGap

    class MultiTurnMuseReviewer:
        supports_retained_local_continuation = True
        use_noedit_options = True
        model_name = "muse-spark-1.3"
        config_backend = SimpleNamespace(backend_type="muse")

        def __init__(self, responses: list[str]) -> None:
            self._responses = iter(responses)
            self.session_id: str | None = None
            self.fresh_prompts: list[str] = []
            self.continued_prompts: list[tuple[str, str, bool]] = []

        def clear_last_session_id(self) -> None:
            self.session_id = None

        def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            self.session_id = "muse-review-session-1"
            self.fresh_prompts.append(prompt)
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return next(self._responses)

        def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
            boundary = get_current_local_execution_boundary()
            assert boundary is not None
            self.session_id = session_id
            self.continued_prompts.append((session_id, prompt, is_noedit))
            boundary.record_writer_completion(boundary.binding.invocation_id)
            boundary.record_violation_observation(boundary.binding.invocation_id)
            return next(self._responses)

        def get_last_session_id(self) -> str | None:
            return self.session_id

    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repository, check=True)
    write_target_test_script(
        repository,
        "#!/bin/bash\n" 'if [[ "$1" == *"missing"* ]]; then\n' "  echo 'collected 0 items'\n" "  exit 5\n" "fi\n" "echo '1 passed'\n" "exit 0\n",
    )
    (repository / "tests").mkdir(exist_ok=True)
    (repository / "tests" / "test_feature.py").write_text("def test_ok():\n    assert True\n")
    (repository / "src").mkdir(exist_ok=True)
    (repository / "src" / "feature.py").write_text("value = 1\n")
    subprocess.run(["git", "add", "."], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "initial"], cwd=repository, check=True)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    prior_sha = "a" * 40

    gap_id = _stable_test_oracle_gap_id("REQ-001", "Feature.apply", "Rejected input preserves state.")
    gap = TestOracleGap(
        gap_id=gap_id,
        requirement_id="REQ-001",
        requirement_text="Feature must preserve state.",
        authoritative_boundary="Feature.apply",
        invariant="Rejected input preserves state.",
        plausible_incorrect_implementation="Mutate state before validation.",
        why_tests_still_pass="No direct test.",
        material_consequence="Corrupted state.",
        focused_regression_scenario="Call Feature.apply with invalid input and assert state is unchanged.",
        anchor_path="src/feature.py",
        anchor_line=1,
        status="RESOLVED",
        resolution_evidence="Historical H1 evidence.",
        resolution_head_sha=prior_sha,
    )
    resolved_gap_dict = {
        "gap_id": gap_id,
        "requirement_id": "REQ-001",
        "authoritative_boundary": "Feature.apply",
        "invariant": "Rejected input preserves state.",
        "plausible_incorrect_implementation": "Mutate state before validation.",
        "why_tests_still_pass": "No direct test.",
        "material_consequence": "Corrupted state.",
        "focused_regression_scenario": "Call Feature.apply with invalid input and assert state is unchanged.",
        "anchor_path": "src/feature.py",
        "anchor_line": 1,
        "anchor_side": "RIGHT",
        "anchor_start_line": None,
        "discovery_phase": "REREVIEW",
        "rereview_exception_reason": "NONE",
        "rereview_exception_evidence": "",
        "status": "RESOLVED",
        "resolution_evidence": (f"tests/test_feature.py exercises Feature.apply at {head_sha} " "and asserts rejected input preserves state."),
    }

    initial_reply = json.dumps(
        {
            "result": "PASS",
            "summary": "Initial pass with incomplete file evidence",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "src/feature.py inspected"}],
            "findings": [],
            "test_oracle_gaps": [resolved_gap_dict],
        }
    )
    evidence_completion_reply = json.dumps(
        {
            "result": "INCONCLUSIVE",
            "summary": "Recovered extra.py; requesting dynamic check on invalid path first",
            "dynamic_check_requested": "client/src/components/YjsTableView.test.ts",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "src/feature.py and extra.py inspected"}],
            "evidence_recovery": [
                {
                    "path": "src/extra.py",
                    "source": "GitHub REST pull-request files representation",
                    "status": "RECOVERED",
                    "evidence": "Complete controller patch reviewed",
                    "requirement_ids": ["REQ-001"],
                }
            ],
            "findings": [],
            "test_oracle_gaps": [resolved_gap_dict],
        }
    )
    target_correction_reply = json.dumps(
        {
            "result": "INCONCLUSIVE",
            "summary": "Corrected target to valid pytest file",
            "dynamic_check_requested": "tests/test_feature.py",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "src/feature.py inspected"}],
            "findings": [],
            "test_oracle_gaps": [resolved_gap_dict],
        }
    )
    dynamic_followup_reply = json.dumps(
        {
            "result": "PASS",
            "summary": "Dynamic check passed",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "tests/test_feature.py passed"}],
            "findings": [],
            "test_oracle_gaps": [],
        }
    )
    gap_completion_reply = json.dumps(
        {
            "result": "PASS",
            "summary": "Gap resolved on current head",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "tests/test_feature.py passed"}],
            "findings": [],
            "test_oracle_gaps": [resolved_gap_dict],
        }
    )
    rereview_continued_reply = json.dumps(
        {
            "result": "PASS",
            "summary": "Rereview resumed retained local session",
            "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "Verified in retained session"}],
            "findings": [],
            "test_oracle_gaps": [resolved_gap_dict],
        }
    )

    client = MultiTurnMuseReviewer(
        [
            initial_reply,
            evidence_completion_reply,
            target_correction_reply,
            dynamic_followup_reply,
            gap_completion_reply,
            rereview_continued_reply,
        ]
    )
    with patch("pathlib.Path.home", return_value=tmp_path):
        manager = BackendManager(
            default_backend="muse-spark",
            default_client=client,
            factories={"muse-spark": lambda: client},
            order=["muse-spark"],
            automatic_session_resume=False,
        )
    registry = ReviewerSessionRegistry(tmp_path / "reviewer-sessions.json")
    from src.auto_coder.reviewer_session_registry import ReviewerSession

    registry.save(
        ReviewerSession(
            repository="owner/repo",
            pr_number=5711,
            backend_name="muse-spark",
            backend_type="muse",
            model_name="muse-spark-1.3",
            session_id="unretained-prior-session",
            last_head_sha=prior_sha,
            test_oracle_gaps=[gap],
        )
    )

    validation_context = AdversarialValidationContext(
        repo_name="owner/repo",
        pr_number=5711,
        pr_title="Fix feature",
        pr_body="Fixes #1",
        pr_diff="diff --git a/src/feature.py b/src/feature.py\n+value = 1",
        changed_tests=["tests/test_feature.py"],
        all_changed_files=["src/feature.py", "src/extra.py"],
        unverified_files=["src/extra.py"],
        controller_file_evidence=[FileDiffEvidence(path="src/extra.py", patch="+extra = 1", is_complete=True)],
        issue_context="Issue specification: Feature must preserve state.",
        issue_requirements=[IssueRequirement("REQ-001", "Feature must preserve state.")],
        validation_snapshot="snapshot-5711",
    )
    config = AutomationConfig()
    config.TEST_SCRIPT_PATH = str(repository / "scripts" / "test.sh")

    token = bind_command_execution_cwd(str(repository))
    try:
        with (
            patch("src.auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=validation_context),
            patch("src.auto_coder.adversarial_validator.validation_snapshot_is_current", return_value=True),
        ):
            first_result = run_adversarial_validation(
                "owner/repo",
                {"number": 5711, "head": {"sha": head_sha}, "base": {"sha": prior_sha}},
                config,
                backend_manager=manager,
                session_registry=registry,
                execution_cwd=str(repository),
            )
            assert first_result.result == "PASS"
            assert len(client.fresh_prompts) == 1
            # 4 continuations in run 1: evidence_completion, target_correction, dynamic_check_followup, gap_completion
            assert len(client.continued_prompts) == 4
            assert all(sid == "muse-review-session-1" and is_noedit for sid, _, is_noedit in client.continued_prompts)

            # Run 2 with the same retained session in registry: resumes initial review via _continue_reviewer_session
            validation_context_clean = AdversarialValidationContext(
                repo_name="owner/repo",
                pr_number=5711,
                pr_title="Fix feature",
                pr_body="Fixes #1",
                pr_diff="diff --git a/src/feature.py b/src/feature.py\n+value = 1",
                changed_tests=["tests/test_feature.py"],
                all_changed_files=["src/feature.py"],
                issue_context="Issue specification: Feature must preserve state.",
                issue_requirements=[IssueRequirement("REQ-001", "Feature must preserve state.")],
                validation_snapshot="snapshot-5711",
            )
            with patch("src.auto_coder.adversarial_validator.build_adversarial_validation_context", return_value=validation_context_clean):
                second_result = run_adversarial_validation(
                    "owner/repo",
                    {"number": 5711, "head": {"sha": head_sha}, "base": {"sha": prior_sha}},
                    config,
                    backend_manager=manager,
                    session_registry=registry,
                    execution_cwd=str(repository),
                )
            assert second_result.result == "PASS"
            assert len(client.fresh_prompts) == 1
            assert len(client.continued_prompts) == 5
    finally:
        reset_command_execution_cwd(token)
        manager.close()

    # Also verify target_selection_correction continuation on a retained local session
    selection_client = MultiTurnMuseReviewer(
        [
            json.dumps(
                {
                    "result": "INCONCLUSIVE",
                    "summary": "Select missing pytest node",
                    "dynamic_check_requested": "tests/test_feature.py::test_missing",
                    "requirement_coverage": [{"requirement_id": "REQ-001", "status": "VERIFIED", "evidence": "src/feature.py inspected"}],
                    "findings": [],
                    "test_oracle_gaps": [],
                }
            ),
            target_correction_reply,
            dynamic_followup_reply,
        ]
    )
    with patch("pathlib.Path.home", return_value=tmp_path):
        selection_manager = BackendManager(
            default_backend="muse-spark",
            default_client=selection_client,
            factories={"muse-spark": lambda: selection_client},
            order=["muse-spark"],
            automatic_session_resume=False,
        )
    token = bind_command_execution_cwd(str(repository))
    try:
        with patch(
            "src.auto_coder.adversarial_validator.build_adversarial_validation_context",
            return_value=validation_context_clean,
        ):
            selection_result = run_adversarial_validation(
                "owner/repo",
                {"number": 5712, "head": {"sha": head_sha}, "base": {"sha": prior_sha}},
                config,
                backend_manager=selection_manager,
                session_registry=ReviewerSessionRegistry(tmp_path / "selection-sessions.json"),
                execution_cwd=str(repository),
            )
        assert selection_result.result == "PASS"
        assert len(selection_client.fresh_prompts) == 1
        # 2 continuations: target_selection_correction + dynamic_check_followup
        assert len(selection_client.continued_prompts) == 2
    finally:
        reset_command_execution_cwd(token)
        selection_manager.close()
