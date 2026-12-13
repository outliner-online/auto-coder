"""Focused manager/client integration with real Git and a controlled CLI transport.

These tests do not exercise a hosted provider or certify process confinement.
The transport records the same completion facts as existing boundary fixtures.
"""

from dataclasses import dataclass, field

import pytest

from auto_coder.backend_manager import BackendManager
from auto_coder.codex_exec_cloud_client import CodexExecCloudClient
from auto_coder.local_execution_boundary import get_current_local_execution_boundary
from auto_coder.local_session_continuation import LocalContinuationError
from auto_coder.utils import CommandExecutor, CommandResult, bind_command_execution_cwd, reset_command_execution_cwd
from auto_coder.worktree_utils import LocalWorkspaceBinding
from tests.test_codex_exec_cloud_client import DONE, _message, _result, client  # noqa: F401
from tests.test_codex_exec_cloud_edits import _git, _response, repo  # noqa: F401
from tests.utils.workspace import write_target_test_script

pytestmark = pytest.mark.usefixtures("_use_real_commands")
S1 = "11111111-1111-4111-8111-111111111111"
S2 = "22222222-2222-4222-8222-222222222222"
S3 = "33333333-3333-4333-8333-333333333333"
SUMMARY = "ACTION_SUMMARY: Apply cloud edit"
PREFIX = ["/bin/other codex", "exec", "--cloud", "--json"]


@dataclass
class ProviderCall:
    command: list[str]
    prompt: str
    environment: dict[str, str]
    binding: LocalWorkspaceBinding
    turn_id: str
    head: str
    index: bytes


@dataclass
class ProviderTransport:
    responses: list[CommandResult] = field(default_factory=list)
    calls: list[ProviderCall] = field(default_factory=list)
    observe_stdout: bool = True


def _reply(session_id: str, answer: str) -> CommandResult:
    # A completed Cloud turn can recover its answer without turn.started.
    return _result({"type": "thread.started", "thread_id": session_id}, _message(answer), DONE)


@pytest.fixture
def transport(monkeypatch):
    state = ProviderTransport()
    original = CommandExecutor.run_command

    def run(command, *args, **kwargs):
        if list(command[:4]) != PREFIX:
            return original(command, *args, **kwargs)
        boundary = get_current_local_execution_boundary()
        assert boundary is not None
        binding = boundary.binding
        state.calls.append(
            ProviderCall(
                command=list(command),
                prompt=kwargs["stdin_text"],
                environment=kwargs["env_overrides"],
                binding=binding,
                turn_id=boundary.turn_id,
                head=_git(binding.workspace, "rev-parse", "HEAD").strip(),
                index=(binding.workspace / ".git" / "index").read_bytes(),
            )
        )
        assert state.responses, "An unexpected provider submission reached the transport"
        result = state.responses.pop(0)
        if state.observe_stdout:
            kwargs["stdout_observer"](result.stdout.encode("utf-8"))
        if result.direct_process_complete:
            boundary.record_direct_process_completion(binding.invocation_id)
        boundary.record_violation_observation(binding.invocation_id)
        return result

    monkeypatch.setattr(CommandExecutor, "run_command", staticmethod(run))
    return state


@pytest.fixture
def manager(client, repo, monkeypatch):  # noqa: F811
    write_target_test_script(repo)
    monkeypatch.delenv("AUTO_CODER_DEFER_LOCAL_TESTS", raising=False)
    fallback = CodexExecCloudClient("hosted")
    instance = BackendManager(
        default_backend="hosted",
        default_client=client,
        factories={"hosted": lambda: client, "fallback": lambda: fallback},
        order=["hosted", "fallback"],
        automatic_session_resume=True,
    )
    token = bind_command_execution_cwd(str(repo))
    try:
        yield instance
    finally:
        instance.close()
        reset_command_execution_cwd(token)


@pytest.fixture
def cumulative_responses(repo, tmp_path):  # noqa: F811
    cloud = tmp_path / "cloud-output"
    _git(tmp_path, "clone", "--no-hardlinks", str(repo), str(cloud))
    base = _git(repo, "rev-parse", "HEAD").strip()
    (cloud / "tracked").write_text("first\n")
    (cloud / "new file").write_bytes(b"\x00first\xff")
    _git(cloud, "add", "tracked", "new file")
    first = _response(base, _git(cloud, "diff", "--cached", "--binary", base))
    (cloud / "tracked").write_text("second\n")
    (cloud / "new file").write_bytes(b"\x00second\xff")
    (cloud / "second file").write_text("second turn addition\n")
    _git(cloud, "add", "tracked", "new file", "second file")
    second = _response(base, _git(cloud, "diff", "--cached", "--binary", base))
    return first, second


