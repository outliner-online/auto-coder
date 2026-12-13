"""Synchronous Codex Cloud turns with controller-owned workspace handoff."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .codex_exec_cloud_edits import apply_cloud_edit
from .exceptions import LocalWriterSettlementError
from .git_info import parse_github_repo_from_url
from .llm_backend_config import get_llm_config
from .llm_client_base import LLMClientBase
from .local_session_continuation import LocalContinuationError
from .logger_config import get_logger
from .prompt_loader import render_prompt
from .security_utils import redact_string
from .utils import CommandExecutor, CommandResult
from .worktree_utils import LocalWorkspaceBinding, get_current_local_workspace

logger = get_logger(__name__)


@dataclass(frozen=True)
class CloudTurn:
    thread_id: str
    message: str


def _completed_turn(result: CommandResult) -> CloudTurn:
    """Read one exec JSONL stream. Commentary can precede the final agent item."""
    detail = redact_string(result.stderr.strip())[:1500]
    if result.direct_process_complete is False or (result.direct_process_complete is None and result.writer_settled is False):
        raise LocalWriterSettlementError(f"Codex Cloud CLI completion unconfirmed: {detail}")
    if not result.success or result.returncode != 0:
        if "unexpected argument '--cloud'" in detail:
            raise RuntimeError("codex-exec-cloud requires a Codex CLI supporting exec --cloud (0.175.0 or later)")
        raise RuntimeError(f"codex exec --cloud failed (exit {result.returncode}): {detail}")

    thread_id = ""
    message = ""
    started = completed = False
    for line in result.stdout.split("\n"):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Malformed Codex Cloud JSONL") from exc
        if not isinstance(event, dict) or not isinstance(event.get("type"), str) or completed:
            raise RuntimeError("Invalid Codex Cloud event stream")
        kind = event.get("type")
        if kind in ("turn.failed", "error"):
            raise RuntimeError(f"Codex Cloud reported {kind}")
        if kind == "thread.started":
            identity = event.get("thread_id")
            if thread_id or not isinstance(identity, str) or not identity.strip():
                raise RuntimeError("Invalid Codex Cloud thread identity")
            thread_id = identity.strip()
        elif not thread_id:
            raise RuntimeError("Missing Codex Cloud thread identity")
        elif kind == "turn.started":
            if started or message:
                raise RuntimeError("Unexpected second Codex Cloud turn")
            started = True
        elif kind == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                raise RuntimeError("Invalid Codex Cloud item")
            if item.get("type") == "agent_message":
                text = item.get("text")
                message = text.strip() if isinstance(text, str) else ""
        elif kind == "turn.completed":
            completed = True
    if not completed or not message:
        raise RuntimeError("Codex Cloud did not return a completed turn with a final agent message")
    return CloudTurn(thread_id, message)


def _project_environment(binding: LocalWorkspaceBinding) -> dict[str, str]:
    """Let the CLI discover the GitHub project without changing either remote."""
    # The manager's isolated clone has the caller's filesystem path as origin.
    # Limit the rewrite to that path and to Git processes inside this turn.
    git_env = {key: value for key, value in os.environ.items() if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"}}
    origin = subprocess.run(["git", "remote", "get-url", "origin"], cwd=binding.caller_root, env=git_env, capture_output=True, text=True, timeout=15)
    project = parse_github_repo_from_url(origin.stdout.strip()) if origin.returncode == 0 else None
    if not project or not re.fullmatch(r"[\w.-]+/[\w.-]+", project, re.ASCII) or any(part in {".", ".."} for part in project.split("/")):
        raise ValueError("codex-exec-cloud needs a GitHub origin or a configured Cloud environment_id")
    index = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    return {
        "GIT_CONFIG_COUNT": str(index + 1),
        f"GIT_CONFIG_KEY_{index}": f"url.https://github.com/{project}.insteadOf",
        f"GIT_CONFIG_VALUE_{index}": str(binding.caller_root),
    }


@dataclass(frozen=True)
class CloudSession:
    """Accepted remote state belonging to one controller-owned private root."""

    invocation_id: str
    workspace: Path
    base: str
    tree: str
    has_edit_result: bool = False


class CodexExecCloudClient(LLMClientBase):
    """Run fresh hosted turns or explicitly continue a retained Cloud thread."""

    supports_non_argv_prompt = True
    supports_supervised_local_turn = True
    supports_retained_local_continuation = True

    def __init__(self, backend_name: str = "codex-exec-cloud", use_noedit_options: bool = False) -> None:
        super().__init__()
        config = get_llm_config().get_backend_config(backend_name)
        self.config_backend = config
        self.use_noedit_options = use_noedit_options
        self.model_name = config.model if config else None
        self.environment_id = config.environment_id if config else None
        self.timeout = (config.timeout if config else None) or 1800
        self._sessions: dict[str, CloudSession] = {}

    def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
        self.clear_last_session_id()
        # Released roots cannot authorize reuse. Preserve other retained threads
        # across fresh calls, including ones with a pending lifecycle decision.
        self._sessions = {key: state for key, state in self._sessions.items() if state.workspace.is_dir()}
        return self._execute_turn(prompt, is_noedit=is_noedit)

    def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
        self.clear_last_session_id()
        state = self._sessions.get(session_id)
        binding = get_current_local_workspace()
        if state is None or binding is None:
            raise LocalContinuationError("Codex Cloud continuation requires its retained controller-owned workspace")
        if state.invocation_id != binding.invocation_id or state.workspace != binding.workspace or state.base != binding.initial_commit:
            raise LocalContinuationError("Codex Cloud session does not match the retained workspace")
        # A failed submission may already have changed the remote thread. Do
        # not reuse its last accepted tree or automatically submit another turn.
        del self._sessions[session_id]
        return self._execute_turn(prompt, is_noedit=is_noedit, session_id=session_id, state=state)

    def _execute_turn(self, prompt: str, *, is_noedit: bool, session_id: str | None = None, state: CloudSession | None = None) -> str:
        noedit = self.use_noedit_options or is_noedit
        binding = get_current_local_workspace()
        if not noedit and binding is None:
            raise RuntimeError("Codex Cloud edits require an isolated Auto-Coder Git workspace")
        config = self.config_backend
        if self.consume_extra_args() or (config and (config.options or config.options_for_noedit or config.options_for_resume or config.attempts != 1)):
            raise ValueError("codex-exec-cloud supports environment_id, model and timeout, not extra CLI options or multiple attempts")
        cmd = shlex.split(os.environ.get("AUTOCODER_CODEX_CLI") or "codex")
        cmd.extend(["exec", "--cloud", "--json"])
        overrides = {}
        if session_id is not None:
            cmd.extend(["resume", session_id])
        else:
            if self.environment_id:
                cmd.extend(["--env", self.environment_id])
            elif binding:
                overrides = _project_environment(binding)
            if self.model_name:
                cmd.extend(["--model", self.model_name])
        cmd.append("-")
        mode = "noedit" if noedit else "edit"
        base = state.base if state else binding.initial_commit if binding else ""
        continuing_result = session_id is not None and (noedit or (state is not None and state.has_edit_result))
        payload = render_prompt(
            f"codex_exec_cloud.{mode}_resume" if continuing_result else f"codex_exec_cloud.{mode}",
            include_header=False,
            task_prompt=prompt,
            base=base,
        )
        result = CommandExecutor.run_command(cmd, stdin_text=payload, stream_output=False, timeout=self.timeout, env_overrides=overrides)
        turn = _completed_turn(result)
        if session_id is not None and turn.thread_id != session_id:
            raise LocalContinuationError("Codex Cloud resumed a different thread")
        if session_id is None and turn.thread_id in self._sessions:
            raise LocalContinuationError("Fresh Codex Cloud thread collides with a retained session")
        answer = turn.message
        accepted_tree = state.tree if state else base
        has_edit_result = state.has_edit_result if state else False
        if not noedit:
            assert binding is not None
            edit = apply_cloud_edit(binding.workspace, base, turn.message, previous_tree=state.tree if state else None)
            answer, accepted_tree = edit.summary, edit.tree
            has_edit_result = has_edit_result or answer != "CANNOT_FIX"
        if binding is not None:
            self._sessions[turn.thread_id] = CloudSession(binding.invocation_id, binding.workspace, base, accepted_tree, has_edit_result)
        self._last_session_id = turn.thread_id
        logger.info("Completed codex exec --cloud {}thread {}", "resumed " if session_id else "", turn.thread_id)
        return answer

    def close(self) -> None:
        self._sessions.clear()
        self.clear_last_session_id()

    def get_last_session_id(self) -> str | None:
        return self._last_session_id

    def check_mcp_server_configured(self, server_name: str) -> bool:
        return False

    def add_mcp_server_config(self, server_name: str, command: str, args: list[str]) -> bool:
        return False
