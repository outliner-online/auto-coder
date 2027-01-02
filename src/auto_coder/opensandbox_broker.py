"""Operator process for development OpenSandbox executions."""

from __future__ import annotations

import argparse
import asyncio
import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import signal
import socket
import sqlite3
import stat
import struct
import subprocess
import time
from collections import defaultdict
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, TemporaryFile
from typing import Awaitable, BinaryIO, Callable, cast

import httpx
from loguru import logger

from . import opensandbox_broker_payload
from .opensandbox_assignment_network import assignment_network, network_request, topology_request, verify_topology
from .opensandbox_broker_payload import REGULAR_MODES, TREE_LEAF_MODES, check_codex_distribution, valid_path
from .opensandbox_broker_transport import EXEC_SERVER_PORT, EXECD_PORT, JOB_UID, BrokerError, CodexTurn, Execd, SandboxAPI, codex_version, executor_relay, object_response, redact_public_output, require_codex_options, require_executor_auth, run_codex
from .opensandbox_closed_bridge import load_attachment, load_repair_attachment, verify_attachment
from .opensandbox_dependency_stock import OUTLINER, OUTLINER_EXECUTOR_ENV, DependencyStockKey, dependency_stock_policy, prepared_stock_image
from .opensandbox_issue import _CLEANUP_SECONDS, _DEFAULT_JOB_SECONDS, _MAX_JOB_SECONDS, _MIN_JOB_SECONDS, _PROMPT_LIMIT, _PROTOCOL, _REQUEST_LIMIT, OpenSandboxIssueError, _allows_empty_delta, _handoff_seconds, _unique_object, issue_scope_response, opensandbox_development_worker, start_refusal_frame
from .opensandbox_native_session import Evidence, PersistentTurn, ThreadStartRefused
from .opensandbox_resources import ResourceError, ResourceProfile
from .opensandbox_session_binding import Admission, NativePublication, PRSessionPublication, RepairPublication, RepairSource, SessionPublication, admission_digest, parse_native_publication, publication_lineage, require_publication_lineage, valid_issue_work_branch
from .prompt_loader import render_prompt
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES

# Same inclusive freshness window as opensandbox_host_receipts.fresh.
_NETWORK_REQUEST_NS = 120_000_000_000


@dataclass(frozen=True)
class Settings:
    socket_path: Path
    socket_gid: int
    worker_uid: int
    state: Path
    api: str
    key_file: Path
    image: str
    repository: str
    issue: int
    revision: str
    codex: Path
    codex_home: Path
    model: str
    test_case: str
    port_min: int
    port_max: int
    job_seconds: int
    resources: ResourceProfile
    advertised_endpoint_host: str = "localhost"
    require_failing_baseline: bool = False
    test_script: str = ""
    test_args: tuple[str, ...] = ()
    test_protect: tuple[str, ...] = ()
    disposable_test_logs: tuple[str, ...] = ()
    test_seconds: int = 45
    image_test_setup: bool = False
    server_test_files_only: bool = False
    image_test_env: tuple[str, ...] = ()
    retain_codex_session: bool = False
    repair_test_case: str = ""
    stock_runtime_image: str = ""
    stock_context_digest: str = ""
    closed_bridge_receipts: Path | None = None
    closed_bridge_network: str = ""
    closed_bridge_subnet: str = ""
    controller_version: str = ""
    continuous: bool = False
    closed_bridge_broker: str = ""


@dataclass
class ExecutionProgress:
    on_started: Callable[[str], Awaitable[None]] | None = None
    stage: str = "lifecycle"
    native: Evidence | None = None
    prior: Evidence | None = None
    no_change: bool = False
    output: str = ""


class ProtectedHarnessChanged(BrokerError):
    def __init__(self, paths: list[str]) -> None:
        super().__init__("Codex changed the configured test harness")
        self.paths = paths


def _test_profile_prompt(prompt: str, settings: Settings, harness: set[str]) -> str:
    if not settings.test_script:
        return prompt
    command = ["env", "NODE_ENV=test", "npm_config_offline=true"]
    if settings.server_test_files_only:
        command.append("SERVER_TEST_FILES_ONLY=1")
    command += ["/bin/bash", settings.test_script]
    cases = " ".join(f'"$PWD/{path}"' for path in (settings.test_case, *settings.test_args))
    rendered = render_prompt(
        "opensandbox.prepared_test_profile",
        include_header=False,
        protected_paths="\n".join(f"- `{path}`" for path in sorted(harness)),
        test_command=shlex.join(command) + " " + cases,
        image_env_names=", ".join(settings.image_test_env) or "none",
    )
    if settings.stock_runtime_image and settings.repository == OUTLINER:
        rendered += "\n\n" + render_prompt("opensandbox.outliner_stock", include_header=False)
    return prompt + "\n\n" + rendered


@dataclass(frozen=True)
class FixtureRequest:
    job_id: str
    incarnation: str
    prompt: str
    source_size: int
    repair: RepairSource | None = None
    branch: str = ""
    issue: int = 0
    revision: str = ""
    admission: Admission | None = None
    digest: str = ""
    repository: str = ""
    allow_empty_repair: bool = False
    merge_tree: str = ""
    review_correction: bool = False
    pr_number: int = 0

    @property
    def assignment_target(self) -> int:
        # Keep PR leases distinct from Issue leases with the same number.
        return self.repair.publication.assignment_target if self.repair else -self.pr_number if self.pr_number else self.issue

    def execution_revision(self, settings: Settings) -> str:
        """Use the same admitted source for the handoff identity and stock preflight."""
        if self.repair:
            return self.repair.head
        return self.revision if settings.continuous else settings.revision

    @classmethod
    def parse(cls, value: dict[str, object], settings: Settings) -> FixtureRequest:
        expected = {"protocol", "job_id", "execution_incarnation", "source_commit", "image", "repository", "work_branch", "lease_seconds", "prompt", "source_size"}
        durable = value.get("durable_session") is True
        publication = parse_native_publication(value["repair"]) if "repair" in value else None
        pr_session = isinstance(publication, PRSessionPublication)
        fresh_pr = "pr_number" in value and publication is None
        pr_target = fresh_pr or pr_session
        if fresh_pr and (publication or not settings.continuous or not durable):
            raise BrokerError("Fresh PR repair requires an independent continuous assignment")
        expected.add("pr_number" if pr_target else "issue_number")
        if durable:
            expected.add("durable_session")
        repair = None
        merge_tree = ""
        allow_empty_repair = (publication is not None or fresh_pr) and value.get("allow_empty_repair") is True
        if allow_empty_repair:
            expected.add("allow_empty_repair")
        review_correction = publication is not None and value.get("review_correction") is True
        if review_correction:
            expected.add("review_correction")
        if publication:
            expected.add("repair")
            followup_job = value.get("repair_followup_job", "")
            if "repair_followup_job" in value:
                expected.add("repair_followup_job")
                if not isinstance(followup_job, str) or not re.fullmatch("[0-9a-f]{64}", followup_job):
                    raise BrokerError("Invalid repair follow-up identity")
            if "merge_tree" in value:
                expected.add("merge_tree")
                tree = value["merge_tree"]
                if not isinstance(tree, str) or not re.fullmatch(r"[0-9a-f]{40}", tree):
                    raise BrokerError("Invalid staged conflict tree")
                merge_tree = tree
            history: tuple[RepairPublication, ...] = ()
            if "repair_history" in value:
                expected.add("repair_history")
                items = value["repair_history"]
                if not isinstance(items, list) or not items:
                    raise BrokerError("Missing repair history")
                history = tuple(RepairPublication.parse(item, allow_no_change=True, pr_session=pr_session) for item in items)
            if "successor_tree" in value:
                expected.update(("successor_tree", "successor_paths"))
                lineage: tuple[RepairPublication, ...] = ()
                if "publication_lineage" in value:
                    expected.add("publication_lineage")
                    if not settings.continuous or not isinstance(edges := value["publication_lineage"], list) or not edges:
                        raise BrokerError("Invalid published successor lineage")
                    lineage = tuple(RepairPublication.parse(edge, pr_session=True) for edge in edges)
                repair = RepairSource(publication, cast(str, value.get("source_commit")), cast(str, value["successor_tree"]), history, cast(str, followup_job), lineage)
                paths = value.get("successor_paths")
                protected = {settings.test_script or "scripts/test.sh", settings.test_case, settings.repair_test_case, *settings.test_args, *settings.test_protect}
                if not repair.successor_tree or not isinstance(paths, list) or (not paths and not lineage) or any(not isinstance(path, str) or not valid_path(path) or path in protected for path in paths):
                    raise BrokerError("Missing or protected successor changes")
            else:
                repair = RepairSource(publication, history[-1].resulting_head if history else publication.head, history=history, followup_job=cast(str, followup_job))
        if review_correction and (allow_empty_repair or merge_tree):
            raise BrokerError("Conflicting review correction scope")
        admission = None
        digest = ""
        if settings.continuous:
            raw = object_response(value.get("admission"))
            if not durable or settings.closed_bridge_receipts is None or set(raw) != set(Admission.__dataclass_fields__):
                raise BrokerError("Missing continuous admission or protected attachment route")
            admission = Admission(**raw)  # type: ignore[arg-type]
            expected.update(("admission", "admission_digest"))
            digest = admission_digest(value)
            if value.get("admission_digest") != digest:
                raise BrokerError("Mismatched admission identity")
        if (durable and not settings.retain_codex_session) or (repair and not durable) or set(value) != expected or type(value["protocol"]) is not int or value["protocol"] != _PROTOCOL or type(value["lease_seconds"]) is not int or value["lease_seconds"] != _handoff_seconds(settings.job_seconds):
            raise BrokerError("Unsupported fixture request protocol")
        number = value["pr_number" if pr_target else "issue_number"]
        revision = value["source_commit"]
        if type(number) is not int or number < 1 or (not pr_target and number > 999999999) or not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{40}", revision) or revision == "0" * 40:
            raise BrokerError("Invalid target number or pinned revision")
        issue = -number if pr_session else 0 if fresh_pr else number
        if (value["image"], value["repository"]) != (settings.image, settings.repository) or (repair and repair.head != revision):
            raise BrokerError("Request does not match the permitted fixture")
        if not settings.continuous and (issue, publication.source if publication else revision) != (settings.issue, settings.revision):
            raise BrokerError("Request does not match the permitted fixture")
        if isinstance(publication, PRSessionPublication) and (not settings.continuous or not publication.head):
            raise BrokerError("PR continuation requires its verified continuous publication")
        if publication and (publication.repository, publication.assignment_target, publication.ref) != (settings.repository, issue, value["work_branch"]):
            raise BrokerError("Repair does not match the permitted fixture publication")
        job_id, incarnation, branch = (value[key] for key in ("job_id", "execution_incarnation", "work_branch"))
        if not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{64}", job_id):
            raise BrokerError("Invalid Issue job identifier")
        if not isinstance(incarnation, str) or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", incarnation):
            raise BrokerError("Invalid Issue execution incarnation")
        if pr_target:
            if not isinstance(branch, str) or not branch or "\0" in branch:
                raise BrokerError("Invalid PR work branch")
        elif not valid_issue_work_branch(branch, issue):
            raise BrokerError("Invalid fixture work branch")
        prompt = value["prompt"]
        if not isinstance(prompt, str) or not 0 < len(prompt.encode()) <= _PROMPT_LIMIT:
            raise BrokerError("Invalid fixture prompt")
        size = value["source_size"]
        if type(size) is not int or size <= 0:
            raise BrokerError("Invalid pinned source size")
        if admission:
            admission.validate(settings.repository, publication.pr if publication else number, job_id, repair, branch, staged_conflict=bool(merge_tree), fresh_pr=fresh_pr)
            if allow_empty_repair and admission.kind != "pr_ci_failure":
                raise BrokerError("Empty repair results require CI repair admission")
            if review_correction and admission.kind != "pr_review_correction":
                raise BrokerError("Review correction scope requires review repair admission")
        return cls(job_id, incarnation, prompt, size, repair, branch, issue, revision, admission, digest, settings.repository, allow_empty_repair=allow_empty_repair, merge_tree=merge_tree, review_correction=review_correction, pr_number=number if fresh_pr else 0)


@dataclass(frozen=True)
class Lease:
    label: str
    recover_until: float
    sandbox_id: str = ""
    lifecycle_label: str = ""
    issue: int = 0


@dataclass(frozen=True)
class _Chain:
    evidence: Evidence
    lifecycle: str
    accepted: str
    head: str
    history: tuple[RepairPublication, ...]