def test_noedit_then_edits_preserve_retained_root_and_cumulative_result(manager, client, repo, transport, cumulative_responses):  # noqa: F811
    first, second = cumulative_responses
    head = _git(repo, "rev-parse", "HEAD").strip()
    index = (repo / ".git" / "index").read_bytes()
    transport.responses.extend([_reply(S1, "initial read"), _reply(S1, first), _reply(S1, "read after edit"), _reply(S1, second)])

    assert manager._run_llm_cli("Read the base revision", is_noedit=True) == "initial read"
    original = manager._retained_local_sessions[S1].binding
    assert (repo / "tracked").read_text() == "before\n"

    assert manager.authorize_retained_local_session_reuse(S1).allowed
    assert manager.continue_session(S1, "Make the first edit") == SUMMARY
    assert (repo / "tracked").read_text() == "first\n"
    assert (repo / "new file").read_bytes() == b"\x00first\xff"
    assert "If HEAD differs, use an isolated copy of that commit" in transport.calls[1].prompt

    assert manager.authorize_retained_local_session_reuse(S1).allowed
    assert manager.continue_session(S1, "Read the accepted result", is_noedit=True) == "read after edit"
    assert (repo / "tracked").read_text() == "first\n"
    assert (repo / "new file").read_bytes() == b"\x00first\xff"
    assert "read-only request" in transport.calls[2].prompt
    assert "<<<PATCH>>>" not in transport.calls[2].prompt

    assert manager.authorize_retained_local_session_reuse(S1).allowed
    assert manager.continue_session(S1, "Update the previous addition") == SUMMARY
    current = manager._retained_local_sessions[S1].binding
    assert manager.get_last_session_id() == client.get_last_session_id() == S1
    assert manager._last_continue_session_resumed is True
    assert current.invocation_id == original.invocation_id
    assert current.workspace == original.workspace
    assert len({call.turn_id for call in transport.calls}) == 4
    assert all(call.binding.invocation_id == original.invocation_id for call in transport.calls)
    assert all(call.binding.workspace == original.workspace for call in transport.calls)
    assert "complete cumulative Git" in transport.calls[3].prompt
    for call in transport.calls[1:]:
        assert call.command == PREFIX + ["resume", S1, "-"]
        assert call.environment == {}
        assert head in call.prompt
    assert transport.calls[0].command == PREFIX + ["--env", "asenvcfg_example", "--model", "example", "-"]
    for root in (repo, current.workspace):
        assert (root / "tracked").read_text() == "second\n"
        assert (root / "new file").read_bytes() == b"\x00second\xff"
        assert (root / "second file").read_text() == "second turn addition\n"
        assert _git(root, "rev-parse", "HEAD").strip() == head
    assert (repo / ".git" / "index").read_bytes() == index
    assert (current.workspace / ".git" / "index").read_bytes() == transport.calls[0].index
    assert all(call.head == head and call.index == transport.calls[0].index for call in transport.calls)
    assert transport.responses == []


def test_reserved_cloud_thread_survives_unrelated_fresh_thread(manager, client, repo, transport, cumulative_responses):  # noqa: F811
    first, second = cumulative_responses
    transport.responses.extend([_reply(S1, first), _reply(S2, "unrelated read"), _reply(S1, second), _reply(S3, "new read")])

    assert manager.run_prompt("Create S1") == SUMMARY
    original = manager._retained_local_sessions[S1].binding
    assert manager.authorize_retained_local_session_reuse(S1).allowed
    assert manager._run_llm_cli("Create unrelated S2", is_noedit=True) == "unrelated read"
    assert manager.get_last_session_id() == S2
    assert manager.has_retained_local_session(S1)
    assert transport.calls[1].binding.invocation_id != original.invocation_id
    assert "resume" not in transport.calls[1].command

    assert manager.continue_session(S1, "Continue exact S1") == SUMMARY
    assert manager.get_last_session_id() == S1
    assert transport.calls[2].command == PREFIX + ["resume", S1, "-"]
    assert transport.calls[2].binding.invocation_id == original.invocation_id
    assert transport.calls[2].binding.workspace == original.workspace
    assert (repo / "new file").read_bytes() == b"\x00second\xff"

    assert manager._run_llm_cli("Start a fresh task", is_noedit=True) == "new read"
    assert client.get_last_session_id() == S3
    assert manager._last_continue_session_resumed is False
    assert "resume" not in transport.calls[3].command
    assert not manager.has_retained_local_session(S1)
    assert not manager.has_retained_local_session(S2)
    assert not original.workspace.exists()
    assert len(transport.calls) == 4


