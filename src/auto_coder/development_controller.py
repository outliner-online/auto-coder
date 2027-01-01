"""Single-request Linux socket activation for the development controller."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sqlite3
import struct
import sys
import tempfile
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .local_job_handoff import LocalJobRecord, LocalJobStore

_SOCKET = "controller.sock"
_HEAD = r"[0-9a-f]{40}"
_NUMBER = r"[1-9][0-9]{0,18}"
_REQUEST = re.compile(rf"(inspect|submit|retry-pr|review-pr) ({_NUMBER})(?: ({_HEAD}))?\n")
_SUCCESS = {"inspect": "inspected", "submit": "success", "retry-pr": "published", "review-pr": "success", "ready": "ready"}
_PEER = struct.Struct("iII")


def _identifier(value: object, pattern: str) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(pattern, value) else None


def _number(value: object) -> int | None:
    if type(value) is int and value > 0:
        return value
    return int(value) if isinstance(value, str) and re.fullmatch(_NUMBER, value) else None


def _ready() -> str:
    """Connect to the exposed broker without sending a protocol frame."""
    from .opensandbox_issue import OpenSandboxIssueError, _Broker

    if os.geteuid() == 0:
        return "unavailable"
    try:
        broker = _Broker.configured()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(broker.path)
            broker.require_peer(client)
    except (OSError, OpenSandboxIssueError):
        return "unavailable"
    return "ready"


def _read(path: Path, query: str, *parameters: str | int) -> list[sqlite3.Row]:
    # Store constructors can migrate schema. Keep WAL visibility without creating
    # a missing database or treating a live controller store as immutable.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute(query, parameters).fetchall()


def _inspect(repo: str, issue: int) -> dict[str, object]:
    from .issue_dispatch import default_issue_dispatch_db_path
    from .local_job_handoff import InvocationOutcome, LocalJobState, default_local_job_db_path
    from .opensandbox_issue import OPENSANDBOX_PROVIDER

    result: dict[str, object] = {}
    try:
        rows = _read(
            Path.home() / ".auto-coder" / "specification_work.sqlite3",
            """SELECT w.generation, w.adoption, w.hold IS NOT NULL AS held,
                      a.pr AS specification_pr, a.result_sha
               FROM work w LEFT JOIN adoptions a
                 ON a.repo=w.repo AND a.issue=w.issue AND a.adoption=w.adoption
               WHERE w.repo=? AND w.issue=?""",
            repo.casefold(),
            issue,
        )
        result["work"] = None
        if rows:
            row = rows[0]
            result["work"] = dict(generation=row["generation"] if type(row["generation"]) is int else None, adoption=_identifier(row["adoption"], r"[0-9a-f]{32}"), held=bool(row["held"]), specification_pr=_number(row["specification_pr"]), result_sha=_identifier(row["result_sha"], _HEAD))
    except sqlite3.Error:
        result["work"] = "unavailable"
    try:
        rows = _read(
            default_local_job_db_path(),
            """SELECT j.job_id, j.execution_incarnation, j.upstream_attempt AS attempt, j.upstream_incarnation, j.backend_name AS backend,
                      j.state, j.invocation_outcome, p.evidence AS pushed_head,
                      a.evidence AS pr, d.state AS pr_dispatch
               FROM local_jobs j
               LEFT JOIN local_job_effects p ON p.job_id=j.job_id
                 AND p.execution_incarnation=j.execution_incarnation AND p.name='push' AND p.state='completed'
               LEFT JOIN local_job_effects a ON a.job_id=j.job_id
                 AND a.execution_incarnation=j.execution_incarnation AND a.name='association' AND a.state='completed'
               LEFT JOIN local_job_effects d ON d.job_id=j.job_id
                 AND d.execution_incarnation=j.execution_incarnation AND d.name='pr_dispatch'
               WHERE j.repository=? AND j.target_number=? AND j.kind='issue_implementation'
               ORDER BY j.created_at, j.job_id""",
            repo,
            issue,
        )
        dispatch_db = default_issue_dispatch_db_path()
        sandbox_handoffs = {}
        if rows and dispatch_db.is_file():
            owner, name = repo.split("/", 1)
            sandbox_handoffs = {
                (row["attempt_id"], row["incarnation"], row["backend_name"]): row["provider_reference"]
                for row in _read(
                    dispatch_db,
                    """SELECT attempt_id, incarnation, backend_name, provider_reference
                       FROM issue_dispatch_handoffs
                       WHERE repository_owner=? AND repository_name=? AND issue_number=?
                         AND state='local_job_handoff' AND provider=?""",
                    owner,
                    name,
                    issue,
                    OPENSANDBOX_PROVIDER,
                )
            }
        jobs = []
        for row in rows:
            sandbox = row["backend"] == OPENSANDBOX_PROVIDER or sandbox_handoffs.get((row["attempt"], row["upstream_incarnation"], row["backend"])) in {"", row["job_id"]}
            jobs.append(
                dict(
                    job_id=_identifier(row["job_id"], r"[0-9a-f]{64}"),
                    execution_incarnation=_identifier(row["execution_incarnation"], r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"),
                    attempt=_identifier(row["attempt"], r"[0-9]{1,19}|[0-9a-f]{32}|opensandbox-[0-9a-f]{64}"),
                    backend=OPENSANDBOX_PROVIDER if sandbox else "other",
                    state=row["state"] if row["state"] in LocalJobState else None,
                    invocation_outcome=row["invocation_outcome"] if row["invocation_outcome"] in InvocationOutcome else None,
                    pushed_head=_identifier(row["pushed_head"], _HEAD),
                    pr=_number(row["pr"]),
                    pr_dispatch=row["pr_dispatch"] if row["pr_dispatch"] in {"pending", "indeterminate", "completed", "failed"} else None,
                )
            )
        result["jobs"] = jobs
    except sqlite3.Error:
        result["jobs"] = "unavailable"
    result["outcome"] = "unavailable" if "unavailable" in result.values() else "inspected"
    return result


def _invoke(args: list[str], token: str) -> None:
    from .cli import main

    # Click's startup checks inspect sys.argv. Keep credentials out of both
    # process arguments and the startup recorder, as in the App-based worker.
    sys.argv = ["auto-coder", *args]
    sys.argv.extend(["--github-token", "[redacted]"])
    args = [*args, "--github-token", token]
    # Click can also return an explicit exit code in non-standalone mode.
    if main(args=args, prog_name="auto-coder", standalone_mode=False) is not None:
        raise RuntimeError("Native command exited early")


def _submit(repo: str, issue: int) -> str:
    from .opensandbox_issue import _Broker, _worker_handoff_seconds, opensandbox_development_worker

    if not opensandbox_development_worker():
        return "route_unavailable"
    _Broker.configured()
    _worker_handoff_seconds()
    return _process_target(repo, issue, review=False)


def _review_pr(repo: str, number: int) -> str:
    from .local_job_handoff import LocalJobStore, LocalJobStoreUnavailable, default_local_job_db_path
    from .opensandbox_issue import OpenSandboxIssueError, _Broker, opensandbox_issue_owner, require_job_route

    try:
        _Broker.configured()
        if not default_local_job_db_path().is_file():
            return "route_unavailable"
        owners = LocalJobStore().issue_publications(repo, number)
        if len(owners) != 1 or not opensandbox_issue_owner(owners[0]):
            return "route_unavailable"
        require_job_route(owners[0])
    except (LocalJobStoreUnavailable, OpenSandboxIssueError, OSError, sqlite3.Error, ValueError):
        return "route_unavailable"
    return _process_target(repo, number, review=True)


def _process_target(repo: str, number: int, *, review: bool) -> str:
    from .github_controller_auth import select_controller_auth

    provider = select_controller_auth(repo, require_app=True)
    credential = provider.credential_for(repo, {"contents": "read", "issues": "read", "pull_requests": "read"})
    if credential.mode != "app" or not credential.token:
        return "unconfirmed"
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "result.json"
        target_type, segment = ("pr", "pull") if review else ("issue", "issues")
        args = ["process-issues", "--repo", repo, "--only", f"https://github.com/{repo}/{segment}/{number}"]
        if review:
            args.append("--review-without-merge")
        _invoke([*args, "--no-auto-merge", "--disable-webhook", "--result-file", str(path)], credential.token)
        # Even Deferred and Blocked can exit zero. Never forward native prose.
        result = json.loads(path.read_text(encoding="utf-8"))
        if type(result["target_number"]) is not int or (result["repository"], result["target_type"], result["target_number"], result["execution_origin"]) != (repo, target_type, number, "ordinary-explicit-process-issues"):
            return "unconfirmed"
        outcome = result["target_outcome"]
        return outcome if outcome in {"success", "deferred", "skipped", "blocked", "failed"} else "unconfirmed"


def _pushed_job(store: LocalJobStore, repo: str, issue: int, head: str) -> LocalJobRecord:
    matches = [entry.job for entry in store.issue_job_evidence(repo, issue) if any(effect.name == "push" and effect.state == "completed" and effect.evidence == head for effect in entry.effects)]
    if len(matches) != 1 or not matches[0].execution_incarnation:
        raise ValueError("Expected one exact pushed Issue execution")
    return matches[0]


@dataclass
class _HostDecision:
    """One authenticated request, scoped to the resolved push and retained execution."""

    uid: int
    store: LocalJobStore
    job: LocalJobRecord
    head: str
    used: bool = False

    def issue_publication_operator_strict(self, repo: str) -> str:
        job = self.job
        if self.used or self.uid <= 0 or repo != job.repository or _pushed_job(self.store, repo, job.target_number, self.head) != job:
            raise ValueError("Operator request no longer matches the retained push")
        self.used = True
        coordinates = ["retry-pr", self.uid, repo, job.target_number, job.job_id, job.execution_incarnation, self.head]
        digest = hashlib.sha256(json.dumps(coordinates, separators=(",", ":")).encode()).hexdigest()
        return f"host-operator:{self.uid}:{digest}"


def _retry(repo: str, issue: int, head: str, uid: int) -> dict[str, object]:
    from . import issue_processor
    from .automation_config import AutomationConfig
    from .deployment_channel import validate_repository_ownership
    from .execution_trace import EventKind, Outcome, get_trace_collector
    from .github_controller_auth import select_controller_auth
    from .implementation_slots import ImplementationSlotRepository
    from .issue_job_finalizer import IssueJobFinalizer, is_attributable_pr_number
    from .local_job_handoff import LocalJobStore
    from .release_maintenance import automation_suspended
    from .util.gh_cache import create_controller_client

    retry = getattr(IssueJobFinalizer, "retry_pr_creation", None)
    publish_issue_job_pr = getattr(issue_processor, "publish_issue_job_pr", None)
    if retry is None or publish_issue_job_pr is None:
        return {"outcome": "retry_unavailable"}
    if automation_suspended():
        return {"outcome": "unconfirmed"}
    validate_repository_ownership(repo)
    store = LocalJobStore()
    job = _pushed_job(store, repo, issue, head)
    decision = _HostDecision(uid, store, job, head)
    github = create_controller_client(repo, auth_provider=select_controller_auth(repo, require_app=True))
    config = AutomationConfig(repo_name=repo)
    config.AUTO_MERGE = False
    publisher = partial(publish_issue_job_pr, github=github, config=config, store=store)
    finalizer = IssueJobFinalizer(store, ImplementationSlotRepository(repo, config.MAX_CONCURRENT_IMPLEMENTATIONS), github.find_pr_by_head_branch_strict, publisher, github=github, specification_repository=job.specification_repository, specification_branch=job.specification_branch)
    collector = get_trace_collector()
    stage = "issue.local-publication-finalization"
    label = "Operator Issue PR creation retry"
    with collector.start_execution(repository=repo, item_type="issue", item_number=issue, origin="explicit-single-target", stage_id=stage, label=label) as handle:
        result = retry(finalizer, job, head, decision)
        published = decision.used and result.job_id == job.job_id and result.disposition == "published" and is_attributable_pr_number(result.pr_number)
        outcome = Outcome.COMPLETED if published else Outcome.DEFERRED
        collector.record_event(EventKind.STAGE_RESULT, stage_id=stage, origin="explicit-single-target", label=label, outcome=outcome, facts={"job_id": job.job_id, "disposition": result.disposition, "pr_number": result.pr_number, "pr_creation_retry": True})
        handle.set_outcome(outcome)
    return {"outcome": "published", "pr_number": result.pr_number} if published else {"outcome": "unconfirmed"}


def _request(conn: socket.socket, repo: str, operators: set[int]) -> dict[str, object]:
    # A host PID can be invisible (zero) inside the worker's PID namespace.
    _, uid, _ = _PEER.unpack(conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size))
    # One small ASCII request terminated by EOF. No second frame or extra
    # arguments can silently ride along with a valid mutation.
    data = bytearray()
    deadline = monotonic() + 5
    while len(data) <= 96:
        conn.settimeout(max(0, deadline - monotonic()))
        chunk = conn.recv(97 - len(data))
        if not chunk:
            break
        data.extend(chunk)
    if not 0 < uid < 2**32 - 1 or uid not in operators:
        return {"outcome": "operator_unavailable"}
    return _dispatch(repo, uid, data)


def _dispatch(repo: str, uid: int, data: bytes | bytearray) -> dict[str, object]:
    if data == b"ready\n":
        return {"action": "ready", "outcome": _ready()}
    match = _REQUEST.fullmatch(data.decode("ascii", errors="replace"))
    if not match or (match[1] == "retry-pr") != bool(match[3]) or int(match[2]) > 2**63 - 1:
        return {"outcome": "invalid_request"}
    action, number, head = match.groups()
    target = int(number)
    result: dict[str, object] = {"repository": repo, "pr" if action == "review-pr" else "issue": target, "action": action}
    if action == "inspect":
        result.update(_inspect(repo, target))
    else:
        from .llm_backend_config import set_active_repo_name

        if any(os.path.lexists(path) for path in (".env", ".auto-coder/config.toml", ".auto-coder/llm_config.toml")):
            return {**result, "outcome": "unconfirmed"}
        set_active_repo_name(repo)
        # All nested repository clients and ordinary dispatch run in this
        # single-use controller process, including work on background threads.
        os.environ["AUTO_CODER_DEVELOPMENT_CONTROLLER"] = "1"
        os.environ["PYTHON_DOTENV_DISABLED"] = "1"
        os.environ["AUTO_CODER_DISABLE_AUTO_UPDATE"] = "1"
        if action == "submit":
            result["outcome"] = _submit(repo, target)
        elif action == "review-pr":
            result["outcome"] = _review_pr(repo, target)
        else:
            result.update(_retry(repo, target, head, uid))
    return result


def _serve(repo: str, operators: set[int]) -> int:
    if os.geteuid() == 0 or any(key in os.environ for key in ("AUTO_CODER_CHANNEL", "GH_TOKEN", "GITHUB_TOKEN")):
        return 2
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}:
        return 2
    os.umask(0o077)
    with socket.socket(fileno=os.dup(0)) as conn:
        if conn.family != socket.AF_UNIX or conn.type != socket.SOCK_STREAM:
            return 2
        # This process handles exactly one connection. The CLI and its children
        # must neither read the socket nor send their output to the operator.
        with open(os.devnull, "r+b") as sink:
            for fd in (0, 1, 2):
                os.dup2(sink.fileno(), fd)
        try:
            result = _request(conn, repo, operators)
        except (Exception, SystemExit):
            result = {"outcome": "unconfirmed"}
        conn.settimeout(5)
        conn.sendall(json.dumps(result, sort_keys=True).encode("ascii") + b"\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    service = commands.add_parser("serve", help="Supervisor only, with an accepted Unix stream on stdin")
    service.add_argument("--repo", required=True)
    service.add_argument("--operator-uid", type=int, required=True, action="append", help="Host-enrolled Linux peer UID (repeatable)")
    commands.add_parser("ready-local", help="Check the broker peer from the nonroot controller environment")
    commands.add_parser("ready", help="Ask the enrolled controller to check its broker peer")
    for name in ("inspect", "submit", "retry-pr", "review-pr"):
        command = commands.add_parser(name, allow_abbrev=False)
        command.add_argument("number", metavar="pr" if name == "review-pr" else "issue")
        if name == "retry-pr":
            command.add_argument("--expected-head", required=True)
    args = parser.parse_args()
    try:
        if args.action == "serve":
            return _serve(args.repo, set(args.operator_uid))
        if args.action == "ready-local":
            outcome = _ready()
            print(json.dumps({"outcome": outcome}))
            return 0 if outcome == "ready" else 1
        request = args.action
        if args.action != "ready":
            head = getattr(args, "expected_head", None)
            if not re.fullmatch(_NUMBER, args.number) or int(args.number) > 2**63 - 1 or (head is not None and not re.fullmatch(_HEAD, head)):
                parser.error("Expected a positive target number and, for retry-pr, a full lowercase commit SHA")
            request += f" {args.number}" + (f" {head}" if head else "")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(_SOCKET)
            client.sendall((request + "\n").encode("ascii"))
            client.shutdown(socket.SHUT_WR)
            # Allow the host service its full implementation and publication window.
            client.settimeout(3 * 3600 + 60)
            with client.makefile("rb") as stream:
                response = json.load(stream)
        print(json.dumps(response, sort_keys=True))
        return 0 if response["outcome"] == _SUCCESS[args.action] else 1
    except (OSError, ValueError, KeyError, TypeError):
        print("Controller response unavailable. Inspect state before retrying.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