class LeaseJournal:
    """Durable no-replay admission and discovery of a lost create response."""

    def __init__(self, path: Path, scope: str, resources: ResourceProfile, *, continuous: bool = False) -> None:
        self.path = path
        self.continuous = continuous
        if continuous:
            scope = "continuous-v2:" + scope
        self.scope = scope
        self.create_ready = "reserved" if continuous else "create-ready"
        self.resume_ready = "resume-check" if continuous else "resume-ready"
        with sqlite3.connect(path) as db:
            # The host hashes identity verbatim. Pin the private resource
            # profile alongside it, only when creating a new journal.
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table'").fetchone():
                db.execute("CREATE TABLE broker_scope (slot INTEGER PRIMARY KEY CHECK(slot=1), identity TEXT NOT NULL, resources TEXT NOT NULL)")
                db.execute("INSERT INTO broker_scope VALUES (1, ?, ?)", (scope, resources.identity))
            columns = [row[1] for row in db.execute("PRAGMA table_info(broker_scope)")]
            if columns != ["slot", "identity", "resources"] or db.execute("SELECT identity,resources FROM broker_scope WHERE slot=1").fetchone() != (scope, resources.identity):
                raise BrokerError("Broker journal belongs to another fixture or lifecycle endpoint, or lacks the exact resource profile")
            db.execute("CREATE TABLE IF NOT EXISTS leases (job TEXT, incarnation TEXT, label TEXT PRIMARY KEY, recover_until REAL, sandbox_id TEXT DEFAULT '', active INTEGER DEFAULT 1, UNIQUE(job, incarnation))")
            if "disposition" not in {row[1] for row in db.execute("PRAGMA table_info(leases)")}:
                db.execute("ALTER TABLE leases ADD COLUMN disposition TEXT NOT NULL DEFAULT 'legacy'")
            if "normal_ack" not in {row[1] for row in db.execute("PRAGMA table_info(leases)")}:
                db.execute("ALTER TABLE leases ADD COLUMN normal_ack TEXT NOT NULL DEFAULT ''")
            for name in ("lifecycle_label", "execd_token", "repair_head"):
                if name not in {row[1] for row in db.execute("PRAGMA table_info(leases)")}:
                    db.execute(f"ALTER TABLE leases ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
            if continuous:
                if "issue" not in {row[1] for row in db.execute("PRAGMA table_info(leases)")}:
                    db.execute("ALTER TABLE leases ADD COLUMN issue INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE leases ADD COLUMN assignment TEXT NOT NULL DEFAULT ''")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS issue_active ON leases(issue) WHERE active=1")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS initial_sandbox ON leases(sandbox_id) WHERE sandbox_id<>'' AND lifecycle_label=''")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS admitted_job ON leases(job)")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS admitted_incarnation ON leases(incarnation)")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS admitted_execution ON leases(json_extract(assignment,'$.execution')) WHERE json_extract(assignment,'$.execution')<>''")
            else:
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS single_active ON leases(active) WHERE active = 1")
            db.execute(
                "CREATE TABLE IF NOT EXISTS codex_session (slot INTEGER PRIMARY KEY, job TEXT, incarnation TEXT, ref TEXT, expires REAL, "
                "thread TEXT DEFAULT '', turn TEXT DEFAULT '', sandbox TEXT DEFAULT '', lease_label TEXT DEFAULT '', publication TEXT DEFAULT '', used INTEGER DEFAULT 0, "
                "repair_turn TEXT DEFAULT '', repair_sandbox TEXT DEFAULT '' )"
            )

            for name in ("repair_lease", "repair_publication"):
                if name not in {row[1] for row in db.execute("PRAGMA table_info(codex_session)")}:
                    db.execute(f"ALTER TABLE codex_session ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")

            # The old used=1 flag is generation one, even if the resume outcome
            # was lost. Never infer an unused session from absent turn evidence.
            generation_fields = {"generation", "native_turn", "prior_head", "successor_tree", "publication_receipt"}
            present = generation_fields.intersection(row[1] for row in db.execute("PRAGMA table_info(leases)"))
            if present and present != generation_fields:
                raise BrokerError("Incomplete repair generation schema")
            if not present:
                db.execute("ALTER TABLE leases ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
                for name in ("prior_head", "successor_tree", "native_turn", "publication_receipt"):
                    db.execute(f"ALTER TABLE leases ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")
                db.execute("CREATE UNIQUE INDEX native_generation ON leases(lifecycle_label,generation) WHERE generation>0")
                db.execute("""UPDATE leases SET generation=1, native_turn=s.repair_turn, publication_receipt=s.repair_publication
                       FROM codex_session s WHERE s.used=1 AND s.repair_lease=leases.label AND s.repair_turn<>''
                       AND s.repair_sandbox=s.sandbox AND s.sandbox=leases.sandbox_id AND s.lease_label=leases.lifecycle_label""")
            db.execute("CREATE TABLE IF NOT EXISTS merge_cleanup (slot INTEGER PRIMARY KEY, proof TEXT NOT NULL, " "sandbox TEXT NOT NULL, label TEXT NOT NULL, state TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS clean_merge_publications (sequence INTEGER PRIMARY KEY, slot INTEGER NOT NULL, generation INTEGER NOT NULL, " "job TEXT NOT NULL, incarnation TEXT NOT NULL, receipt TEXT NOT NULL, UNIQUE(job, incarnation))")

            if continuous:
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS original_job ON codex_session(job)")
                if "pr_target" not in {row[1] for row in db.execute("PRAGMA table_info(codex_session)")}:
                    db.execute("ALTER TABLE codex_session ADD COLUMN pr_target INTEGER NOT NULL DEFAULT 0")
                    db.execute("DROP INDEX IF EXISTS original_branch")
                    db.execute("DROP INDEX IF EXISTS original_pr")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS original_branch ON codex_session(ref) WHERE pr_target=0")
                if "pr_terminal" not in {row[1] for row in db.execute("PRAGMA table_info(codex_session)")}:
                    db.execute("ALTER TABLE codex_session ADD COLUMN pr_terminal TEXT NOT NULL DEFAULT ''")
                    db.execute("DROP INDEX IF EXISTS native_pr_target")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS native_pr_target ON codex_session(pr_target) WHERE pr_target>0 AND pr_terminal<>'retired'")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS original_thread ON codex_session(thread) WHERE thread<>''")
                db.execute("CREATE UNIQUE INDEX IF NOT EXISTS original_pr ON codex_session(json_extract(publication,'$.pr')) WHERE publication<>'' AND pr_target=0")
                db.execute("CREATE TABLE IF NOT EXISTS assignment_networks (label TEXT PRIMARY KEY, network TEXT UNIQUE, subnet TEXT UNIQUE, registration TEXT UNIQUE, digest TEXT UNIQUE, container TEXT UNIQUE)")
                db.execute("CREATE TABLE IF NOT EXISTS closed_bridge_repair (lease TEXT PRIMARY KEY, generation TEXT UNIQUE, digest TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS network_phases (lease TEXT PRIMARY KEY, generation TEXT UNIQUE, digest TEXT UNIQUE)")
                db.execute("CREATE TABLE IF NOT EXISTS closed_bridge (sandbox TEXT UNIQUE, label TEXT PRIMARY KEY, digest TEXT)")

    def bind_closed_bridge(self, lease: Lease, digest: str, *, fresh: bool) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS closed_bridge (slot INTEGER PRIMARY KEY CHECK(slot=1), sandbox TEXT, label TEXT, digest TEXT)")
            identity = (lease.sandbox_id, lease.lifecycle_label or lease.label, digest)
            if fresh:
                if self.continuous:
                    db.execute("INSERT OR IGNORE INTO closed_bridge(sandbox,label,digest) VALUES(?,?,?)", identity)
                else:
                    db.execute("INSERT OR IGNORE INTO closed_bridge VALUES(1,?,?,?)", identity)
            if db.execute("SELECT sandbox,label,digest FROM closed_bridge WHERE label=?", (identity[1],)).fetchone() != identity:
                raise BrokerError("Closed-bridge admission changed or belongs to another sibling")

    def bind_repair_attachment(self, lease: Lease, generation: str, digest: str) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS closed_bridge_repair (lease TEXT PRIMARY KEY, generation TEXT UNIQUE, digest TEXT)")
            if db.execute("SELECT 1 FROM leases WHERE label=? AND sandbox_id=? AND lifecycle_label=? AND active=1 AND disposition='pending'", (lease.label, lease.sandbox_id, lease.lifecycle_label)).fetchone() is None:
                raise BrokerError("Repair attestation has no active resumed lease")
            db.execute("INSERT OR IGNORE INTO closed_bridge_repair VALUES(?,?,?)", (lease.label, generation, digest))
            if db.execute("SELECT generation,digest FROM closed_bridge_repair WHERE lease=?", (lease.label,)).fetchone() != (generation, digest):
                raise BrokerError("Repair attestation changed or was already used")

    def reserve_closed_bridge_pause(self, lease: Lease) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS closed_bridge_pause (label TEXT PRIMARY KEY)")
            if not db.execute("INSERT OR IGNORE INTO closed_bridge_pause VALUES(?)", (lease.label,)).rowcount:
                raise BrokerError("Closed-bridge pause was already requested; readback required")

    def authorize_merge_cleanup(self, proof: dict[str, object]) -> None:
        payload = json.dumps(proof, sort_keys=True)
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT publication,slot FROM codex_session WHERE job=? AND publication<>''", (proof["publication_attempt"],)).fetchone()
            if row is None:
                raise BrokerError("No exact retained publication for merge cleanup")
            saved = db.execute("SELECT proof FROM merge_cleanup WHERE slot=?", (row[1],)).fetchone()
            if saved is not None:
                if saved[0] != payload:
                    raise BrokerError("Merge cleanup proof conflicts with its durable intent")
                return
            if not self.continuous and db.execute("SELECT 1 FROM leases WHERE active=1").fetchone():
                raise BrokerError("Merge cleanup cannot overlap an active lease")
            original = parse_native_publication(json.loads(row[0]))
            if (proof["repository"], proof["pr"], proof["publication_attempt"]) != (original.repository, original.pr, original.job):
                raise BrokerError("Merge cleanup contradicts the original publication")
            if isinstance(original, PRSessionPublication) and not original.head:
                retired = db.execute(
                    """SELECT s.sandbox,s.lease_label FROM codex_session s JOIN leases l ON l.label=s.lease_label
                       WHERE s.slot=? AND s.pr_target=? AND s.pr_terminal='retired' AND s.used=0
                       AND l.job=s.job AND l.incarnation=s.incarnation AND l.sandbox_id=s.sandbox AND s.sandbox<>''
                       AND l.active=0 AND l.generation=0 AND l.lifecycle_label='' AND l.repair_head=''
                       AND ((l.disposition='retained' AND l.normal_ack='' AND s.thread='' AND s.turn='')
                            OR (l.disposition='accepted-retained' AND l.normal_ack<>'' AND s.thread<>'' AND s.turn<>''))""",
                    (row[1], original.pr),
                ).fetchone()
                if not retired:
                    raise BrokerError("Merge cleanup lacks the retired PR sibling")
                sandbox, label = retired
                head = original.source
            else:
                chain = self._chain(db, original, cleanup=True)
                clean = db.execute(
                    "SELECT receipt FROM clean_merge_publications WHERE slot=? AND generation=? ORDER BY sequence DESC LIMIT 1",
                    (row[1], len(chain.history)),
                ).fetchone()
                head = RepairPublication.parse(json.loads(clean[0])).resulting_head if clean else chain.head
                sandbox, label = chain.evidence.sandbox, chain.lifecycle
            if "publication_lineage" in proof:
                if not self.continuous or not isinstance(edges := proof["publication_lineage"], list):
                    raise BrokerError("Invalid PR merge publication lineage")
                lineage = tuple(RepairPublication.parse(edge, pr_session=True) for edge in edges)
                if isinstance(original, SessionPublication):
                    lineage = publication_lineage(lineage, head, cast(str, proof["head"]))
                self._verify_publication_lineage(db, original, head, cast(str, proof["head"]), lineage)
            elif proof["head"] != head:
                raise BrokerError("Merge cleanup does not match the accepted lease and observed head")
            if self.continuous and db.execute("SELECT 1 FROM leases WHERE active=1 AND issue=?", (original.assignment_target,)).fetchone():
                raise BrokerError("Merge cleanup cannot overlap an active assignment")
            db.execute("INSERT INTO merge_cleanup VALUES(?,?,?,?,'pending')", (row[1], payload, sandbox, label))

    def pending_cleanups(self) -> list[tuple[str, str, str]]:
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT sandbox,label,state FROM merge_cleanup WHERE state<>'deleted'").fetchall()

    def merge_cleanup(self) -> tuple[str, str, str] | None:
        rows = self.pending_cleanups()
        if len(rows) > 1:
            raise BrokerError("An exact cleanup label is required")
        return rows[0] if rows else None

    def checkpoint_merge_cleanup(self, label: str, expected: str, state: str, resources: ResourceProfile) -> None:
        with resources.transaction(self.path, self.scope) as db:
            if db.execute("UPDATE merge_cleanup SET state=? WHERE label=? AND state=?", (state, label, expected)).rowcount != 1:
                raise BrokerError("Merge cleanup checkpoint changed")
            if state == "deleted":
                resources.release(db, label, active=False)
                db.execute("UPDATE leases SET execd_token='' WHERE label=?", (label,))

    def prepare_create(self, lease: Lease, resources: ResourceProfile) -> None:
        with resources.transaction(self.path, self.scope) as db:
            booked = db.execute(
                "UPDATE leases SET disposition=? WHERE label=? AND active=1 AND disposition='claimed' AND sandbox_id='' AND lifecycle_label='' AND repair_head=''",
                (self.create_ready, lease.label),
            )
            if booked.rowcount != 1:
                raise BrokerError("Fresh lease cannot acquire a sandbox reservation")
            resources.reserve(db, lease.label)

    def begin_create(self, lease: Lease, request: FixtureRequest, resources: ResourceProfile, *, durable: bool) -> None:
        # From this commit onwards even a lost response requires discovery.
        with resources.transaction(self.path, self.scope) as db:
            if self.continuous and not db.execute("SELECT 1 FROM assignment_networks WHERE label=?", (lease.label,)).fetchone():
                raise BrokerError("Missing original allocation reservation")
            intent = db.execute(
                "UPDATE leases SET disposition='pending' WHERE label=? AND job=? AND incarnation=? AND active=1 AND disposition=? AND repair_head='' AND sandbox_id=''",
                (lease.label, request.job_id, request.incarnation, self.create_ready),
            )
            if intent.rowcount != 1:
                raise BrokerError("Sandbox creation lost its reservation")
            resources.require_active(db, lease.label)
            if self.continuous:
                # The session was reserved atomically with this assignment's claim.
                db.execute("INSERT INTO network_phases(lease,generation) VALUES(?,?)", (lease.label, lease.label))
            elif durable and db.execute("INSERT OR IGNORE INTO codex_session(slot,job,incarnation,ref,expires) VALUES(1,?,?,?,?)", (request.job_id, request.incarnation, request.branch, time.time() + 86400)).rowcount != 1:
                raise BrokerError("A native session was already reserved")

    def begin_resume(self, lease: Lease, resources: ResourceProfile) -> None:
        with resources.transaction(self.path, self.scope) as db:
            resources.require_active(db, lease.lifecycle_label)
            if db.execute("UPDATE leases SET disposition='resume-pending' WHERE label=? AND active=1 AND disposition=? AND sandbox_id=? AND lifecycle_label=?", (lease.label, self.resume_ready, lease.sandbox_id, lease.lifecycle_label)).rowcount != 1:
                raise BrokerError("Sandbox resume lost its reservation")

    def retire_unsent(self, lease: Lease, resources: ResourceProfile) -> bool:
        """A claim alone owns no booking, even if a different broker has the same label."""
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT disposition FROM leases WHERE label=? AND active=1 AND sandbox_id='' AND lifecycle_label=''", (lease.label,)).fetchone()
            if row == ("claimed",):
                if db.execute("UPDATE leases SET disposition='no-sandbox',active=0 WHERE label=? AND active=1 AND disposition='claimed'", (lease.label,)).rowcount != 1:
                    raise BrokerError("Unallocated lease changed")
                self._release_unsent_pr_session(db, lease)
                return True
        if row != (self.create_ready,):
            return False
        with resources.transaction(self.path, self.scope) as db:
            if db.execute("UPDATE leases SET disposition='no-sandbox',active=0 WHERE label=? AND active=1 AND disposition=? AND sandbox_id='' AND lifecycle_label=''", (lease.label, self.create_ready)).rowcount != 1:
                raise BrokerError("Sandbox create intent changed")
            resources.release(db, lease.label, active=True)
            self._release_unsent_pr_session(db, lease)
        return True

    @staticmethod
    def _release_unsent_pr_session(db: sqlite3.Connection, lease: Lease) -> None:
        if lease.issue < 0:
            db.execute(
                """DELETE FROM codex_session WHERE pr_target=? AND publication='' AND sandbox='' AND thread=''
                   AND job=(SELECT job FROM leases WHERE label=? AND repair_head='')""",
                (-lease.issue, lease.label),
            )

    def complete_session(self, request: FixtureRequest, lease: Lease, evidence: Evidence, *, terminal_pr: bool = False) -> None:
        if not evidence.thread or not evidence.turn or evidence.sandbox != lease.sandbox_id or not lease.sandbox_id:
            raise BrokerError("Native session evidence is incomplete")
        origin = PRSessionPublication(request.repository, request.pr_number, request.job_id, request.incarnation, request.revision, request.branch) if request.pr_number else None
        with sqlite3.connect(self.path) as db:
            if (
                db.execute(
                    "UPDATE codex_session SET thread=?,turn=?,sandbox=?,lease_label=?,publication=? WHERE job=? AND incarnation=? AND thread='' AND expires>? " "AND EXISTS (SELECT 1 FROM leases WHERE label=? AND sandbox_id=? AND active=1 AND job=? AND incarnation=?)",
                    (evidence.thread, evidence.turn, evidence.sandbox, lease.label, json.dumps(asdict(origin), sort_keys=True) if origin else "", request.job_id, request.incarnation, time.time(), lease.label, lease.sandbox_id, request.job_id, request.incarnation),
                ).rowcount
                != 1
            ):
                raise BrokerError("Native session completion could not be recorded")
            if origin and terminal_pr:
                db.execute("UPDATE codex_session SET pr_terminal='pending' WHERE job=? AND incarnation=?", (request.job_id, request.incarnation))

    def record_start_refusal(self, request: FixtureRequest, lease: Lease) -> None:
        origin = PRSessionPublication(request.repository, request.pr_number, request.job_id, request.incarnation, request.revision, request.branch)
        with sqlite3.connect(self.path) as db:
            changed = db.execute(
                """UPDATE codex_session SET sandbox=?,lease_label=?,publication=?,pr_terminal='refused'
                   WHERE job=? AND incarnation=? AND pr_target=? AND publication='' AND thread=''
                   AND EXISTS (SELECT 1 FROM leases WHERE label=? AND sandbox_id=? AND active=1 AND disposition='pending' AND normal_ack='')""",
                (lease.sandbox_id, lease.label, json.dumps(asdict(origin), sort_keys=True), request.job_id, request.incarnation, request.pr_number, lease.label, lease.sandbox_id),
            )
            if changed.rowcount != 1:
                raise BrokerError("Fresh PR startup refusal lost its lease")

    def retired_start_refusal(self, identity: dict[str, object]) -> bool:
        return self.start_refusal_pause(identity) is True

    def start_refusal_pause(self, identity: dict[str, object]) -> bool | None:
        """Read the authenticated request's recorded refusal and pause state."""
        with sqlite3.connect(self.path) as db:
            row = db.execute(
                """SELECT s.pr_terminal='retired' FROM codex_session s JOIN leases l ON l.label=s.lease_label AND l.sandbox_id=s.sandbox
                   WHERE l.job=? AND l.incarnation=? AND json_extract(l.assignment,'$.source')=? AND json_extract(l.assignment,'$.digest')=?
                   AND s.job=l.job AND s.incarnation=l.incarnation AND s.pr_target>0 AND l.issue=-s.pr_target
                   AND s.thread='' AND s.turn='' AND l.generation=0 AND l.normal_ack=''
                   AND ((s.pr_terminal='refused' AND l.active=1 AND l.disposition='pending')
                        OR (s.pr_terminal='retired' AND l.active=0 AND l.disposition='retained'))""",
                (identity["job_id"], identity["execution_incarnation"], identity["source_commit"], identity["admission_digest"]),
            ).fetchone()
            return bool(row[0]) if row else None

    def bind_session(self, publication: SessionPublication) -> None:
        binding = json.dumps(asdict(publication), sort_keys=True)
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if self.continuous:
                assignment = db.execute("SELECT issue,json_extract(assignment,'$.source'),json_extract(assignment,'$.repository') FROM leases WHERE job=? AND incarnation=? AND repair_head=''", (publication.job, publication.incarnation)).fetchone()
                conflict = db.execute("SELECT 1 FROM codex_session WHERE pr_target=0 AND publication<>'' AND json_extract(publication,'$.pr')=? AND publication<>?", (publication.pr, binding)).fetchone()
                if assignment != (publication.assignment_target, publication.source, publication.repository) or conflict:
                    raise BrokerError("Publication contradicts the admitted source or PR owner")
            if (
                db.execute(
                    "UPDATE codex_session SET publication=? WHERE job=? AND incarnation=? AND ref=? AND thread<>'' AND expires>? AND publication IN ('',?) "
                    "AND EXISTS (SELECT 1 FROM leases WHERE label=codex_session.lease_label AND sandbox_id=codex_session.sandbox AND active=0 AND disposition='accepted-retained' AND normal_ack<>'')",
                    (binding, publication.job, publication.incarnation, publication.ref, time.time(), binding),
                ).rowcount
                != 1
            ):
                raise BrokerError("Native session publication cannot be bound")

    @staticmethod
    def _chain(db: sqlite3.Connection, publication: NativePublication, *, attached: bool = False, cleanup: bool = False, recovery: bool = False) -> _Chain:
        """Rejoin every published generation to its accepted physical lease in one snapshot."""
        row = db.execute(
            """SELECT s.sandbox,s.thread,s.turn,s.lease_label,s.used,l.disposition
               FROM codex_session s JOIN leases l ON l.label=s.lease_label
               WHERE s.publication=? AND s.job=? AND s.incarnation=? AND s.ref=?
               AND s.thread<>'' AND s.turn<>'' AND s.sandbox<>'' AND l.sandbox_id=s.sandbox AND l.lifecycle_label=''
               AND l.job=s.job AND l.incarnation=s.incarnation AND l.generation=0 AND l.native_turn='' AND l.publication_receipt='' AND l.active=0 AND l.normal_ack<>''
               AND (s.expires>? OR s.used>0 OR ?) AND NOT EXISTS (SELECT 1 FROM merge_cleanup WHERE slot=s.slot OR label=s.lease_label OR sandbox=s.sandbox)
               AND (s.used>0 OR (s.repair_turn='' AND s.repair_lease='' AND s.repair_sandbox='' AND s.repair_publication=''))""",
            (json.dumps(asdict(publication), sort_keys=True), publication.job, publication.incarnation, publication.ref, time.time(), cleanup or recovery or isinstance(publication, PRSessionPublication)),
        ).fetchone()
        if not row:
            raise BrokerError("Native session publication is unavailable, expired or consumed")
        sandbox, thread, initial, lifecycle, used, disposition = row
        turns = [initial]
        accepted = lifecycle
        history: list[RepairPublication] = []
        if not publication.head and (not recovery or used):
            raise BrokerError("Native PR session has no verified branch publication")
        head = publication.head or publication.source
        seen = {publication.source, head}
        jobs = {publication.job}
        incarnations = {publication.incarnation}
        if disposition != ("reattached" if used or attached else "accepted-retained"):
            raise BrokerError("Native session lacks its exact accepted lease")
        for generation, label, job, incarnation, parent, admitted, tree, turn, payload, state in db.execute(
            """SELECT generation,label,job,incarnation,prior_head,repair_head,successor_tree,native_turn,publication_receipt,disposition
               FROM leases WHERE generation>0 AND sandbox_id=? AND lifecycle_label=? AND active=0 AND normal_ack<>'' ORDER BY generation""",
            (sandbox, lifecycle),
        ):
            if generation != len(turns) or not turn or turn in turns or state != ("reattached" if generation < used or attached else "accepted-retained"):
                raise BrokerError("Unverified or consumed repair generation")
            if not payload:
                if not (recovery and isinstance(publication, PRSessionPublication) and generation == used and parent == head and job not in jobs and incarnation not in incarnations):
                    raise BrokerError("Accepted repair publication is unresolved" if isinstance(publication, PRSessionPublication) else "Unverified or consumed repair generation")
                RepairSource(publication, admitted, tree, tuple(history))
                turns.append(turn)
                accepted = label
                continue
            try:
                receipt = RepairPublication.parse(json.loads(payload, object_pairs_hook=_unique_object), allow_no_change=True, pr_session=isinstance(publication, PRSessionPublication))
            except (ValueError, TypeError, RecursionError, OpenSandboxIssueError) as exc:
                raise BrokerError("Malformed repair publication receipt") from exc
            # Only the legacy first lease predates explicit predecessor and tree storage.
            if parent:
                if parent != head:
                    raise BrokerError("Repair predecessor changed")
                RepairSource(publication, admitted, tree, tuple(history))
            elif generation != 1 or db.execute("SELECT repair_lease,repair_turn,repair_sandbox,repair_publication FROM codex_session WHERE lease_label=?", (lifecycle,)).fetchone() != (label, turn, sandbox, payload):
                raise BrokerError("Missing repair predecessor")
            if (
                (receipt.repository, receipt.pr, receipt.ref, receipt.job, receipt.incarnation, receipt.admitted_head) != (publication.repository, publication.pr, publication.ref, job, incarnation, admitted)
                or job in jobs
                or incarnation in incarnations
                or (admitted != head and admitted in seen)
                or (not receipt.no_change and receipt.resulting_head in seen)
                or "0" * 40 in (receipt.admitted_head, receipt.resulting_head)
            ):
                raise BrokerError("Repair publication contradicts its lease")
            head = receipt.resulting_head
            seen.update((admitted, head))
            jobs.add(job)
            incarnations.add(incarnation)
            turns.append(turn)
            history.append(receipt)
            accepted = label
        spent = db.execute(
            """SELECT count(*) FROM leases WHERE (lifecycle_label=? OR sandbox_id=?)
               AND (generation<>0 OR native_turn<>'' OR publication_receipt<>'' OR (lifecycle_label<>'' AND normal_ack<>''))""",
            (lifecycle, sandbox),
        ).fetchone()
        if len(turns) - 1 != used or spent != (used,):
            raise BrokerError("Native session consumed without verified publication")
        return _Chain(Evidence(sandbox, thread, turns[-1], tuple(turns[:-1])), lifecycle, accepted, head, tuple(history))

    @staticmethod
    def _verify_publication_lineage(db: sqlite3.Connection, target: NativePublication, source: str, head: str, lineage: tuple[RepairPublication, ...]) -> None:
        require_publication_lineage(target, source, head, lineage)
        for receipt in lineage:
            rows = db.execute(
                """SELECT l.job,l.incarnation,l.active,l.disposition,l.normal_ack,l.publication_receipt,s.publication
                   FROM leases l LEFT JOIN codex_session s ON s.lease_label=l.label
                   WHERE l.job=? OR l.incarnation=?""",
                (receipt.job, receipt.incarnation),
            ).fetchall()
            if not rows:
                # The authenticated worker attests shared publications from
                # the controller's settled commit, push and wake receipts.
                continue
            if len(rows) != 1:
                raise BrokerError("Publication lineage matches competing native leases")
            job, incarnation, active, disposition, ack, repair, initial = rows[0]
            if (job, incarnation) != (receipt.job, receipt.incarnation) or active or disposition not in {"accepted-retained", "reattached"} or not ack:
                raise BrokerError("Publication lineage lacks the exact accepted native lease")
            if repair:
                saved = RepairPublication.parse(json.loads(repair), pr_session=True)
            elif initial:
                original = parse_native_publication(json.loads(initial))
                saved = RepairPublication(original.repository, original.pr, original.ref, original.job, original.incarnation, original.source, original.head)
            else:
                raise BrokerError("Publication lineage lacks a native publication receipt")
            if saved != receipt:
                raise BrokerError("Publication lineage contradicts the native receipt")

    def available_session(self, publication: NativePublication) -> Evidence:
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN")
            # A runtime check may inspect the still-unspent session during setup.
            attached = db.execute(
                "SELECT 1 FROM leases l JOIN codex_session s ON s.lease_label=l.lifecycle_label AND s.sandbox=l.sandbox_id " "WHERE s.publication=? AND l.active=1 AND l.generation=0",
                (json.dumps(asdict(publication), sort_keys=True),),
            ).fetchone()
            return self._chain(db, publication, attached=bool(attached)).evidence

    def consume_session(self, publication: NativePublication, lease: Lease) -> Evidence:
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if self.continuous and (
                not db.execute(
                    "SELECT 1 FROM leases l JOIN codex_session c ON c.lease_label=l.lifecycle_label AND c.sandbox=l.sandbox_id "
                    "JOIN network_phases p ON p.lease=l.label AND length(p.digest)=64 AND p.digest NOT GLOB '*[^a-f0-9]*' "
                    "JOIN closed_bridge_repair r ON r.lease=l.label AND r.generation=p.generation AND length(r.digest)=64 AND r.digest NOT GLOB '*[^a-f0-9]*' "
                    "WHERE c.publication=? AND l.label=? AND l.sandbox_id=? AND l.lifecycle_label=? AND l.active=1 AND l.disposition='pending'",
                    (json.dumps(asdict(publication), sort_keys=True), lease.label, lease.sandbox_id, lease.lifecycle_label),
                ).fetchone()
            ):
                raise BrokerError("Continuation lost its active sandbox lease")
            chain = self._chain(db, publication, attached=True)
            if (lease.sandbox_id, lease.lifecycle_label) != (chain.evidence.sandbox, chain.lifecycle):
                raise BrokerError("Native repair lease identity changed")
            if (
                db.execute(
                    """UPDATE leases SET generation=? WHERE label=? AND active=1 AND disposition='pending'
                   AND lifecycle_label=? AND sandbox_id=? AND generation=0 AND native_turn='' AND publication_receipt='' AND prior_head=?""",
                    (len(chain.history) + 1, lease.label, chain.lifecycle, chain.evidence.sandbox, chain.head),
                ).rowcount
                != 1
            ):
                raise BrokerError("Repair lease is unavailable or consumed")
            db.execute("UPDATE codex_session SET used=used+1 WHERE lease_label=?", (chain.lifecycle,))
            return chain.evidence

    def complete_repair(self, publication: NativePublication, evidence: Evidence, lease: Lease, *, no_change: bool = False) -> None:
        with sqlite3.connect(self.path) as db:
            if (
                not evidence.turn
                or db.execute(
                    """UPDATE leases SET native_turn=? WHERE label=? AND active=1 AND disposition='pending' AND generation>0 AND native_turn=''
                   AND NOT EXISTS (SELECT 1 FROM leases WHERE native_turn=? AND lifecycle_label=?)
                   AND EXISTS (SELECT 1 FROM codex_session s WHERE s.publication=? AND s.used=leases.generation AND s.thread=? AND s.turn<>?
                               AND s.sandbox=? AND s.sandbox=leases.sandbox_id AND s.lease_label=leases.lifecycle_label)""",
                    (evidence.turn, lease.label, evidence.turn, lease.lifecycle_label, json.dumps(asdict(publication), sort_keys=True), evidence.thread, evidence.turn, evidence.sandbox),
                ).rowcount
                != 1
            ):
                raise BrokerError("Native repair completion could not be recorded")
            if no_change:
                job, incarnation, head = db.execute("SELECT job,incarnation,repair_head FROM leases WHERE label=?", (lease.label,)).fetchone()
                receipt = RepairPublication(publication.repository, publication.pr, publication.ref, job, incarnation, head, head)
                db.execute("UPDATE leases SET publication_receipt=? WHERE label=?", (json.dumps(asdict(receipt), sort_keys=True), lease.label))

    def claim(self, job: FixtureRequest, ttl: int) -> Lease:
        lease = Lease(secrets.token_hex(16), time.time() + ttl + 60, issue=job.assignment_target if self.continuous else 0)
        try:
            with sqlite3.connect(self.path) as db:
                db.execute("BEGIN IMMEDIATE")
                if job.repair:
                    if db.execute("SELECT 1 FROM leases WHERE job=? OR incarnation=?", (job.job_id, job.incarnation)).fetchone():
                        raise BrokerError("Fixture lease is already recorded or cleanup is pending")
                    if self._chain(db, job.repair.publication).history != job.repair.history:
                        raise BrokerError("Stale or conflicting repair history")
                head = job.repair.head if job.repair else ""
                args = (job.job_id, job.incarnation, lease.label, lease.recover_until, head)
                if not self.continuous:
                    db.execute("INSERT INTO leases(job, incarnation, label, recover_until, disposition, repair_head) VALUES (?, ?, ?, ?, 'claimed', ?)", args)
                else:
                    if job.admission is None:
                        raise BrokerError("Missing admitted execution")
                    if job.repair:
                        if job.repair.lineage:
                            self._verify_publication_lineage(db, job.repair.publication, job.repair.parent, job.repair.head, job.repair.lineage)
                        binding = json.dumps(asdict(job.repair.publication), sort_keys=True)
                        if not db.execute(
                            "SELECT 1 FROM codex_session c JOIN leases l ON c.lease_label=l.label " "WHERE c.publication=? AND l.issue=? " "AND json_extract(l.assignment,'$.adoption')=? AND NOT EXISTS (SELECT 1 FROM merge_cleanup WHERE slot=c.slot)",
                            (binding, job.issue, job.admission.adoption),
                        ).fetchone():
                            raise BrokerError("Unverified repair assignment")
                    elif not job.pr_number:
                        if db.execute("SELECT 1 FROM leases WHERE issue=?", (job.issue,)).fetchone():
                            raise BrokerError("Issue lease already recorded")
                    if not job.repair:
                        db.execute("INSERT INTO codex_session(job,incarnation,ref,expires,pr_target) VALUES(?,?,?,?,?)", (job.job_id, job.incarnation, job.branch, time.time() + 86400, job.pr_number))
                    assignment = {**asdict(job.admission), "repository": job.repository, "digest": job.digest, "source": job.revision, "original": job.repair.publication.job if job.repair else job.job_id}
                    if job.assignment_target < 0:
                        assignment["ref"] = job.branch
                    db.execute("INSERT INTO leases(job,incarnation,label,recover_until,disposition,repair_head,issue,assignment) VALUES (?,?,?,?,'claimed',?,?,?)", (*args, job.assignment_target, json.dumps(assignment, sort_keys=True)))
                if job.repair:
                    db.execute("UPDATE leases SET prior_head=?, successor_tree=? WHERE label=?", (job.repair.parent, job.repair.successor_tree, lease.label))
        except sqlite3.IntegrityError as exc:
            raise BrokerError("Fixture lease is already recorded or cleanup is pending") from exc
        return lease

    def record_repair_publication(self, receipt: RepairPublication) -> None:
        if receipt.no_change:
            raise BrokerError("Empty repair evidence must come from collection")
        payload = json.dumps(asdict(receipt), sort_keys=True)
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            origin = (
                db.execute(
                    """SELECT s.publication FROM codex_session s JOIN leases l ON l.label=s.lease_label
                   WHERE s.job=? AND s.incarnation=? AND s.publication<>'' AND l.issue<0
                   AND l.active=0 AND l.normal_ack<>'' AND s.pr_terminal=''""",
                    (receipt.job, receipt.incarnation),
                ).fetchone()
                if self.continuous
                else None
            )
            if origin:
                publication = PRSessionPublication.parse(json.loads(origin[0]))
                if (publication.repository, publication.pr, publication.ref, publication.source) != (receipt.repository, receipt.pr, receipt.ref, receipt.admitted_head):
                    raise BrokerError("Receipt contradicts the admitted native PR")
                if publication.head == receipt.resulting_head:
                    return
                if publication.head:
                    raise BrokerError("Native PR publication is already bound")
                self._chain(db, publication, recovery=True)
                published = replace(publication, head=receipt.resulting_head)
                db.execute("UPDATE codex_session SET publication=? WHERE job=? AND incarnation=?", (json.dumps(asdict(published), sort_keys=True), receipt.job, receipt.incarnation))
                self._chain(db, published)
                return
            row = db.execute(
                """SELECT s.publication,l.repair_head,l.label FROM codex_session s JOIN leases l ON l.generation=s.used
                   WHERE l.generation>0 AND l.native_turn<>'' AND l.sandbox_id=s.sandbox AND l.lifecycle_label=s.lease_label
                   AND l.job=? AND l.incarnation=? AND l.active=0 AND l.disposition='accepted-retained' AND l.normal_ack<>'' AND l.publication_receipt IN ('',?)""",
                (receipt.job, receipt.incarnation, payload),
            ).fetchone()
            if not row:
                raise BrokerError("Exact accepted repair lease or receipt is unavailable")
            original = parse_native_publication(json.loads(row[0]))
            if (original.repository, original.pr, original.ref, row[1]) != (receipt.repository, receipt.pr, receipt.ref, receipt.admitted_head):
                raise BrokerError("Repair publication contradicts the original session binding")
            db.execute("UPDATE leases SET publication_receipt=? WHERE label=?", (payload, row[2]))
            db.execute("UPDATE codex_session SET repair_publication=? WHERE repair_lease=? AND repair_publication=''", (payload, row[2]))
            # Validate the entire proposed chain before committing any receipt.
            self._chain(db, original)

    @staticmethod
    def _clean_merge_session(db: sqlite3.Connection, receipt: RepairPublication) -> tuple[int, SessionPublication]:
        row = db.execute("SELECT slot,publication FROM codex_session WHERE ref=? AND publication<>'' AND json_extract(publication,'$.kind') IS NULL", (receipt.ref,)).fetchone()
        if row is None:
            raise BrokerError("No retained session for clean merge publication")
        original = SessionPublication.parse(json.loads(row[1]))
        if (receipt.repository, receipt.pr, receipt.ref) != (original.repository, original.pr, original.ref) or receipt.resulting_head in {original.head, original.source}:
            raise BrokerError("Clean merge publication contradicts the original session binding")
        return int(row[0]), original

    def clean_merge_issue(self, receipt: RepairPublication) -> int:
        if not self.continuous:
            return 0
        with sqlite3.connect(self.path) as db:
            _, original = self._clean_merge_session(db, receipt)
            return original.assignment_target

    def record_clean_merge_publication(self, receipt: RepairPublication) -> None:
        """Retain a verified controller publication solely for merge cleanup."""
        payload = json.dumps(asdict(receipt), sort_keys=True)
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT receipt FROM clean_merge_publications WHERE job=? AND incarnation=?", (receipt.job, receipt.incarnation)).fetchone()
            if prior is not None:
                if prior != (payload,):
                    raise BrokerError("Clean merge publication conflicts with its durable receipt")
                return
            slot, original = self._clean_merge_session(db, receipt)
            chain = self._chain(db, original, cleanup=True)
            db.execute(
                "INSERT INTO clean_merge_publications(slot,generation,job,incarnation,receipt) VALUES(?,?,?,?,?)",
                (slot, len(chain.history), receipt.job, receipt.incarnation, payload),
            )

    def retain_execd_token(self, lease: Lease, token: str) -> None:
        with sqlite3.connect(self.path) as db:
            if db.execute("UPDATE leases SET execd_token=? WHERE label=? AND active=1 AND execd_token=''", (token, lease.label)).rowcount != 1:
                raise BrokerError("Cannot retain the executor capability")

    def attach_repair(self, lease: Lease, publication: NativePublication, prior: Evidence, resources: ResourceProfile) -> tuple[Lease, str]:
        with resources.transaction(self.path, self.scope) as db:
            chain = self._chain(db, publication)
            row = db.execute("SELECT label, execd_token FROM leases WHERE label=? AND execd_token<>''", (chain.lifecycle,)).fetchone()
            if self.continuous and not db.execute("SELECT 1 FROM leases WHERE label=? AND json_extract(assignment,'$.original')=? AND repair_head<>'' AND disposition='claimed'", (lease.label, publication.job)).fetchone():
                raise BrokerError("Repair lease belongs to another assignment")
            if (
                prior != chain.evidence
                or row is None
                or db.execute(
                    "UPDATE leases SET sandbox_id=?,lifecycle_label=?,disposition=? WHERE label=? AND active=1 AND disposition='claimed' AND repair_head<>'' AND sandbox_id='' AND lifecycle_label='' AND prior_head=?", (prior.sandbox, row[0], self.resume_ready, lease.label, chain.head)
                ).rowcount
                != 1
            ):
                raise BrokerError("Original retained sandbox attribution or executor capability is unavailable")
            # A refusal rolls back the attachment before any resume intent is visible.
            resources.reserve(db, row[0], resume=True)
            db.execute("UPDATE leases SET disposition='reattached' WHERE label=?", (chain.accepted,))
        return replace(lease, sandbox_id=prior.sandbox, lifecycle_label=row[0]), row[1]

    def confirm_reactivation(self, lease: Lease) -> None:
        with sqlite3.connect(self.path) as db:
            if db.execute("UPDATE leases SET disposition='pending' WHERE label=? AND active=1 AND disposition='resume-pending'", (lease.label,)).rowcount != 1:
                raise BrokerError("Reactivation checkpoint unavailable")

    def active_disposition(self, lease: Lease) -> str:
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT disposition FROM leases WHERE active=1 AND label=? AND sandbox_id=? AND lifecycle_label=?", (lease.label, lease.sandbox_id, lease.lifecycle_label)).fetchone()
            if row is None:
                raise BrokerError("Containment lost the active lease")
            return row[0]

    def active_leases(self) -> list[Lease]:
        with sqlite3.connect(self.path) as db:
            issue = "issue" if self.continuous else "0"
            return [Lease(*row) for row in db.execute(f"SELECT label, recover_until, sandbox_id, lifecycle_label, {issue} FROM leases WHERE active=1")]

    def owns_active(self, lease: Lease) -> bool:
        with sqlite3.connect(self.path) as db:
            return (
                db.execute(
                    "SELECT 1 FROM leases WHERE label=? AND active=1 AND sandbox_id=? AND lifecycle_label=? AND recover_until=?",
                    (lease.label, lease.sandbox_id, lease.lifecycle_label, lease.recover_until),
                ).fetchone()
                is not None
            )

    def control_issue(self, payload: object) -> int:
        if not self.continuous:
            return 0
        data = object_response(payload)
        job = data.get("job", data.get("publication_attempt"))
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT issue FROM leases WHERE job=?", (job,)).fetchone()
            if not row:
                raise BrokerError("Unknown control assignment")
            return int(row[0])

    def active(self) -> Lease | None:
        rows = self.active_leases()
        if len(rows) > 1:
            raise BrokerError("An exact active lease is required")
        return rows[0] if rows else None

    def bind(self, lease: Lease, sandbox_id: str) -> Lease:
        with sqlite3.connect(self.path) as db:
            # Fresh allocation and lost-create discovery must never adopt a retained sibling.
            bound = db.execute(
                "UPDATE leases SET sandbox_id=? WHERE label=? AND active=1 AND sandbox_id='' AND disposition IN ('pending','legacy') " "AND NOT EXISTS (SELECT 1 FROM leases WHERE sandbox_id=?)",
                (sandbox_id, lease.label, sandbox_id),
            )
            if bound.rowcount != 1:
                raise BrokerError("Fixture lease changed or sandbox was already bound")
        return replace(lease, sandbox_id=sandbox_id)

    def authorize_retention(self, lease: Lease, ack: str) -> None:
        with sqlite3.connect(self.path) as db:
            if db.execute("UPDATE leases SET disposition='retain-authorized', normal_ack=? WHERE label=? AND sandbox_id=? AND active=1 AND disposition='pending'", (ack, lease.label, lease.sandbox_id)).rowcount != 1:
                raise BrokerError("Cannot record accepted retention intent")

    def retention_authorized(self, lease: Lease) -> bool:
        with sqlite3.connect(self.path) as db:
            # A pre-upgrade confirmed handoff can only authorize retention on restart.
            return db.execute("SELECT disposition FROM leases WHERE label=? AND sandbox_id=? AND active=1 AND normal_ack<>''", (lease.label, lease.sandbox_id)).fetchone() in {("retain-authorized",), ("delete-authorized",)}

    def accepted_repair(self, receipt: dict[str, object]) -> bool:
        args = (receipt["job_id"], receipt["execution_incarnation"], receipt["source_commit"], receipt["ack"])
        scope = " AND json_extract(assignment,'$.digest')=?" if self.continuous else ""
        with sqlite3.connect(self.path) as db:
            retained = db.execute(
                "SELECT 1 FROM leases WHERE job=? AND incarnation=? AND repair_head=? AND normal_ack=? " "AND generation>0 AND native_turn<>'' AND active=0 AND disposition='accepted-retained'" + scope,
                (*args, receipt["admission_digest"]) if self.continuous else args,
            ).fetchone()
            if retained or not self.continuous:
                return retained is not None
            return (
                db.execute(
                    """SELECT 1 FROM leases l JOIN codex_session s ON s.lease_label=l.label AND s.sandbox=l.sandbox_id
                   WHERE l.job=? AND l.incarnation=? AND json_extract(l.assignment,'$.source')=? AND l.normal_ack=?
                   AND json_extract(l.assignment,'$.digest')=? AND l.issue=-s.pr_target AND s.pr_target>0
                   AND s.job=l.job AND s.incarnation=l.incarnation AND s.thread<>'' AND s.turn<>''
                   AND l.repair_head='' AND l.generation=0 AND l.lifecycle_label='' AND l.active=0 AND l.disposition='accepted-retained'""",
                    (*args, receipt["admission_digest"]),
                ).fetchone()
                is not None
            )

    def retire_paused(self, lease: Lease, resources: ResourceProfile, *, expected: str) -> None:
        """Release CPU only for the current, confirmed paused owner."""
        success = expected in {"retain-authorized", "delete-authorized"}
        if not success and expected not in {"pending", self.resume_ready, "legacy"}:
            raise BrokerError("Cannot retire an unresolved sandbox operation")
        with resources.transaction(self.path, self.scope) as db:
            # A disposition without its durable ACK grants no publication authority.
            retired = db.execute(
                "UPDATE leases SET active=0,disposition=CASE WHEN ? AND normal_ack<>'' THEN 'accepted-retained' ELSE 'retained' END WHERE label=? AND sandbox_id=? AND sandbox_id<>'' AND lifecycle_label=? AND active=1 AND disposition=? RETURNING disposition",
                (success, lease.label, lease.sandbox_id, lease.lifecycle_label, expected),
            ).fetchone()
            if retired is None:
                raise BrokerError("Containment no longer owns the pending lease")
            resources.paused(db, lease.lifecycle_label or lease.label)
            if lease.issue < 0 and not lease.lifecycle_label:
                # Release the PR reservation with the pause checkpoint. Keep the
                # sibling, its memory booking and the exact merge-cleanup identity.
                terminal = "pending" if retired == ("accepted-retained",) else "refused"
                db.execute("UPDATE codex_session SET pr_terminal='retired' WHERE lease_label=? AND pr_target=? AND sandbox=? AND pr_terminal=?", (lease.label, -lease.issue, lease.sandbox_id, terminal))
            if not lease.lifecycle_label or retired == ("accepted-retained",):
                return
            db.execute(
                """UPDATE leases SET disposition='accepted-retained' WHERE sandbox_id=? AND active=0 AND disposition='reattached' AND normal_ack<>''
                   AND EXISTS (SELECT 1 FROM codex_session s JOIN leases origin ON origin.label=s.lease_label
                               JOIN leases failed ON failed.label=? AND failed.generation=0
                               WHERE s.sandbox=leases.sandbox_id AND s.lease_label=? AND s.publication<>'' AND origin.execd_token<>''
                               AND ((s.used=0 AND leases.label=s.lease_label)
                                    OR (s.used>0 AND leases.generation=s.used AND leases.lifecycle_label=s.lease_label AND leases.publication_receipt<>'')))
                   AND NOT EXISTS (SELECT 1 FROM merge_cleanup WHERE sandbox=leases.sandbox_id)""",
                (lease.sandbox_id, lease.label, lease.lifecycle_label),
            )


