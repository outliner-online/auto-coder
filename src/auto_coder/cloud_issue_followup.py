"""Explicit, single-use continuation of a settled managed Cloud Issue."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .codex_exec_cloud_progress import CloudInvocationIdentity, CloudProgressStore, thread_uuid
from .codex_exec_cloud_push import CloudDelivery, _git, _origin, staging_ref
from .implementation_slots import ImplementationSlotRepository
from .issue_dispatch import IssueAttemptIdentity, IssueDispatchGuard
from .local_job_handoff import InvocationOutcome, LocalJobRecord, LocalJobState, LocalJobStore
from .managed_implementation_handoff import current_job_contract
from .prompt_loader import render_prompt

if TYPE_CHECKING:
    from .cloud_followup_history import NativeTurn
    from .issue_local_job import IssueJobGitHubPort


@dataclass(frozen=True)
class CloudFollowup:
    job_id: str
    instruction: str = field(repr=False)
    hosted_check: str | None = None

    def __post_init__(self) -> None:
        if not re.fullmatch("[0-9a-f]{64}", self.job_id) or not self.instruction.strip() or "\0" in self.instruction:
            raise ValueError("Supply an exact stopped job ID and nonempty follow-up")
        if self.hosted_check is not None and (not re.fullmatch(r"[.]github/workflows/[A-Za-z0-9_-]+[.]ya?ml::[^:\s][^:]*", self.hosted_check) or self.hosted_check != self.hosted_check.strip() or not self.hosted_check.isprintable() or len(self.hosted_check) > 180):
            raise ValueError("Name one hosted check as .github/workflows/file.yml::Exact job name")

    @property
    def request_id(self) -> str:
        return "cloud-followup-" + self.job_id

    def render(self, prompt: str) -> str:
        hosted = render_prompt("codex_exec_cloud.hosted_pending", include_header=False, check=self.hosted_check) if self.hosted_check else ""
        return render_prompt("codex_exec_cloud.followup", include_header=False, task=prompt, instruction=self.instruction, hosted=hosted)

    def stopped(self, store: LocalJobStore, repository: str, number: int) -> LocalJobRecord:
        return stopped_job(store, repository, number, self.job_id)

    def preflight(self, store: LocalJobStore, slots: ImplementationSlotRepository, github: IssueJobGitHubPort, repository: str, number: int) -> None:
        old = self.stopped(store, repository, number)
        if not slots.matches_retained_issue(old):
            raise ValueError("Missing or competing lifetime reservation for the stopped Cloud Issue")
        from .llm_backend_config import get_llm_config

        config = get_llm_config(repo_name=repository)
        backend = config.get_backend_config(old.backend_name)
        if not backend or not backend.enabled or config.resolve_backend_type(old.backend_name) != "codex-exec-cloud" or not backend.environment_id or backend.environment_repository != repository:
            raise ValueError("Cloud follow-up lost repository-specific environment binding")
        check_attempt(github, old)
        current_job_contract(github, old)
        origin = original_thread(store, old)
        origin.check_source(Path.cwd())
        origin.history()


def check_attempt(github: IssueJobGitHubPort, old: LocalJobRecord) -> None:
    from .attempt_manager import current_attempt_from_comments

    if old.upstream_attempt.isdigit():
        comments = github.get_issue_comments_strict(old.repository, old.target_number)
        if str(current_attempt_from_comments(comments)) != old.upstream_attempt:
            raise ValueError("Stopped Cloud Issue attempt is stale")


def stopped_job(store: LocalJobStore, repository: str, number: int, job_id: str, successor: LocalJobRecord | None = None) -> LocalJobRecord:
    jobs = [entry.job for entry in store.issue_job_evidence(repository, number) if entry.job != successor]
    if not jobs or jobs[-1].job_id != job_id or any(job.state != LocalJobState.SETTLED for job in jobs):
        raise ValueError("Select the latest settled Issue job without competing work or an existing successor")
    old = jobs[-1]
    artifact = store.get_result_artifact(old.result_reference)
    if (
        old.invocation_outcome != InvocationOutcome.CANNOT_FIX
        or old.cloud_edit_transport != "push"
        or old.cloud_predecessor
        or not old.provider_entered
        or not old.invocation_input.strip()
        or hashlib.sha256(old.invocation_input.encode()).hexdigest() != old.input_identity
        or not old.runner_owner
        or not old.execution_incarnation
        or not old.owner_generation
        or not old.owner_incarnation
        or not old.implementation_execution_id
        or not old.adopted_specification_id
        or not old.specification_pair_identity
        or not re.fullmatch("[a-f0-9]{40}", old.source_commit)
        or old.source_ref != "refs/remotes/origin/" + old.implementation_target_branch
        or not artifact
        or (artifact.job_id, artifact.execution_incarnation, artifact.outcome, artifact.output) != (job_id, old.execution_incarnation, InvocationOutcome.CANNOT_FIX, "CANNOT_FIX")
    ):
        raise ValueError("Missing exact stopped Cloud push ownership or CANNOT_FIX artifact")
    owner, repo = repository.split("/", 1)
    authority = IssueDispatchGuard().inspect_local_job_authority(IssueAttemptIdentity(owner, repo, number, old.upstream_attempt))
    if not authority or authority.admitted or (authority.claim_incarnation, authority.backend_name, authority.provider) != (old.upstream_incarnation, old.backend_name, "codex-exec-cloud"):
        raise ValueError("Stopped Cloud dispatch ownership cannot be verified")
    if successor:
        if (
            hashlib.sha256(successor.invocation_input.encode()).hexdigest() != successor.input_identity
            or not successor.implementation_execution_id
            or old.implementation_execution_id == successor.implementation_execution_id
            or any(
                getattr(old, key) != getattr(successor, key)
                for key in ("repository", "target_number", "backend_name", "source_commit", "source_ref", "publication_remote", "implementation_target_branch", "specification_pair_identity", "adopted_specification_id", "owner_generation", "cloud_edit_transport")
            )
        ):
            raise ValueError("Cloud follow-up source, contract or execution changed")
    return old


@dataclass(frozen=True)
class OriginalThread:
    thread: str
    job: LocalJobRecord
    ref: str

    def check_source(self, root: Path) -> None:
        remote = _origin(root, self.job.repository)
        source = "refs/heads/" + self.job.implementation_target_branch
        if remote != self.job.publication_remote or _git(root, "ls-remote", "--refs", remote, source, self.ref, "refs/heads/" + self.job.work_branch) != f"{self.job.source_commit}\t{source}":
            raise ValueError("Cloud source moved or original staging/work branch exists")

    def history(self) -> tuple[str, ...]:
        from .cloud_followup_history import read_history

        ids, _, original = read_history(self.thread)
        if original.answer != "CANNOT_FIX" or not all(value in original.request for value in (self.ref, self.job.repository, self.job.source_commit, self.job.invocation_input)):
            raise RuntimeError("Cannot verify original Cloud staging request and refusal")
        return ids


def original_thread(store: LocalJobStore, old: LocalJobRecord) -> OriginalThread:
    with sqlite3.connect(store.path) as db:
        db.execute("BEGIN")
        return _original_thread(db, old)


def check_history(database: Path, repository: str, number: int, job_id: str) -> tuple[str, tuple[str, ...]]:
    """Read-only operator probe, including before the follow-up schema upgrade."""
    with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        cursor = db.cursor()
        cursor.row_factory = sqlite3.Row
        row = cursor.execute(
            """SELECT j.*, '' AS cloud_predecessor, '' AS cloud_hosted_check FROM local_jobs j
            WHERE job_id=? AND repository=? AND target_number=? AND kind='issue_implementation'
            AND state='settled' AND invocation_outcome='cannot_fix' AND cloud_edit_transport='push'""",
            (job_id, repository, number),
        ).fetchone()
        if not row:
            raise ValueError("Missing stopped Cloud Issue job")
        old = LocalJobStore._record(row)
        if old.cloud_predecessor or not old.invocation_input or hashlib.sha256(old.invocation_input.encode()).hexdigest() != old.input_identity:
            raise ValueError("Invalid original Cloud request")
        origin = _original_thread(db, old)
    return origin.thread, origin.history()


def _original_thread(db: sqlite3.Connection, old: LocalJobRecord) -> OriginalThread:
    rows = db.execute("SELECT execution_id,thread_id,repository,target_number,execution_incarnation,executor_token,requested_thread,status FROM codex_cloud_starts WHERE job_id=?", (old.job_id,)).fetchall()
    if len(rows) != 1 or rows[0][2:] != (old.repository, old.target_number, old.execution_incarnation, old.runner_owner, "", "observed"):
        raise RuntimeError("Missing or ambiguous original Cloud start")
    execution, thread = rows[0][:2]
    if not execution or not thread_uuid(thread) or db.execute("SELECT COUNT(*) FROM codex_cloud_starts WHERE thread_id=? OR requested_thread=?", (thread, thread)).fetchone() != (1,):
        raise RuntimeError("Cloud thread is invalid, shared or already resumed")
    return OriginalThread(thread, old, staging_ref(old, execution))


def claim_send(store: CloudProgressStore, identity: CloudInvocationIdentity, payload: str, ref: str, history: tuple[str, ...]) -> None:
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store._fence(db, identity)
        if db.execute("SELECT 1 FROM codex_cloud_starts WHERE job_id=? OR requested_thread=?", (identity.job_id, identity.requested_thread)).fetchone():
            raise RuntimeError("Cloud follow-up already started; reconcile without resending")
        db.execute("""CREATE TABLE IF NOT EXISTS cloud_issue_sends(
            job_id TEXT PRIMARY KEY, execution_id TEXT UNIQUE NOT NULL, thread_id TEXT UNIQUE NOT NULL,
            request_sha256 TEXT NOT NULL, staging_ref TEXT NOT NULL, prior_turns TEXT NOT NULL, native_turn TEXT, readback_commit TEXT)""")
        try:
            db.execute("INSERT INTO cloud_issue_sends VALUES (?,?,?,?,?,?,NULL,NULL)", (identity.job_id, identity.execution_id, identity.requested_thread, hashlib.sha256(payload.encode()).hexdigest(), ref, json.dumps(history)))
        except sqlite3.IntegrityError as exc:
            raise RuntimeError("Cloud follow-up already claimed; reconcile without resending") from exc


def _marked_check(command: str, execution: str) -> bool:
    try:
        words = shlex.split(command, comments=True)
        if len(words) == 3 and Path(words[0]).name in ("bash", "sh", "zsh") and words[1] in ("-c", "-lc"):
            command = words[2]
            words = shlex.split(command, comments=True)
    except ValueError:
        return False
    if not words or words[0] != f"AUTO_CODER_LOCAL_CHECK={execution}" or any(token in command for token in (";", "|", "&", "\n", "`", "$(")):
        return False

    # A shell can exit zero with only assignments, comments or redirections.
    # Require a literal executable after any additional environment settings.
    for index, word in enumerate(words[1:], 1):
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", word):
            continue
        if not re.fullmatch(r"[A-Za-z0-9_./+@-]+", word):
            return False
        name = Path(word).name
        if name in {"true", "echo", "printf", "exit"}:
            return False
        if name in {"bash", "sh", "zsh", "dash"}:
            # Accept script invocations, not a second layer of shell code.
            return len(words) > index + 1 and not words[index + 1].startswith("-")
        return True
    return False


def check_delivery(turn: NativeTurn, execution: str, pending: str) -> tuple[bool, str]:
    """Use the same native command and hosted obligation checks on later readback."""
    passed = not turn.refused and any(_marked_check(command, execution) for command in turn.passed_commands)
    return passed, f" [local checks passed | hosted pending: {pending}]"


def confirm_turn(store: CloudProgressStore, identity: CloudInvocationIdentity, before: tuple[str, ...], payload: str, answer: str | None, pending: str) -> None:
    from .cloud_followup_history import read_history

    _, key, turn = read_history(identity.requested_thread, before=before, expected=payload)
    passed, suffix = check_delivery(turn, identity.execution_id, pending)
    readback_commit = None
    if answer is None:
        # Audit only. A lost stream cannot authorize a fetch or publication.
        if not passed or not turn.answer.endswith(suffix):
            raise RuntimeError("Unproven native result after Cloud disconnect. Do not resend.")
        readback_commit, _ = CloudDelivery.parse_receipt(turn.answer)
    elif turn.answer != answer:
        raise RuntimeError("Native turn disagrees with the CLI answer. Do not resend.")
    with store._connect() as db:
        db.execute("BEGIN IMMEDIATE")
        store._fence(db, identity)
        if (
            db.execute(
                "UPDATE cloud_issue_sends SET native_turn=?,readback_commit=? WHERE job_id=? AND execution_id=? AND thread_id=? AND request_sha256=? AND prior_turns=? AND native_turn IS NULL",
                (key, readback_commit, identity.job_id, identity.execution_id, identity.requested_thread, hashlib.sha256(payload.encode()).hexdigest(), json.dumps(before)),
            ).rowcount
            != 1
        ):
            raise RuntimeError("Cloud follow-up lost its dispatch intent")
    if answer is None:
        raise RuntimeError("Matched native delivery after Cloud disconnect. Readback only, publication blocked. Do not resend.")
    if answer != "CANNOT_FIX":
        if not passed:
            raise RuntimeError("Cloud follow-up lacks a successful native local check or contains a denied operation")
        if not answer.endswith(suffix):
            raise RuntimeError("Cloud follow-up lacks local check confirmation or exact hosted pending evidence")