@pytest.mark.parametrize("failure", ["wrong-thread", "nonzero"])
def test_manager_resume_failure_never_applies_patch_or_falls_back(manager, client, repo, transport, cumulative_responses, failure):  # noqa: F811
    first, second = cumulative_responses
    failed = _reply(S2, second) if failure == "wrong-thread" else CommandResult(False, "", "resume rejected", 1, direct_process_complete=True)
    transport.responses.extend([_reply(S1, first), failed])
    assert manager.run_prompt("First edit") == SUMMARY
    workspace = manager._retained_local_sessions[S1].binding.workspace
    caller_status = _git(repo, "status", "--porcelain")
    private_status = _git(workspace, "status", "--porcelain")
    assert manager.authorize_retained_local_session_reuse(S1).allowed

    with pytest.raises(RuntimeError, match="different thread" if failure == "wrong-thread" else "resume rejected"):
        manager.continue_session(S1, "Continue")
    assert len(transport.calls) == 2
    assert transport.calls[1].command == PREFIX + ["resume", S1, "-"]
    assert manager.get_current_backend_identity()[0] == "hosted"
    assert manager._last_continue_session_resumed is False
    assert client.get_last_session_id() is None
    for root in (repo, workspace):
        assert (root / "tracked").read_text() == "first\n"
        assert (root / "new file").read_bytes() == b"\x00first\xff"
        assert not (root / "second file").exists()
    assert _git(repo, "status", "--porcelain") == caller_status
    assert _git(workspace, "status", "--porcelain") == private_status


def test_manager_refuses_unknown_thread_without_provider_submission(manager, transport):
    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding"):
        manager.continue_session(S1, "Unknown thread")
    assert transport.calls == []
    assert manager._last_continue_session_resumed is False


def test_manager_requires_new_reuse_authority_for_every_cloud_turn(manager, transport):
    transport.responses.extend([_reply(S1, "first"), _reply(S1, "second")])
    assert manager._run_llm_cli("First read", is_noedit=True) == "first"
    with pytest.raises(LocalContinuationError, match="positive live-root reuse permission"):
        manager.continue_session(S1, "Unauthorized", is_noedit=True)
    assert len(transport.calls) == 1
    assert manager.authorize_retained_local_session_reuse(S1).allowed
    assert manager.continue_session(S1, "Authorized", is_noedit=True) == "second"
    with pytest.raises(LocalContinuationError, match="positive live-root reuse permission"):
        manager.continue_session(S1, "Reused permission", is_noedit=True)
    assert len(transport.calls) == 2


def test_changed_caller_checkpoint_refuses_resume_before_provider(manager, repo, transport, cumulative_responses):  # noqa: F811
    first, _ = cumulative_responses
    transport.responses.append(_reply(S1, first))
    assert manager.run_prompt("First edit") == SUMMARY
    workspace = manager._retained_local_sessions[S1].binding.workspace
    assert manager.authorize_retained_local_session_reuse(S1).allowed
    (repo / "tracked").write_text("new caller change\n")

    with pytest.raises(LocalContinuationError, match="checkpoint changed"):
        manager.continue_session(S1, "Stale continuation")
    assert len(transport.calls) == 1
    assert (repo / "tracked").read_text() == "new caller change\n"
    assert (workspace / "tracked").read_text() == "first\n"


def test_completed_stdout_without_observation_cannot_import_or_authorize_session(manager, client, repo, transport, cumulative_responses):  # noqa: F811
    first, _ = cumulative_responses
    transport.responses.append(_reply(S1, first))
    transport.observe_stdout = False
    head = _git(repo, "rev-parse", "HEAD").strip()
    index = (repo / ".git/index").read_bytes()
    status = _git(repo, "status", "--porcelain")

    with pytest.raises(RuntimeError, match="start evidence could not be validated or persisted.*No Cloud thread UUID observed; remote creation unknown"):
        manager._run_llm_cli("Import the completed edit")

    assert len(transport.calls) == 1
    assert client.get_cloud_start_receipt().status == "unobserved"
    assert client.get_cloud_start_receipt().thread_id is None
    assert client.get_last_session_id() is None
    assert manager.get_last_session_id() is None
    assert not client._sessions
    assert not manager._retained_local_sessions
    with pytest.raises(LocalContinuationError, match="no retained controller-owned binding exists for this session"):
        manager.authorize_retained_local_session_reuse(S1)
    assert (repo / "tracked").read_text() == "before\n"
    assert not (repo / "new file").exists()
    assert _git(repo, "status", "--porcelain") == status
    assert _git(repo, "rev-parse", "HEAD").strip() == head
    assert (repo / ".git/index").read_bytes() == index