@dataclass(frozen=True)
class FileIdentity:
    mode: str
    size: int
    digest: str


def _file_identity(name: str, record: object) -> FileIdentity:
    if not valid_path(name) or not isinstance(record, list) or len(record) != 3:
        raise BrokerError("Sandbox snapshot contains invalid path metadata")
    mode, size, digest = record
    if not isinstance(mode, str) or mode not in TREE_LEAF_MODES or type(size) is not int or size < 0:
        raise BrokerError("Sandbox snapshot contains an unsupported file identity")
    if mode == "160000":
        if (size, digest) != (0, ""):
            raise BrokerError("Sandbox snapshot has an invalid submodule placeholder")
    elif not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise BrokerError("Sandbox snapshot contains an invalid digest")
    return FileIdentity(mode, size, digest)


def _validate_snapshot(files: dict[str, FileIdentity]) -> dict[str, FileIdentity]:
    if any(str(parent) in files for name in files for parent in PurePosixPath(name).parents):
        raise BrokerError("Sandbox snapshot contains overlapping paths")
    return files


class SnapshotRecords:
    def __init__(self) -> None:
        self.files: dict[str, FileIdentity] = {}
        self.pending = ""
        self.previous = ""
        self.ended = False

    def feed(self, text: str) -> None:
        for part in text.splitlines(keepends=True):
            self.pending += part
            if len(self.pending) > 32768 or self.ended:
                raise BrokerError("Invalid snapshot record framing")
            if not part.endswith("\n"):
                continue
            record = json.loads(self.pending)
            self.pending = ""
            if record is None:
                self.ended = True
                continue
            if not isinstance(record, list) or len(record) != 2 or not isinstance(name := record[0], str) or name <= self.previous:
                raise BrokerError("Invalid snapshot record ordering")
            self.files[name] = _file_identity(name, record[1])
            self.previous = name

    def finish(self) -> dict[str, FileIdentity]:
        if not self.ended or self.pending:
            raise BrokerError("Snapshot is missing its terminal record")
        return _validate_snapshot(self.files)


