"""Synchronous Codex Cloud turns with controller-owned workspace handoff."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .codex_exec_cloud_edits import apply_cloud_edit, is_cloud_review_no_edit
from .codex_exec_cloud_progress import CloudInvocationIdentity, CloudProgressStore, CloudStartObserver, CloudStartReceipt, cloud_disconnect, thread_uuid
from .codex_exec_cloud_push import CloudDelivery
from .exceptions import LocalWriterSettlementError, ProviderLaunchRefused
from .git_info import parse_github_repo_from_url
from .llm_backend_config import get_llm_config
from .llm_client_base import LLMClientBase
from .local_execution_boundary import get_current_local_execution_boundary
from .local_job_handoff import LocalJobKind
from .local_llm_observability import observe_verified_cloud_issue_thread
from .local_session_continuation import LocalContinuationError
from .logger_config import get_logger
from .muse_background_observation import current_muse_job_observation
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
    edit_transport: str = "patch"


class CodexExecCloudClient(LLMClientBase):
    """Run fresh hosted turns or explicitly continue a retained Cloud thread."""

    supports_non_argv_prompt = True
    supports_supervised_local_turn = True
    supports_retained_local_continuation = True

    def __init__(self, backend_name: str = "codex-exec-cloud", use_noedit_options: bool = False) -> None:
        super().__init__()
        config = get_llm_config().get_backend_config(backend_name)
        self.backend_name = backend_name
        self.config_backend = config
        self.use_noedit_options = use_noedit_options
        self.model_name = config.model if config else None
        self.environment_id = config.environment_id if config else None
        self.timeout = (config.timeout if config else None) or 1800
        self._sessions: dict[str, CloudSession] = {}
        self._progress: tuple[CloudProgressStore, str] | None = None

    def get_cloud_start_receipt(self) -> CloudStartReceipt | None:
        """Diagnostic evidence only; durable readers can reopen the same store."""
        return self._progress[0].read(self._progress[1]) if self._progress else None

    def _run_llm_cli(self, prompt: str, is_noedit: bool = False) -> str:
        self.clear_last_session_id()
        self._progress = None
        # Released roots cannot authorize reuse. Preserve other retained threads
        # across fresh calls, including ones with a pending lifecycle decision.
        self._sessions = {key: state for key, state in self._sessions.items() if state.workspace.is_dir()}
        return self._execute_turn(prompt, is_noedit=is_noedit)

    def continue_session(self, session_id: str, prompt: str, is_noedit: bool = False) -> str:
        self.clear_last_session_id()
        self._progress = None
        state = self._sessions.get(session_id)
        binding = get_current_local_workspace()
        if state is None or binding is None:
            raise LocalContinuationError("Codex Cloud continuation requires its retained controller-owned workspace")
        if state.invocation_id != binding.invocation_id or state.workspace != binding.workspace or state.base != binding.initial_commit:
            raise LocalContinuationError("Codex Cloud session does not match the retained workspace")
        if state.edit_transport == "push" and not (is_noedit or self.use_noedit_options):
            raise LocalContinuationError("Editable Cloud push resumes are unsupported")
        # A failed submission may already have changed the remote thread. Do
        # not reuse its last accepted tree or automatically submit another turn.
        del self._sessions[session_id]
        return self._execute_turn(prompt, is_noedit=is_noedit, session_id=session_id, state=state)

    def _execute_turn(self, prompt: str, *, is_noedit: bool, session_id: str | None = None, state: CloudSession | None = None) -> str:
        self._progress = None
        noedit = self.use_noedit_options or is_noedit
        binding = get_current_local_workspace()
        if not noedit and binding is None:
            raise RuntimeError("Codex Cloud edits require an isolated Auto-Coder Git workspace")
        config = self.config_backend
        if self.consume_extra_args() or (config and not config.supports_cloud_exec_options()):
            raise ValueError("codex-exec-cloud supports environment_id, model and timeout, not extra CLI options or multiple attempts")
        managed = current_muse_job_observation()
        transport = state.edit_transport if state else managed.job.cloud_edit_transport if managed else "patch"
        if not noedit and transport not in {"patch", "push"}:
            raise RuntimeError("Unknown Cloud edit transport")
        if not noedit and transport == "push":
            if not managed or managed.job.kind not in {LocalJobKind.ISSUE_IMPLEMENTATION, LocalJobKind.PR_REVIEW_CORRECTION, LocalJobKind.PR_CI_FAILURE}:
                raise RuntimeError("Cloud push requires an admitted editable job")
            job = managed.job
            if not config or self.backend_name != job.backend_name or config.environment_repository != job.repository or not isinstance(self.environment_id, str) or not self.environment_id.strip() or self.environment_id != self.environment_id.strip():
                raise ValueError("Managed Cloud push requires an explicit repository-specific environment_id")
            scoped = get_llm_config(repo_name=job.repository)
            selected = scoped.get_backend_config(job.backend_name)
            if not selected or not selected.enabled or selected.environment_repository != job.repository or selected.environment_id != self.environment_id or scoped.resolve_backend_type(job.backend_name) != "codex-exec-cloud":
                raise ValueError("Managed Cloud push lost its repository-specific environment_id or backend binding")
        from .cloud_pr_followup import claim_correction, confirm_correction, correction_origin

        correction = correction_origin(managed.job) if managed else ""
        ci_correction = bool(correction and managed and managed.job.kind == LocalJobKind.PR_CI_FAILURE)
        if correction:
            if noedit or session_id or transport != "push" or managed is None or managed.job.cloud_predecessor:
                raise LocalContinuationError("Cloud PR correction requires its admitted push")
            session_id = correction.split(":", 2)[1]
        origin = None
        if managed and managed.job.cloud_predecessor:
            from .cloud_issue_followup import claim_send, confirm_turn, original_thread, stopped_job

            job = managed.job
            if noedit or session_id or transport != "push" or job.kind != LocalJobKind.ISSUE_IMPLEMENTATION:
                raise LocalContinuationError("Cloud follow-up requires a distinct managed Issue push")
            old = stopped_job(managed.store, job.repository, job.target_number, job.cloud_predecessor, job)
            origin = original_thread(managed.store, old)
            session_id = origin.thread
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
        review_delivery = not noedit and managed is not None and managed.job.kind is LocalJobKind.PR_REVIEW_CORRECTION
        continuing_result = session_id is not None and (noedit or (state is not None and state.has_edit_result))
        boundary = get_current_local_execution_boundary()
        store = CloudProgressStore.for_job_store(managed.store) if managed else CloudProgressStore()
        identity = CloudInvocationIdentity(
            execution_id=boundary.turn_id if boundary else uuid4().hex,
            invocation_id=binding.invocation_id if binding else uuid4().hex,
            workspace=str(binding.workspace) if binding else "",
            job_id=managed.job.job_id if managed else "",
            repository=managed.job.repository if managed else "",
            target_number=managed.job.target_number if managed else 0,
            execution_incarnation=managed.job.execution_incarnation if managed else "",
            executor_token=managed.executor_token if managed else "",
            requested_thread=session_id or "",
        )
        delivery = None
        if not noedit and transport == "push":
            assert binding is not None and managed is not None
            delivery = CloudDelivery.prepare(managed, binding, identity.execution_id)
            fresh_issue = session_id is None and managed.job.kind == LocalJobKind.ISSUE_IMPLEMENTATION
            source_ref = shlex.quote(delivery.source)
            checkout_setup = render_prompt(
                "codex_exec_cloud.initial_checkout_setup" if fresh_issue else "codex_exec_cloud.scratch_setup",
                include_header=False,
                base=base,
                repository=identity.repository,
                source_ref=source_ref,
            )
            payload = render_prompt(
                "codex_exec_cloud.push",
                include_header=False,
                checkout_setup=checkout_setup,
                checkout_kind="Cloud" if fresh_issue else "scratch",
                task_prompt=prompt,
                base=base,
                repository=identity.repository,
                source_ref=source_ref,
                ref=delivery.ref,
                review_delivery=review_delivery,
            )
        else:
            payload = render_prompt(
                f"codex_exec_cloud.{mode}_resume" if continuing_result else f"codex_exec_cloud.{mode}",
                include_header=False,
                task_prompt=prompt,
                base=base,
                review_delivery=review_delivery,
            )
            payload += f"\n\n[auto-coder-invocation:{uuid4().hex}]"
        if origin:
            assert delivery and managed
            if prompt != managed.job.invocation_input or os.environ.get("AUTO_CODER_DEFER_LOCAL_TESTS") == "1":
                raise LocalContinuationError("Cloud follow-up requires the admitted prompt and local checks")
            history = origin.history()
            if not managed.authorize_entry or not managed.authorize_entry(managed.job):
                raise LocalContinuationError("Cloud follow-up lost Issue authority")
            origin.check_source(delivery.binding.caller_root)
            delivery.verify()
            payload = render_prompt("codex_exec_cloud.operation", include_header=False, payload=payload, execution=identity.execution_id, pending=managed.job.cloud_hosted_check or "none")
            claim_send(store, identity, payload, delivery.ref, history)
        if correction:
            assert delivery and managed
            if ci_correction:
                from .operator_followup import ci_followup_input

                captured = json.loads(json.loads(managed.job.invocation_input)["invocation_input"])
                payload += "\n\n" + render_prompt(
                    "codex_exec_cloud.ci_correction",
                    include_header=False,
                    pr_url=f"https://github.com/{identity.repository}/pull/{identity.target_number}",
                    tested=captured["ci_tested_sha"],
                    urls="\n".join(captured["failed_ci_urls"]),
                    base=base,
                )
                followup = ci_followup_input(managed.job)
                if followup:
                    payload += "\n\n" + render_prompt("codex_exec_cloud.ci_followup", include_header=False, instruction=followup[1])
            history = claim_correction(delivery, identity, payload)
        observer = CloudStartObserver(store, identity, allow_recovery=delivery is None or bool(correction))
        self._progress = store, identity.execution_id
        result = CommandExecutor.run_command(cmd, stdin_text=payload, stream_output=False, timeout=self.timeout, env_overrides=overrides, stdout_observer=observer)
        try:
            receipt = self.get_cloud_start_receipt()
        except (OSError, sqlite3.Error):
            receipt = None
        if receipt is None or observer.error:
            receipt = CloudStartReceipt(identity, status="unavailable")
        logger.info("Codex Cloud start observation for execution {}: {}", identity.execution_id, receipt.conclusion())
        thread = thread_uuid(receipt.thread_id)
        if (
            not noedit
            and result.stdout_complete is True
            and (result.direct_process_complete is True or result.writer_settled is True)
            and observer.seen
            and not (observer.invalid or observer.error or observer.buffer.strip())
            and receipt.identity == identity
            and receipt.status == "observed"
            and thread
            and (thread == session_id if session_id is not None else thread not in self._sessions)
        ):
            observe_verified_cloud_issue_thread(store, receipt)
        # A wrapper exit or missing thread cannot establish non-delivery.
        # Use only consistent prelaunch facts for this exact managed Issue turn.
        observation = result.process_observation
        if (
            managed
            and managed.job.kind == LocalJobKind.ISSUE_IMPLEMENTATION
            and not managed.job.upstream_attempt.isdigit()
            and not session_id
            and observation is not None
            and observation.started is False
            and observation.completed is False
            and observation.outcome == "not_started"
            and observation.returncode is None
            and result.returncode == -1
            and not result.success
            and not result.direct_process_complete
            and not result.stdout
            and receipt.identity == identity
            and receipt.status == "unobserved"
            and not receipt.thread_id
            and not observer.buffer
        ):
            raise ProviderLaunchRefused("Supervised Cloud executable did not start")
        if origin and not result.success and result.direct_process_complete is True and "Cloud stream ended" in result.stderr and receipt.identity == identity and receipt.status == "observed" and receipt.thread_id == session_id and not observer.error and not observer.invalid:
            assert managed
            confirm_turn(store, identity, history, payload, None, managed.job.cloud_hosted_check or "none")
        try:
            thread = thread_uuid(receipt.thread_id)
            message = None
            recovered_correction = False
            process = result.process_observation
            if (
                observer.allow_recovery
                # Review recovery seals the answer against the failed invocation
                # artifact. Only the ordinary pass has that durable evidence.
                and (not correction or ci_correction)
                and not result.success
                and result.returncode == 1
                and (result.direct_process_complete is True or (result.direct_process_complete is None and result.writer_settled is True))
                and (process is None or (process.outcome == "completed" and process.started is True and process.completed is True and process.returncode == 1))
                and (boundary is None or boundary.evidence().failure is None)
                and (observer.settled_disconnect if boundary else cloud_disconnect(result.stderr))
                and thread
                and (thread == session_id if session_id is not None else thread not in self._sessions)
                and observer.seen
                and not (observer.invalid or observer.error or observer.buffer.strip())
                and receipt.identity == identity
                and receipt.status == "observed"
            ):
                try:
                    from .codex_exec_cloud_history import recover

                    if store.read(identity.execution_id, owner=identity) == receipt:
                        if correction:
                            from .cloud_pr_followup import PendingCorrection, recover_correction

                            assert managed
                            pending = PendingCorrection(identity.job_id, identity.execution_id, correction.split(":", 2)[2], thread, json.dumps(history), hashlib.sha256(payload.encode()).hexdigest())
                            recovered: str | None = recover_correction(managed, identity, pending)
                            recovered_correction = True
                        else:
                            recovered = recover(thread, payload, session_id is not None)
                        if recovered and store.read(identity.execution_id, owner=identity) == receipt:
                            message = recovered
                except Exception:
                    # Keep the CLI failure. Never expose auth or RPC diagnostics.
                    pass
            turn = CloudTurn(thread, message) if thread and message else _completed_turn(result)
            if session_id is not None and turn.thread_id != session_id:
                raise LocalContinuationError("Codex Cloud resumed a different thread")
            if observer.error or observer.invalid or receipt.identity != identity or receipt.status != "observed" or receipt.thread_id != turn.thread_id:
                raise RuntimeError("Codex Cloud start evidence could not be validated or persisted")
        except RuntimeError as exc:
            exc.args = (f"{exc}; {receipt.conclusion()}",)
            raise
        if session_id is None and turn.thread_id in self._sessions:
            raise LocalContinuationError("Fresh Codex Cloud thread collides with a retained session")
        if origin:
            assert managed
            confirm_turn(store, identity, history, payload, turn.message, managed.job.cloud_hosted_check or "none")
        if correction:
            if not recovered_correction:
                confirm_correction(store, identity, history, payload, turn.message, ci=ci_correction, review_base=base if review_delivery else "")
            if ci_correction and turn.message == "NO_CHANGE":
                assert delivery
                delivery.verify()
                return turn.message
        answer = turn.message
        accepted_tree = state.tree if state else base
        has_edit_result = state.has_edit_result if state else False
        if not noedit:
            assert binding is not None
            pushed = None
            if delivery:
                if review_delivery and is_cloud_review_no_edit(base, turn.message):
                    delivery.verify()
                elif turn.message != "CANNOT_FIX":
                    pushed = delivery.fetch(turn.message)
                if store.read(identity.execution_id, owner=identity) != receipt:
                    raise RuntimeError("Cloud delivery lost its start receipt")
            edit = apply_cloud_edit(binding.workspace, base, turn.message, previous_tree=state.tree if state else None, pushed=pushed, allow_empty=review_delivery and pushed is None)
            answer, accepted_tree = edit.summary, edit.tree
            has_edit_result = has_edit_result or answer != "CANNOT_FIX"
        if binding is not None:
            self._sessions[turn.thread_id] = CloudSession(binding.invocation_id, binding.workspace, base, accepted_tree, has_edit_result, transport)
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