async def _snapshot_records(execd: Execd, argv: list[str], *, uid: int) -> dict[str, FileIdentity]:
    records = SnapshotRecords()
    await execd.snapshot(argv, records.feed, uid=uid)
    return records.finish()


def _changes(before: dict[str, FileIdentity], after: dict[str, FileIdentity], *, allow_empty: bool = False) -> dict[str, FileIdentity | None]:
    result: dict[str, FileIdentity | None] = {}
    for name in sorted(before.keys() | after.keys()):
        original = before.get(name)
        entry = after.get(name)
        if original == entry:
            continue
        if (original and original.mode not in REGULAR_MODES) or (entry and entry.mode not in REGULAR_MODES):
            raise BrokerError("Sandbox changed a symlink or submodule path")
        result[name] = entry
    if not result and not allow_empty:
        raise BrokerError("Sandbox result has no file changes")
    if any(str(parent) in result for name in result for parent in PurePosixPath(name).parents):
        raise BrokerError("Sandbox changes overlap an edited parent path")
    return result


async def _read_changes(execd: Execd, command: list[str], changes: dict[str, FileIdentity | None], spool: BinaryIO) -> None:
    """Stage verified file records privately for the provisional handoff."""
    for name, entry in changes.items():
        header = json.dumps({"path": name, "size": entry.size, "digest": entry.digest, "executable": entry.mode == "100755"} if entry else {"path": name, "delete": True}).encode()
        spool.write(struct.pack("!I", len(header)))
        spool.write(header)
        if entry is None:
            continue
        digest = hashlib.sha256()
        for offset in range(0, entry.size, 256 * 1024):
            length = min(256 * 1024, entry.size - offset)
            output = await execd.command([*command, json.dumps([name, offset, length])], uid=0, limit=512 * 1024)
            encoded = json.loads("".join(output.splitlines()))
            if not isinstance(encoded, str):
                raise BrokerError("Invalid sparse result chunk")
            decoded = base64.b64decode(encoded, validate=True)
            if len(decoded) != length:
                raise BrokerError("Sandbox sparse result disagrees with the verified file size")
            spool.write(decoded)
            digest.update(decoded)
        if digest.hexdigest() != entry.digest:
            raise BrokerError("Sandbox sparse result disagrees with the verified file digest")
    spool.write(struct.pack("!I", 0))
    spool.seek(0)


def _append_evidence(path: Path, record: dict[str, object]) -> None:
    output = os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600), "a", encoding="utf-8")
    try:
        output.write(json.dumps(record, ensure_ascii=True) + "\n")
        output.flush()
        os.fsync(output.fileno())
    except BaseException:
        with suppress(OSError):
            output.close()
        raise
    output.close()
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class Broker:
    def __init__(self, settings: Settings, client: httpx.AsyncClient, lifecycle: SandboxAPI, journal: LeaseJournal, *, turn_runner: Callable[..., Awaitable[str]] | None = None) -> None:
        self.settings = settings
        self.client = client
        self.lifecycle = lifecycle
        self.journal = journal
        self.turn_runner = turn_runner
        self.busy = False
        if settings.continuous != journal.continuous:
            raise BrokerError("Incompatible OpenSandbox journal mode")
        self.operations: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.payload = Path(opensandbox_broker_payload.__file__).read_text(encoding="utf-8")

    def _receipt_directory(self, lease: Lease) -> Path:
        directory = self.settings.closed_bridge_receipts
        assert directory is not None
        if not self.settings.continuous:
            return directory
        original = lease.lifecycle_label or lease.label
        if not re.fullmatch("[0-9a-f]{32}", original):
            raise BrokerError("Invalid original attachment label")
        return directory / original

    def _request_directory(self, lease: Lease) -> Path:
        if not self.settings.continuous:
            return self.settings.state
        return self.settings.state / self._receipt_directory(lease).name

    async def _reserve_network(self, lease: Lease) -> None:
        directory = self._request_directory(lease)
        directory.mkdir(mode=0o700)
        with sqlite3.connect(self.journal.path) as db:
            request = network_request(db, self.settings, lease.label)
        log = directory / "network-request.jsonl"
        _append_evidence(log, request)
        original = log.lstat()
        deadline = time.monotonic_ns() + _NETWORK_REQUEST_NS

        def require_fresh() -> None:
            current = log.lstat()
            if not stat.S_ISREG(current.st_mode) or not os.path.samestat(original, current) or (current.st_mtime_ns, current.st_ctime_ns) != (original.st_mtime_ns, original.st_ctime_ns):
                raise BrokerError("Changed network reservation request")
            now = time.time_ns()
            if not 0 <= now - original.st_mtime_ns <= _NETWORK_REQUEST_NS or original.st_ctime_ns > now or time.monotonic_ns() > deadline:
                raise TimeoutError("Network reservation request expired")

        while True:
            require_fresh()
            try:
                assignment_network(self.journal.path, self.settings, self._receipt_directory(lease), reserve=True)
            except FileNotFoundError:
                await asyncio.sleep(0.25)
                continue
            # A final read or SQLite commit can straddle expiry. Keep any
            # committed pin spent and let ordinary unsent cleanup settle it.
            require_fresh()
            return

    async def _request_repair_attachment(self, lease: Lease) -> str:
        settings = self.settings
        original, digest = await self._closed_bridge_attachment(lease, "Running")
        generation = secrets.token_hex(16)
        if settings.continuous:
            with sqlite3.connect(self.journal.path) as db:
                db.execute("INSERT INTO network_phases(lease,generation) VALUES(?,?)", (lease.label, generation))
        _append_evidence(
            self._request_directory(lease) / "closed-bridge-repair-request.jsonl",
            {
                **original,
                "original_digest": digest,
                "repair_lease": lease.label,
                "repair_generation": generation,
            },
        )
        return generation

    async def _closed_bridge_attachment(self, lease: Lease, state: str, *, fresh: bool = False) -> tuple[dict[str, object], str]:
        settings = self.settings
        assert settings.closed_bridge_receipts is not None
        directory = self._receipt_directory(lease)
        network, subnet = settings.closed_bridge_network, settings.closed_bridge_subnet
        if settings.continuous:
            route = assignment_network(self.journal.path, settings, directory)
            network, subnet = route.network, route.subnet
        receipt, digest = load_attachment(directory, network, subnet)
        await verify_attachment(self.lifecycle, receipt, lease.sandbox_id, lease.lifecycle_label or lease.label, settings.image, state)
        if not fresh or not settings.continuous:
            self.journal.bind_closed_bridge(lease, digest, fresh=fresh)
        return receipt, digest

    async def _closed_bridge_address(self, lease: Lease, state: str, *, fresh: bool = False, generation: str = "") -> str:
        directory = self._receipt_directory(lease)
        receipt, digest = await self._closed_bridge_attachment(lease, state, fresh=fresh)
        phase_digest = digest
        if generation:
            phase_digest = load_repair_attachment(directory, receipt, digest, lease.label, generation)
        if self.settings.continuous:
            if state == "Paused":
                # A retained proof cannot authorize a new resume or removal.
                nonce = secrets.token_hex(16)
                with sqlite3.connect(self.journal.path) as db:
                    request = topology_request(db, lease, state, nonce)
                _append_evidence(self._request_directory(lease) / "closed-bridge-paused-request.jsonl", request)
                async with asyncio.timeout(20):
                    while True:
                        try:
                            verify_topology(self.journal.path, directory, self.settings, lease, state, nonce, receipt, digest, digest)
                            break
                        except FileNotFoundError:
                            await asyncio.sleep(0.25)
                await self._closed_bridge_attachment(lease, state)
            else:
                if bool(lease.lifecycle_label) != bool(generation):
                    raise BrokerError("Missing or foreign network generation")
                verify_topology(self.journal.path, directory, self.settings, lease, state, generation or lease.label, receipt, digest, phase_digest)
                if fresh:
                    self.journal.bind_closed_bridge(lease, digest, fresh=True)
        if generation:
            self.journal.bind_repair_attachment(lease, generation, phase_digest)
        return str(receipt["ip"])

    async def _cleanup(self, lease: Lease, *, success: bool = False) -> bool:
        disposition = self.journal.active_disposition(lease)
        if not lease.sandbox_id:
            if self.journal.retire_unsent(lease, self.settings.resources):
                return False
            identifier = await self.lifecycle.find(lease.label)
            if not identifier:
                raise BrokerError("Creation outcome unresolved; verify lease discovery before operator reconciliation")
            lease = self.journal.bind(lease, identifier)
        if success != self.journal.retention_authorized(lease):
            raise BrokerError("Accepted retention lacks durable acknowledgment")
        label = lease.lifecycle_label or lease.label
        if disposition == self.journal.resume_ready:
            # No resume was authorized. Recover only the original paused
            # sibling, without issuing a lifecycle mutation to establish it.
            await self.lifecycle.require_auth()
            if await self.lifecycle.lease_state(lease.sandbox_id, self.settings.image, label) != "Paused":
                raise BrokerError("Unsent repair lacks verified paused ownership")
        elif self.settings.closed_bridge_receipts is not None:
            state = await self.lifecycle.lease_state(lease.sandbox_id, self.settings.image, label)
            if state != "Paused":
                if state != "Running":
                    raise BrokerError("Closed-bridge pause awaits exact lifecycle readback")
                self.journal.reserve_closed_bridge_pause(lease)
                await self.lifecycle.pause(lease.sandbox_id, self.settings.image, label)
        else:
            await self.lifecycle.pause(lease.sandbox_id, self.settings.image, label)
        if disposition == "resume-pending":
            raise BrokerError("Retained sandbox resume requires operator reconciliation")
        self.journal.retire_paused(lease, self.settings.resources, expected=disposition)
        logger.info("OpenSandbox retained paused sandbox {} for lease {} (accepted={})", lease.sandbox_id, lease.label, success)
        return success

    async def _reconcile_merge_cleanup(self) -> None:
        for pending in self.journal.pending_cleanups():
            await self._cleanup_merged(pending)

    async def _cleanup_merged(self, pending: tuple[str, str, str]) -> None:
        identifier, label, stage = pending
        try:
            async with asyncio.timeout(25):
                await self.lifecycle.require_auth()
                state = await self.lifecycle.lease_state(identifier, self.settings.image, label, allow_absent=True)
                if state is None:
                    self.journal.checkpoint_merge_cleanup(label, stage, "deleted", self.settings.resources)
                elif stage == "pending" and state == "Paused":
                    if self.settings.closed_bridge_receipts is not None:
                        await self._closed_bridge_address(Lease(label, 0, identifier), "Paused")
                    self.journal.checkpoint_merge_cleanup(label, "pending", "quarantined", self.settings.resources)
                    await self.lifecycle.remove(identifier)
                    self.journal.checkpoint_merge_cleanup(label, "quarantined", "deleted", self.settings.resources)
        except (BrokerError, httpx.HTTPError, OSError, ValueError, TimeoutError, sqlite3.Error, RecursionError):
            logger.warning("Merged OpenSandbox sibling cleanup awaits reconciliation")

    async def reconcile(self) -> None:
        # Startup owns the exclusive broker process lock. A live turn in this
        # process holds its Issue lock through handoff and containment.
        for lease in self.journal.active_leases():
            lock = self.operations[lease.issue]
            if not lock.locked():
                async with lock:
                    # A later lease in the snapshot may have finished while
                    # another Issue was awaiting lifecycle readback.
                    if self.journal.owns_active(lease):
                        await self._try_cleanup(lease, success=self.journal.retention_authorized(lease))
        await self._reconcile_merge_cleanup()

    async def sweep(self) -> None:
        while True:
            await self.reconcile()
            await asyncio.sleep(5)

    async def _try_cleanup(self, lease: Lease, *, success: bool = False) -> bool:
        try:
            async with asyncio.timeout(25):
                return await self._cleanup(lease, success=success)
        except (httpx.HTTPError, BrokerError, ValueError, sqlite3.Error, TimeoutError) as exc:
            logger.warning("OpenSandbox containment pending for lease {} sandbox {} ({})", lease.label, lease.sandbox_id or "unknown", str(exc) if isinstance(exc, BrokerError) else type(exc).__name__)
            return False

    async def _run(self, request: FixtureRequest, spool: BinaryIO, pack: BinaryIO, handoff: Callable[[dict[str, object]], Awaitable[str]] | None = None, *, on_started: Callable[[str], Awaitable[None]] | None = None) -> dict[str, object]:
        lock = self.operations[request.assignment_target if self.settings.continuous else 0]
        if lock.locked():
            if request.assignment_target < 0:
                raise BrokerError("OpenSandbox PR already has an active operation")
            raise BrokerError("OpenSandbox Issue already has an active operation")
        async with lock:
            settings = self.settings
            progress = ExecutionProgress(on_started=on_started)
            if settings.retain_codex_session and request.repair:
                progress.prior = self.journal.available_session(request.repair.publication)
            revision = request.execution_revision(self.settings)
            lease = self.journal.claim(request, settings.job_seconds)
            evidence = settings.state / f"{lease.label}.jsonl"
            outcome = "interrupted"
            refusal = ""
            complete = False
            ack = ""
            identity = {"protocol": _PROTOCOL, "job_id": request.job_id, "execution_incarnation": request.incarnation, "source_commit": revision, "image": settings.image}
            if request.admission:
                identity["admission_digest"] = request.digest
            rejection: ProtectedHarnessChanged | None = None
            generation = ""
            try:
                async with asyncio.timeout(settings.job_seconds):
                    _append_evidence(evidence, {"type": "resource_request", **settings.resources.limits})
                    await self.lifecycle.require_auth()
                    if request.repair is not None and progress.prior is not None:
                        lease, token = self.journal.attach_repair(lease, request.repair.publication, progress.prior, settings.resources)
                        identifier = lease.sandbox_id
                        if settings.closed_bridge_receipts is not None:
                            await self._closed_bridge_address(lease, "Paused")
                        self.journal.begin_resume(lease, settings.resources)
                        await self.lifecycle.resume(identifier, settings.image, lease.lifecycle_label)
                        self.journal.confirm_reactivation(lease)
                        if settings.closed_bridge_receipts is not None:
                            progress.stage = "repair-attachment"
                            generation = await self._request_repair_attachment(lease)
                    else:
                        self.journal.prepare_create(lease, settings.resources)
                        token = secrets.token_urlsafe(32)
                        verifier = hashlib.sha256(token.encode()).hexdigest()
                        if settings.continuous:
                            progress.stage = "network-reservation"
                            await self._reserve_network(lease)
                        self.journal.begin_create(lease, request, settings.resources, durable=settings.retain_codex_session)
                        identifier = await self.lifecycle.create(settings.image, lease.label, verifier, None, settings.resources)
                        lease = self.journal.bind(lease, identifier)
                        if settings.retain_codex_session:
                            self.journal.retain_execd_token(lease, token)
                        await self.lifecycle.wait_ready(identifier, settings.image, lease.label)
                        if settings.closed_bridge_receipts is not None:
                            native = await self.lifecycle._json("GET", "/" + identifier, 200)
                            created = native.get("createdAt")
                            if (
                                not isinstance(created, str)
                                or not created
                                or native.get("id") != identifier
                                or object_response(native.get("metadata")).get("autocoder-lease") != lease.label
                                or object_response(native.get("image")).get("uri") != settings.image
                                or object_response(native.get("status")).get("state") != "Running"
                            ):
                                raise BrokerError("Closed-bridge lifecycle creation identity is unavailable")
                            network, subnet = settings.closed_bridge_network, settings.closed_bridge_subnet
                            if settings.continuous:
                                route = assignment_network(self.journal.path, settings, self._receipt_directory(lease))
                                network, subnet = route.network, route.subnet
                            _append_evidence(
                                self._request_directory(lease) / "closed-bridge-request.jsonl",
                                {
                                    "sandbox": identifier,
                                    "label": lease.label,
                                    "image": settings.image,
                                    "created_at": created,
                                    "network": network,
                                    "subnet": subnet,
                                },
                            )
                    if settings.closed_bridge_receipts is None:
                        command_endpoint = await self.lifecycle.endpoint(identifier, EXECD_PORT)
                        allocated = await self.lifecycle.endpoint(identifier, EXEC_SERVER_PORT)
                        if command_endpoint.split("/")[0] == allocated:
                            raise BrokerError("OpenSandbox returned overlapping data-plane allocations")
                        execd = Execd(self.client, command_endpoint, token)
                        await execd.require_auth()
                        await self._implement(execd, int(allocated.split(":")[1]), request, lease, spool, pack, progress)
                    else:
                        while True:
                            try:
                                host = await self._closed_bridge_address(lease, "Running", fresh=request.repair is None, generation=generation)
                                break
                            except FileNotFoundError:
                                await asyncio.sleep(0.25)

                        async def authorize() -> str:
                            return await self._closed_bridge_address(lease, "Running", generation=generation)

                        async def guard(request: httpx.Request) -> None:
                            if (request.url.scheme, request.url.host, request.url.port) != ("http", await authorize(), EXECD_PORT):
                                raise BrokerError("Closed-bridge Execd request escaped its admitted route")

                        async with httpx.AsyncClient(timeout=httpx.Timeout(12, read=20), trust_env=False, follow_redirects=False, event_hooks={"request": [guard]}) as data_client:
                            execd = Execd(data_client, f"{host}:{EXECD_PORT}", token)
                            await execd.require_auth()
                            await self._implement(execd, EXEC_SERVER_PORT, request, lease, spool, pack, progress, executor_host=host, authorize_executor=authorize)
                progress.stage = "handoff"
                if handoff is None:
                    raise BrokerError("No authenticated artifact handoff")
                if settings.retain_codex_session and progress.native is None:
                    raise BrokerError("Native session did not supply completed history")
                if progress.native is not None:
                    # A refusal never publishes its tentative edits.
                    same_head = progress.no_change or (request.assignment_target < 0 and (progress.output == "NO_CHANGE" or progress.output.strip() == "CANNOT_FIX"))
                    if request.repair:
                        self.journal.complete_repair(request.repair.publication, progress.native, lease, no_change=same_head)
                    else:
                        self.journal.complete_session(request, lease, progress.native, terminal_pr=bool(request.pr_number and same_head))
                terminal_outcome = "verified"
                if progress.output.strip() == "CANNOT_FIX":
                    terminal_outcome = "cannot_fix"
                elif request.assignment_target < 0 and progress.output == "NO_CHANGE" and not progress.no_change:
                    terminal_outcome = "contradictory_no_change"
                elif progress.no_change and request.allow_empty_repair:
                    terminal_outcome = "no_change" if progress.output == "NO_CHANGE" else "cannot_fix"
                _append_evidence(evidence, {"type": "terminal", "outcome": terminal_outcome, "stage": progress.stage, "deleted": False})
                ack = await handoff({**identity, "uid": JOB_UID, "status": "provisional", "cleanup_confirmed": False, "turn_completed": True, "output": progress.output, **({"durable_session": True} if progress.native is not None else {})})
                self.journal.authorize_retention(lease, ack)
                complete = True
                outcome = terminal_outcome
            except ThreadStartRefused as exc:
                outcome = "provider_refused"
                refusal = str(exc)
                if request.pr_number:
                    self.journal.record_start_refusal(request, lease)
                logger.warning("OpenSandbox lease {}: {}", lease.label, refusal)
            except TimeoutError:
                outcome = "timeout"
                logger.warning("OpenSandbox lease {} timed out (stage={})", lease.label, progress.stage)
            except ResourceError as exc:
                outcome = "resource_unavailable"
                refusal = str(exc)
                logger.warning("OpenSandbox lease {} resource refusal ({})", lease.label, refusal)
            except ProtectedHarnessChanged as exc:
                rejection = exc
                outcome = "protected_harness_changed"
            except (BrokerError, httpx.HTTPError, OSError, ValueError, RecursionError, sqlite3.Error, asyncio.IncompleteReadError) as exc:
                outcome = "failed"
                logger.warning("OpenSandbox execution failed for lease {} ({})", lease.label, str(exc) if isinstance(exc, BrokerError) else type(exc).__name__)
            finally:
                # This uses the independent trusted API, including after a lost
                # create response. An unconfirmed result stays journaled for sweep.
                cleaned = await self._try_cleanup(lease, success=complete)
                try:
                    _append_evidence(evidence, {"type": "cleanup" if complete else "terminal", "outcome": outcome, "stage": progress.stage, "deleted": False, **({"retained": cleaned} if complete else {}), **({"reason": refusal} if refusal else {})})
                except OSError:
                    logger.warning("OpenSandbox terminal evidence write failed for lease {}", lease.label)
            if rejection is not None:
                names = json.dumps([path[:200] for path in rejection.paths[:8]], ensure_ascii=True)
                logger.warning(
                    "OpenSandbox rejected lease {} (reason=protected_harness_changed cleanup_confirmed={} affected_count={} affected_paths={})",
                    lease.label,
                    cleaned,
                    len(rejection.paths),
                    names,
                )
            if complete:
                return {**identity, "status": "completed", "cleanup_confirmed": cleaned, "ack": ack}
            if outcome == "provider_refused" and request.pr_number:
                return start_refusal_frame(identity, paused=self.journal.retired_start_refusal(identity))
            return {**identity, "status": "failed", "cleanup_confirmed": False, "uid": None, "turn_completed": False}

    async def _verify_dependency_stock(self, execd: Execd, command: list[str]) -> tuple[str, dict[str, str]] | None:
        settings = self.settings
        if not settings.stock_runtime_image:
            return None
        try:
            pattern = dependency_stock_policy(settings.repository)
        except ValueError as exc:
            raise BrokerError(str(exc)) from exc
        observed = object_response(json.loads(await execd.command(command, uid=0, limit=32768)))
        metadata = object_response(observed.get("attestation"))
        manifests = object_response(metadata.get("manifests"))
        if not manifests or any(not valid_path(path) or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) for path, digest in manifests.items()):
            raise BrokerError("Prepared stock lacks exact admitted dependency inputs")
        actual = DependencyStockKey(
            settings.repository,
            settings.stock_runtime_image,
            settings.stock_context_digest,
            str(observed.get("architecture")),
            tuple(sorted((path, str(digest)) for path, digest in manifests.items())),
        )
        expected = DependencyStockKey(
            str(metadata.get("repository")),
            str(metadata.get("runtime_image")),
            str(metadata.get("context_digest")),
            str(metadata.get("architecture")),
            tuple(sorted((path, str(digest)) for path, digest in manifests.items())),
        )
        if prepared_stock_image(actual, {expected: settings.image}) != settings.image:
            raise BrokerError("Prepared stock dependency or runtime identity changed")
        return pattern, {path: str(digest) for path, digest in manifests.items()}

    async def _implement(self, execd: Execd, port: int, request: FixtureRequest, lease: Lease, spool: BinaryIO, pack: BinaryIO, progress: ExecutionProgress, *, executor_host: str | None = None, authorize_executor: Callable[[], Awaitable[str]] | None = None) -> None:
        evidence = self.settings.state / f"{lease.label}.jsonl"
        checks = ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin", "/usr/bin/python3", "-I", "-S", "-c", self.payload, "resources", "/", request.execution_revision(self.settings), ""]

        def unavailable(phase: str, reason: str) -> None:
            # Never persist exception text or invent counters for a missing read.
            try:
                _append_evidence(evidence, {"type": "cgroup_unavailable", "phase": phase, "reason": reason})
            except OSError:
                logger.warning("OpenSandbox lease {} could not record unavailable cgroup evidence (phase={} reason={})", lease.label, phase, reason)

        async def sample(phase: str) -> tuple[int, int]:
            try:
                raw = json.loads(await execd.command(checks, uid=0, limit=512, seconds=5))
            except asyncio.CancelledError:
                unavailable(phase, "cancelled")
                raise
            except (BrokerError, httpx.HTTPError, OSError, ValueError, RecursionError) as exc:
                unavailable(phase, "readback_failed")
                raise ResourceError("Sandbox cgroup readback unavailable") from exc
            if not isinstance(raw, list) or len(raw) != 5 or any(type(n) is not int or not 0 <= n < 2**64 for n in raw):
                unavailable(phase, "invalid_readback")
                raise ResourceError("Invalid sandbox cgroup readback")
            quota, period, memory, oom, kills = raw
            _append_evidence(evidence, {"type": "cgroup", "phase": phase, "quota": quota, "period": period, "memory_bytes": memory, "oom": oom, "oom_kill": kills})
            profile = self.settings.resources
            if not period or quota != profile.cpu * period or memory != profile.memory_gib << 30:
                raise ResourceError("Effective sandbox CPU or memory contradicts the admitted profile")
            return oom, kills

        before = await sample("before")
        try:
            await self._workload(execd, port, request, lease, spool, pack, progress, executor_host=executor_host, authorize_executor=authorize_executor)
        except asyncio.CancelledError:
            # Lease expiry also arrives here as cancellation. Leave conversion
            # to asyncio.timeout and containment to _run without another RPC.
            unavailable("after", "cancelled")
            raise
        except Exception as exc:
            # Keep harness rejections and timeouts distinct, even with memory pressure.
            try:
                after = await sample("after")
            except (ResourceError, OSError):
                logger.warning("OpenSandbox lease {} final resource readback unavailable", lease.label)
            else:
                if after != before and isinstance(exc, BrokerError) and not isinstance(exc, ProtectedHarnessChanged):
                    raise ResourceError("Sandbox OOM counters changed during failed execution") from exc
            raise
        if await sample("after") != before:
            raise ResourceError("Sandbox OOM counters changed during execution")

    async def _workload(self, execd: Execd, port: int, request: FixtureRequest, lease: Lease, spool: BinaryIO, pack: BinaryIO, progress: ExecutionProgress, *, executor_host: str | None = None, authorize_executor: Callable[[], Awaitable[str]] | None = None) -> None:
        progress.stage = "prepare"
        root = f"/tmp/ac-{lease.label}"
        cwd = root + "/checkout"
        revision = request.execution_revision(self.settings)
        disposable = json.dumps(sorted(DISPOSABLE_DIRECTORY_NAMES))
        clean = ["/usr/bin/env", "-i", "PATH=/usr/bin:/bin"]
        non_root = [*clean, "/usr/bin/setpriv", "--no-new-privs"]
        python = ["/usr/bin/python3", "-I", "-S", "-c", self.payload]
        fixed = [*non_root, *python]
        if self.settings.retain_codex_session:
            marker_mode = "verify-instance" if lease.lifecycle_label else "seal-instance"
            await execd.command([*clean, *python, marker_mode, root, revision, lease.lifecycle_label or lease.label], uid=0)
        await execd.command([*fixed, "init", root, revision, ""])
        await execd.upload_source(root + "/source.pack", pack)
        stock = await self._verify_dependency_stock(execd, [*clean, *python, "dependency-stock", root, revision, ""])
        mode, argument = "prepare", disposable
        successor = request.repair if request.repair and request.repair.successor_tree else None
        predecessor = successor.successor_parent if successor else ""
        if request.merge_tree:
            mode = "prepare-conflict"
            argument = json.dumps([json.loads(disposable), predecessor, successor.successor_tree if successor else "", stock, request.merge_tree])
        elif stock is not None:
            mode = "prepare-stock"
            argument = json.dumps([json.loads(disposable), *stock, predecessor, successor.successor_tree if successor else ""])
        elif successor:
            mode = "prepare-successor"
            argument = json.dumps([json.loads(disposable), predecessor, successor.successor_tree])
        before = await _snapshot_records(execd, [*fixed, mode, root, revision, argument], uid=JOB_UID)
        settings = self.settings
        if request.repair or request.pr_number:
            settings = replace(settings, test_case=settings.repair_test_case, test_protect=(*settings.test_protect, settings.test_case))
        elif settings.retain_codex_session:
            settings = replace(settings, test_protect=(*settings.test_protect, settings.repair_test_case))
        test_logs = settings.disposable_test_logs
        _check_test_log_source(test_logs, before)
        if test_logs:
            logger.info("OpenSandbox lease {} excludes declared untracked test logs {}", lease.label, json.dumps(test_logs))
        harness = {settings.test_script or "scripts/test.sh", settings.test_case, *settings.test_args, *settings.test_protect}
        if stock is not None:
            if any(path not in before or before[path].digest != digest for path, digest in stock[1].items()):
                raise BrokerError("Materialized dependency inputs differ from prepared stock")
            harness.update(stock[1])
        if any(name not in before or before[name].mode not in REGULAR_MODES for name in harness):
            raise BrokerError("Pinned checkout has no regular configured test harness")
        try:
            native = json.loads(await execd.command([*fixed, "codex-distribution", root, revision, ""], seconds=8, limit=4096))
        except (BrokerError, ValueError) as exc:
            raise BrokerError("Remote Codex distribution readiness failed") from exc
        if not isinstance(native, str) or not native.startswith("/") or not valid_path(native[1:]):
            raise BrokerError("Remote Codex distribution did not identify its native executable")
        binary = [*non_root, native]
        version = codex_version(await execd.command([*binary, "--version"], seconds=5))
        logger.info("OpenSandbox executor reports {}", version)
        if version != settings.controller_version:
            raise BrokerError("OpenSandbox executor release differs from the selected controller release")
        require_codex_options(await execd.command([*binary, "exec-server", "--help"], seconds=5), "--listen", "--ws-auth", "--ws-token-sha256")
        test = [*fixed, "test", root, revision, settings.test_case]
        if settings.test_script:
            profile = json.dumps([settings.test_script, [settings.test_case, *settings.test_args], settings.test_seconds, settings.server_test_files_only, settings.image_test_env])
            test = [*fixed, "profile-test", root, revision, profile]

        async def run_test() -> str:
            if settings.test_script:
                return await execd.command(test, seconds=settings.test_seconds + 5)
            return await execd.command(test)

        guard = [*clean, *python]
        tracked_disposable = [name for name in before if DISPOSABLE_DIRECTORY_NAMES.intersection(PurePosixPath(name).parts)]
        gitlinks = [name for name, entry in before.items() if entry.mode == "160000"]
        policy_digest = hashlib.sha256()
        with TemporaryFile(dir=self.settings.state) as policy:
            for index, names in enumerate((sorted(DISPOSABLE_DIRECTORY_NAMES), tracked_disposable, gitlinks, test_logs)):
                for name in names:
                    line = json.dumps([index, name]).encode() + b"\n"
                    policy.write(line)
                    policy_digest.update(line)
            policy.seek(0)
            await execd.upload_source(root + "/scan-policy", policy)
        collect = [*guard, "collect", root, revision, policy_digest.hexdigest()]

        async def setup(expected: dict[str, FileIdentity]) -> None:
            if settings.image_test_setup:
                await execd.command([*fixed, "image-test-setup", root, revision, ""])
                if await _snapshot_records(execd, collect, uid=0) != expected:
                    raise BrokerError("Image test setup changed the verified checkout")

        progress.stage = "baseline"
        await setup(before)
        if self.settings.require_failing_baseline:
            if (await run_test()).strip() != "1":
                raise BrokerError("Fixture baseline did not produce the expected failing test exit")
            if await _snapshot_records(execd, collect, uid=0) != before:
                raise BrokerError("Fixture baseline test modified the source snapshot")
        # Native Codex rejects helper setup under the system temp directory.
        # This new home contains no login or configuration from the image.
        executor_home = f"/home/node/.autocoder-{lease.label}"
        try:
            await execd.command([*fixed, "executor-home", root, revision, executor_home])
        except BrokerError as exc:
            raise BrokerError("Could not prepare the private executor home under /home/node as UID 1000") from exc
        progress.stage = "executor-start"
        bearer = secrets.token_urlsafe(32)
        try:
            command_id = await execd.start_background(
                [
                    "/usr/bin/env",
                    "-i",
                    *(OUTLINER_EXECUTOR_ENV if stock is not None and settings.repository == OUTLINER else ("PATH=/usr/bin:/bin",)),
                    f"HOME={executor_home}",
                    f"CODEX_HOME={executor_home}/.codex",
                    f"TMPDIR={root}/tmp",
                    "/usr/bin/setpriv",
                    "--no-new-privs",
                    native,
                    "exec-server",
                    "--listen",
                    "ws://0.0.0.0:8080",
                    "--ws-auth",
                    "capability-token",
                    "--ws-token-sha256",
                    hashlib.sha256(bearer.encode()).hexdigest(),
                ],
                cwd=cwd,
                seconds=settings.job_seconds + 50,
            )
        except (httpx.HTTPError, BrokerError) as exc:
            raise BrokerError("Execd did not acknowledge the authenticated executor launch") from exc
        try:
            if executor_host is None:
                await require_executor_auth(self.client, port)
            else:
                if authorize_executor is None or await authorize_executor() != executor_host:
                    raise BrokerError("Closed-bridge executor admission changed")
                await require_executor_auth(self.client, port, host=executor_host)
        except BrokerError as exc:
            diagnosis = await execd.background_diagnosis(command_id)
            raise BrokerError(f"{exc}. {diagnosis}") from None
        logger.info("OpenSandbox lease {} verified fixture revision {} as UID {}", lease.label, revision, JOB_UID)
        progress.stage = "model"
        relay = executor_relay(port) if executor_host is None else executor_relay(port, host=executor_host, authorize=authorize_executor)
        async with relay as endpoint:
            with TemporaryDirectory(dir=self.settings.state) as trusted:
                output_failure: OSError | None = None

                def public_output(message: str) -> None:
                    nonlocal output_failure
                    if output_failure is not None:
                        raise output_failure
                    if message:
                        try:
                            _append_evidence(settings.state / f"{lease.label}.jsonl", {"type": "agent_message", "text": redact_public_output(message, bearer)})
                        except OSError as exc:
                            output_failure = exc
                            raise

                prompt = _test_profile_prompt(request.prompt, settings, harness)

                def observe_turn(factory: Callable[..., CodexTurn]) -> Callable[..., CodexTurn]:
                    def build(reader, writer, output, partial):
                        turn = factory(reader, writer, output, partial)
                        turn.on_started = progress.on_started
                        return turn

                    return build

                if settings.retain_codex_session:
                    if not settings.test_script:
                        prompt += "\n\n" + render_prompt(
                            "opensandbox.session_acceptance",
                            include_header=False,
                            command=shlex.join(["bash", "scripts/test.sh", settings.test_case]),
                            protected_paths="\n".join(f"- `{path}`" for path in sorted(harness)),
                        )
                    native = Evidence(lease.sandbox_id)

                    def enter_resume() -> None:
                        if request.repair is None or not self.journal.owns_active(lease):
                            raise BrokerError("Continuation lost its active sandbox lease")
                        if self.journal.consume_session(request.repair.publication, lease) != progress.prior:
                            raise BrokerError("Native continuation history changed")

                    progress.output = await run_codex(
                        settings.codex,
                        settings.codex_home,
                        trusted,
                        settings.model,
                        cwd,
                        endpoint,
                        bearer,
                        prompt,
                        public_output,
                        turn_factory=observe_turn(lambda reader, writer, output, partial: PersistentTurn(reader, writer, settings.codex_home, lambda _entry: None, native, progress.prior, output, partial, before_resume=enter_resume)),
                    )
                    if not native.thread or not native.turn:
                        raise BrokerError("Native session did not confirm a completed turn")
                    progress.native = native
                else:
                    runner = self.turn_runner or run_codex
                    progress.output = await runner(settings.codex, settings.codex_home, trusted, settings.model, cwd, endpoint, bearer, prompt, public_output, turn_factory=observe_turn(CodexTurn))
                if output_failure is not None:
                    raise output_failure
                if not progress.output.strip():
                    raise BrokerError("Codex completed without a terminal agent message")
        # Collection first removes every job UID writer. The fixed payload drops
        # its own privileges before opening any model-writable path.
        progress.stage = "collection"
        changed = await _snapshot_records(execd, collect, uid=0)
        if stock is not None:
            # New install inputs were absent from the original protected set.
            harness.update(path for path in changed.keys() - before.keys() if re.fullmatch(stock[0], PurePosixPath(path).name))
        affected = sorted(path for path in harness if changed.get(path) != before.get(path))
        if affected:
            raise ProtectedHarnessChanged(affected)
        cannot_fix = progress.output.strip() == "CANNOT_FIX"
        delta = _changes(before, changed, allow_empty=_allows_empty_delta(progress.output, is_repair=request.repair is not None or bool(request.pr_number), allow_empty_repair=request.allow_empty_repair or request.review_correction))
        empty_ci_repair = request.allow_empty_repair and not delta
        rejected_no_change = request.assignment_target < 0 and progress.output == "NO_CHANGE" and bool(delta)
        if not cannot_fix and not rejected_no_change and not empty_ci_repair and (delta or not request.review_correction):
            progress.stage = "acceptance"
            await setup(changed)
            if (await run_test()).strip() != "0":
                raise BrokerError("Configured acceptance test did not pass after implementation")
            after = await _snapshot_records(execd, collect, uid=0)
            if after != changed:
                affected_names = sorted(name for name in after.keys() | changed.keys() if after.get(name) != changed.get(name))
                sample = json.dumps([name[:200] for name in affected_names[:8]])
                logger.warning("OpenSandbox lease {} acceptance snapshot changed (affected_count={} affected_paths={})", lease.label, len(affected_names), sample)
                raise BrokerError("Configured acceptance test modified the result snapshot")
            logger.info("OpenSandbox lease {} verified acceptance test exit 0 (required failing baseline: {})", lease.label, self.settings.require_failing_baseline)
        progress.stage = "collection"
        await _read_changes(execd, [*guard, "read-changes", root, revision], delta, spool)
        progress.no_change = empty_ci_repair or (request.review_correction and not delta and not cannot_fix)

    async def connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        admitted = False
        try:
            peer = cast(socket.socket, writer.get_extra_info("socket"))
            credentials = struct.Struct("iII")
            _, uid, _ = credentials.unpack(peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
            if uid != self.settings.worker_uid:
                return
            async with asyncio.timeout(10):
                (length,) = struct.unpack("!I", await reader.readexactly(4))
                if not 0 < length <= _REQUEST_LIMIT:
                    return
                header = object_response(json.loads((await reader.readexactly(length)).decode("utf-8"), object_pairs_hook=_unique_object))
                scope = issue_scope_response(header, self.settings.repository, None if self.settings.continuous else self.settings.issue, self.settings.image)
                if scope is not None:
                    payload = json.dumps(scope, separators=(",", ":")).encode()
                    writer.write(struct.pack("!I", len(payload)) + payload)
                    await writer.drain()
                    return
                if set(header) == {"protocol", "repair_retention"} and type(header["protocol"]) is int and header["protocol"] == _PROTOCOL and self.settings.retain_codex_session:
                    receipt = object_response(header["repair_retention"])
                    pins = {"protocol": _PROTOCOL, "image": self.settings.image, "status": "completed", "cleanup_confirmed": True}
                    fields = {"job_id": "[0-9a-f]{64}", "execution_incarnation": "[0-9a-f-]{36}", "source_commit": "[0-9a-f]{40}"}
                    refused = self.settings.continuous and receipt.get("reason") == "provider_refused"
                    if refused:
                        pins = start_refusal_frame(pins)
                    else:
                        fields["ack"] = "[0-9a-f]{64}"
                    if self.settings.continuous:
                        fields["admission_digest"] = "[0-9a-f]{64}"
                    if set(receipt) != pins.keys() | fields.keys() or any(type(receipt[key]) is not type(value) or receipt[key] != value for key, value in pins.items()):
                        raise BrokerError("Invalid repair retention readback")
                    if any(not isinstance(value := receipt[key], str) or not re.fullmatch(pattern, value) for key, pattern in fields.items()):
                        raise BrokerError("Invalid repair retention identity")
                    issue = self.journal.control_issue({"job": receipt["job_id"]})
                    response: dict[str, object] = {"status": "unconfirmed"}
                    async with self.operations[issue]:
                        if refused:
                            paused = self.journal.start_refusal_pause(receipt)
                            if paused is not None:
                                response = {**header, "repair_retention": start_refusal_frame(receipt, paused=paused)}
                        elif self.journal.accepted_repair(receipt):
                            response = header
                    payload = json.dumps(response).encode()
                    writer.write(struct.pack("!I", len(payload)) + payload)
                    await writer.drain()
                    return
                if not self.settings.continuous:
                    if self.busy:
                        return
                    self.busy = admitted = True
                control_kind = next((name for name in ("bind_session", "repair_publication", "clean_merge_publication", "merge_cleanup") if set(header) == {"protocol", name}), None)
                if control_kind is not None and type(header["protocol"]) is int and header["protocol"] == _PROTOCOL and self.settings.retain_codex_session:
                    clean_receipt = RepairPublication.parse(header[control_kind]) if control_kind == "clean_merge_publication" else None
                    issue = self.journal.clean_merge_issue(clean_receipt) if clean_receipt else self.journal.control_issue(header[control_kind])
                    async with self.operations[issue]:
                        if control_kind == "bind_session":
                            publication = SessionPublication.parse(header[control_kind])
                            if publication.repository != self.settings.repository or (not self.settings.continuous and (publication.assignment_target, publication.source) != (self.settings.issue, self.settings.revision)):
                                raise BrokerError("Publication is outside the broker scope")
                            self.journal.bind_session(publication)
                        elif control_kind == "merge_cleanup":
                            proof = object_response(header[control_kind])
                            expected = {"repository", "pr", "publication_attempt", "head", "merge"}
                            if "publication_lineage" in proof and self.settings.continuous:
                                expected.add("publication_lineage")
                            if set(proof) != expected or proof["repository"] != self.settings.repository or type(proof["pr"]) is not int:
                                raise BrokerError("Invalid merge cleanup scope")
                            if any(not isinstance(proof[key], str) or not re.fullmatch(pattern, str(proof[key])) for key, pattern in (("publication_attempt", r"[0-9a-f]{64}"), ("head", r"[0-9a-f]{40}"), ("merge", r"[0-9a-f]{40}"))):
                                raise BrokerError("Invalid merge cleanup identity")
                            self.journal.authorize_merge_cleanup(proof)
                        elif clean_receipt is not None:
                            self.journal.record_clean_merge_publication(clean_receipt)
                        else:
                            self.journal.record_repair_publication(RepairPublication.parse(header[control_kind], pr_session=issue < 0))
                    payload = json.dumps(header, separators=(",", ":")).encode()
                    writer.write(struct.pack("!I", len(payload)) + payload)
                    await writer.drain()
                    return
                request = FixtureRequest.parse(header, self.settings)
            with TemporaryFile(dir=self.settings.state) as spool, TemporaryFile(dir=self.settings.state) as pack:
                async with asyncio.timeout(self.settings.job_seconds):
                    remaining = request.source_size
                    while remaining:
                        chunk = await reader.readexactly(min(remaining, 256 * 1024))
                        pack.write(chunk)
                        remaining -= len(chunk)
                pack.seek(0)

                identity = {key: header[key] for key in ("protocol", "job_id", "execution_incarnation", "source_commit", "image")}
                if request.admission:
                    identity["admission_digest"] = request.digest

                async def send(value: dict[str, object]) -> None:
                    payload = json.dumps(value, ensure_ascii=False).encode()
                    writer.write(struct.pack("!I", len(payload)) + payload)
                    await writer.drain()

                async def started(model: str) -> None:
                    await send({**identity, "status": "started", "model": model})

                completion_sent = False

                async def handoff(provisional: dict[str, object]) -> str:
                    nonlocal completion_sent
                    disconnected.cancel()
                    premature = (await asyncio.gather(disconnected, return_exceptions=True))[0]
                    if not isinstance(premature, asyncio.CancelledError):
                        raise BrokerError("Disconnected or sent data before provisional result")
                    async with asyncio.timeout(_CLEANUP_SECONDS):
                        await send(provisional)
                        while chunk := spool.read(64 * 1024):
                            writer.write(chunk)
                            await writer.drain()
                        challenge = secrets.token_bytes(32)
                        writer.write(challenge)
                        await writer.drain()
                        if await reader.readexactly(len(challenge)) != challenge:
                            raise BrokerError("Invalid artifact acknowledgment")
                    confirmation = secrets.token_bytes(32)
                    async with asyncio.timeout(_CLEANUP_SECONDS):
                        await send({**identity, "status": "completed", "ack": challenge.hex(), "confirm": confirmation.hex()})
                        completion_sent = True
                        if await reader.readexactly(len(confirmation)) != confirmation or await reader.read(1):
                            raise BrokerError("Invalid completion acknowledgment")
                    return challenge.hex()

                disconnected = asyncio.create_task(reader.read(1))
                operation = asyncio.create_task(self._run(request, spool, pack, handoff, on_started=started if request.repair is None or request.assignment_target < 0 else None))
                try:
                    done, _ = await asyncio.wait((operation, disconnected), return_when=asyncio.FIRST_COMPLETED)
                    if disconnected in done and not disconnected.cancelled():
                        return
                    result = await operation
                    if not completion_sent or request.review_correction or request.allow_empty_repair:
                        async with asyncio.timeout(_CLEANUP_SECONDS):
                            await send(result)
                finally:
                    for task in (operation, disconnected):
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(operation, disconnected, return_exceptions=True)
        except (OSError, ValueError, BrokerError, TimeoutError, RecursionError, asyncio.IncompleteReadError, sqlite3.Error) as exc:
            logger.warning("OpenSandbox broker connection refused ({})", type(exc).__name__)
        finally:
            if admitted:
                self.busy = False
            writer.close()


async def _serve(settings: Settings, key: str, journal: LeaseJournal) -> None:
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    async with httpx.AsyncClient(timeout=httpx.Timeout(12, read=20), trust_env=False, follow_redirects=False) as client:
        lifecycle = SandboxAPI(client, settings.api, key, settings.port_min, settings.port_max, advertised_host=settings.advertised_endpoint_host)
        broker = Broker(settings, client, lifecycle, journal)
        tasks: set[asyncio.Task[None]] = set()

        def accepted(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.create_task(broker.connection(reader, writer))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(settings.socket_path))
            try:
                os.chown(settings.socket_path, -1, settings.socket_gid)
                settings.socket_path.chmod(0o660)
                service = await asyncio.start_unix_server(accepted, sock=listener, backlog=4)
                sweep = asyncio.create_task(broker.sweep())
                stop_task = asyncio.create_task(stop.wait())
                try:
                    done, _ = await asyncio.wait((sweep, stop_task), return_when=asyncio.FIRST_COMPLETED)
                    if sweep in done:
                        sweep.result()
                finally:
                    service.close()
                    outstanding = (*tasks, sweep, stop_task)
                    for task in outstanding:
                        task.cancel()
                    await asyncio.gather(*outstanding, return_exceptions=True)
                    await service.wait_closed()
            finally:
                settings.socket_path.unlink(missing_ok=True)


def _check_test_log_source(test_logs: tuple[str, ...], before: dict[str, FileIdentity]) -> None:
    for name in test_logs:
        if name in before or any(str(parent) in before for parent in PurePosixPath(name).parents) or any(path.startswith(name + "/") for path in before):
            raise BrokerError(f"Disposable test log overlaps pinned source: {name}")


def _validate_test_profile(settings: Settings) -> None:
    paths = (settings.test_case, *settings.test_args, *settings.test_protect)
    if settings.test_script:
        paths += (settings.test_script,)
    elif settings.test_args or settings.test_protect or settings.disposable_test_logs or settings.image_test_setup or settings.image_test_env or settings.server_test_files_only or settings.test_seconds != 45:
        raise ValueError("Configure --test-script to enable a prepared test profile")
    if any(not valid_path(path) or path.startswith("-") for path in paths):
        raise ValueError("Test profile paths must be safe relative files")
    if settings.test_script and any(not re.fullmatch(r"[A-Za-z0-9_./-]+", path) for path in paths):
        raise ValueError("Prepared test profiles require literal file paths")
    if len(set(paths)) != len(paths) or len(json.dumps(paths)) > 16384:
        raise ValueError("Duplicate or oversized test profile")
    logs = settings.disposable_test_logs
    if len(logs) > 16 or len(set(logs)) != len(logs) or any(not opensandbox_broker_payload.valid_test_log_path(name) for name in logs):
        raise ValueError("Disposable test logs require unique exact client/logs or server/logs test log paths")
    if len(settings.image_test_env) > 32 or len(set(settings.image_test_env)) != len(settings.image_test_env) or any(not opensandbox_broker_payload.valid_test_env_name(name) for name in settings.image_test_env):
        raise ValueError("Invalid image test environment names")
    if not 1 <= settings.test_seconds <= 180 or settings.test_seconds + 10 >= settings.job_seconds:
        raise ValueError("Test deadline must be bounded within the job lease")


def _settings() -> Settings:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket", dest="socket_path", type=Path, required=True)
    parser.add_argument("--socket-gid", type=int, required=True)
    parser.add_argument("--worker-uid", type=int, required=True)
    parser.add_argument("--state-dir", dest="state", type=Path, required=True)
    parser.add_argument("--opensandbox-origin", dest="api", required=True)
    parser.add_argument("--api-key-file", dest="key_file", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--sandbox-cpu", type=int, action="append", required=True, help="Whole CPU limit for this pinned workload")
    parser.add_argument("--sandbox-memory-gib", type=int, action="append", required=True, help="Whole GiB limit for this pinned workload")
    parser.add_argument("--resource-pool", type=Path, action="append", required=True, help="Shared operator-provisioned host budget database")
    parser.add_argument("--repository", required=True)
    parser.add_argument("--continuous", action="store_true", help="Accept individually admitted durable jobs for this development repository")
    parser.add_argument("--issue", type=int, default=0)
    parser.add_argument("--revision", default="")
    parser.add_argument("--codex", type=Path, required=True)
    parser.add_argument("--codex-home", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--test-case", required=True)
    parser.add_argument("--test-script", default="")
    parser.add_argument("--test-arg", dest="test_args", action="append", default=[])
    parser.add_argument("--disposable-test-log", dest="disposable_test_logs", action="append", default=[])
    parser.add_argument("--test-protect", action="append", default=[])
    parser.add_argument("--test-seconds", type=int, default=45)
    parser.add_argument("--image-test-env", action="append", default=[])
    parser.add_argument("--image-test-setup", action="store_true")
    parser.add_argument("--server-test-files-only", action="store_true")
    parser.add_argument("--require-failing-baseline", action="store_true", help="Require exit 1 before editing for a deterministic canary.")
    parser.add_argument("--retain-codex-session", action="store_true", help="Enable private durable Codex state for this dedicated development fixture.")
    parser.add_argument("--closed-bridge-receipts", type=Path)
    parser.add_argument("--closed-bridge-broker", default="", help="Trusted broker container ID for per-assignment host reservations")
    parser.add_argument("--closed-bridge-network", default="")
    parser.add_argument("--closed-bridge-subnet", default="")
    parser.add_argument("--stock-runtime-image", default="")
    parser.add_argument("--stock-context-digest", default="")
    parser.add_argument("--repair-test-case", default="", help="Independent pinned acceptance case for the CI continuation.")
    parser.add_argument("--port-min", type=int, default=40000)
    parser.add_argument("--port-max", type=int, default=60000)
    parser.add_argument("--advertised-endpoint-host", default="localhost", help="Expected discovery host (localhost or exact IPv4 address). The broker connects only to 127.0.0.1.")
    parser.add_argument("--retain-failed-sandboxes", action="store_true", required=True, help="Acknowledge a dedicated pause-capable lifecycle endpoint with no automatic expiry")
    parser.add_argument("--job-seconds", type=int, default=_DEFAULT_JOB_SECONDS)
    options = vars(parser.parse_args())
    options.pop("retain_failed_sandboxes")
    for key in ("test_args", "test_protect", "image_test_env", "disposable_test_logs"):
        options[key] = tuple(options[key])
    cpu, memory, pool = (options.pop(name) for name in ("sandbox_cpu", "sandbox_memory_gib", "resource_pool"))
    if any(len(values) != 1 for values in (cpu, memory, pool)):
        parser.error("Specify exactly one sandbox resource profile and pool")
    try:
        resources = ResourceProfile.load(cpu[0], memory[0], pool[0])
    except ResourceError as exc:
        parser.error(str(exc))
    settings = Settings(**options, resources=resources)
    if not all(path.is_absolute() for path in (settings.socket_path, settings.state, settings.key_file, settings.codex, settings.codex_home)):
        parser.error("Operator paths must be absolute")
    api = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", settings.api)
    if not api or not 0 < int(api[1]) < 65536 or settings.port_min <= int(api[1]) <= settings.port_max:
        parser.error("The lifecycle API must use a distinct numeric IPv4 loopback port")
    if not (1024 <= settings.port_min <= settings.port_max <= 65535 and _MIN_JOB_SECONDS <= settings.job_seconds <= _MAX_JOB_SECONDS and 0 < settings.worker_uid < 2**32 - 1 and 0 <= settings.socket_gid < 2**32 - 1):
        parser.error("Invalid job bounds, peer UID or socket GID")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9./:_-]*@sha256:[0-9a-f]{64}", settings.image):
        parser.error("Use a digest-pinned image")
    if settings.continuous:
        if (
            settings.issue
            or settings.revision
            or settings.closed_bridge_receipts is None
            or not settings.closed_bridge_receipts.is_absolute()
            or not settings.retain_codex_session
            or settings.closed_bridge_network
            or settings.closed_bridge_subnet
            or not re.fullmatch("[0-9a-f]{64}", settings.closed_bridge_broker)
        ):
            parser.error("Continuous operation requires durable closed-bridge assignments without fixture pins")
    elif settings.closed_bridge_broker or settings.issue < 1 or not re.fullmatch(r"[0-9a-f]{40}", settings.revision):
        parser.error("Use an exact fixture Issue and revision")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", settings.repository) or not re.fullmatch(r"[a-zA-Z0-9_.-]+", settings.model):
        parser.error("Invalid fixture repository, Issue or model")
    if not settings.continuous and (settings.closed_bridge_receipts is not None or settings.closed_bridge_network or settings.closed_bridge_subnet):
        if not (settings.closed_bridge_receipts is not None and settings.closed_bridge_receipts.is_absolute() and re.fullmatch(r"[0-9a-f]{64}", settings.closed_bridge_network) and settings.closed_bridge_subnet and settings.retain_codex_session):
            parser.error("Closed bridge requires an operator receipt directory, exact network, subnet and retention")
    if settings.stock_runtime_image or settings.stock_context_digest:
        if not settings.image_test_setup or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[0-9a-f]{64}", settings.stock_runtime_image) or not re.fullmatch(r"sha256:[0-9a-f]{64}", settings.stock_context_digest):
            parser.error("Prepared stock requires a pinned runtime, preparation digest and image test setup")
    try:
        _validate_test_profile(settings)
        if settings.retain_codex_session:
            if settings.repair_test_case == settings.test_case:
                raise ValueError("Use distinct implementation and repair acceptance cases")
            _validate_test_profile(replace(settings, test_case=settings.repair_test_case))
        elif settings.repair_test_case:
            raise ValueError("Repair acceptance requires a durable session")
    except ValueError as exc:
        parser.error(str(exc))
    return settings


def _open_journal(settings: Settings) -> LeaseJournal:
    """Pin the service and workload. Controller compatibility is checked per turn."""
    identity = [settings.api, settings.image, settings.repository, settings.issue, settings.revision, settings.worker_uid]
    if settings.retain_codex_session:
        identity.extend(["durable-session", str(settings.codex_home), settings.model, settings.test_case, settings.repair_test_case])
    if settings.stock_runtime_image:
        identity.extend(["dependency-stock", settings.stock_runtime_image, settings.stock_context_digest])
    if settings.continuous:
        identity.extend(["assignment-bridges", str(settings.closed_bridge_receipts), settings.closed_bridge_broker])
    elif settings.closed_bridge_receipts is not None:
        identity.extend(["closed-bridge", str(settings.closed_bridge_receipts), settings.closed_bridge_network, settings.closed_bridge_subnet])
    if settings.continuous:
        identity.extend([settings.test_script, settings.test_args, settings.test_protect, settings.disposable_test_logs, settings.test_seconds, settings.image_test_setup, settings.server_test_files_only, settings.image_test_env, settings.require_failing_baseline])
    return LeaseJournal(settings.state / "leases.sqlite", json.dumps(identity), settings.resources, continuous=settings.continuous)


def main() -> None:
    settings = _settings()
    os.umask(0o077)
    try:
        owner = os.geteuid()
        if not opensandbox_development_worker() or owner in {0, settings.worker_uid}:
            raise BrokerError("Use a distinct non-root development broker UID")
        for path, permissions in ((settings.state, 0o077), (settings.codex_home, 0o077), (settings.socket_path.parent, 0o022)):
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or info.st_mode & permissions:
                raise BrokerError("Broker directories are not privately controlled")
        if os.path.lexists(settings.socket_path):
            raise BrokerError("Broker socket path is already occupied")
        with os.fdopen(os.open(settings.key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), encoding="utf-8") as key_stream:
            info = os.fstat(key_stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, owner} or info.st_mode & 0o077 or info.st_size > 4096:
                raise BrokerError("Lifecycle key file must be a restricted regular file")
            key = key_stream.read(4097).strip()
        if not key or not key.isascii() or any(ord(char) < 33 or ord(char) > 126 for char in key):
            raise BrokerError("Invalid lifecycle API key")
        with (settings.state / "broker.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.path.lexists(settings.socket_path):
                raise BrokerError("Broker socket path became occupied")
            with TemporaryDirectory(dir=settings.state) as trusted:
                try:
                    settings = replace(settings, codex=check_codex_distribution(settings.codex, Path(trusted), Path(trusted)))
                except RuntimeError as exc:
                    raise BrokerError(str(exc)) from exc

                def diagnostic(*arguments: str) -> str:
                    return subprocess.check_output([str(settings.codex), *arguments], cwd=trusted, env={"PATH": "/usr/bin:/bin", "HOME": trusted}, stderr=subprocess.DEVNULL, timeout=5, text=True)

                version = codex_version(diagnostic("--version"))
                logger.info("OpenSandbox controller reports {}", version)
                require_codex_options(diagnostic("app-server", "--help"), "--listen")
                settings = replace(settings, controller_version=version)
            asyncio.run(_serve(settings, key, _open_journal(settings)))
    except (BrokerError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc) if isinstance(exc, BrokerError) else f"OpenSandbox broker startup or service failed ({type(exc).__name__})") from None


if __name__ == "__main__":
    main()
