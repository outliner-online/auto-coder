"""Controller-owned, opt-in single-job evidence acquisition for ordinary review.

Only the direct independent reviewer response enters ``request``. Repository
content and native logs are never parsed as acquisition requests.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tomllib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Iterator, cast
from urllib.parse import quote

from httpx import HTTPStatusError, RequestError

from .ci_rerun_authority import RerunRefused, RerunTarget, post_current_job_rerun
from .cli_event_stream import extract_claude_jsonl_result, extract_codex_jsonl_message, extract_muse_jsonl_result
from .github_ci_observer import ci_effect_authority, end_ci_read_phase
from .github_request_governor import GitHubRequestGovernor
from .logger_config import get_logger
from .pr_review_execution import _reject_duplicate_object
from .prompt_loader import render_prompt
from .reviewer_ci_profiles import DIRECT_RUNNER_OS, JOB_NAME, SCENARIO, actual_checkout, direct_runner_os_evidence, official_job_log
from .util.github_request_outcome import GitHubRequestError, boundary_hooks

logger = get_logger(__name__)


@dataclass(frozen=True)
class RepeatPolicy:
    """Stable repository allowlist; native target discovery belongs to us."""

    key: str
    repository: str
    workflow_id: int
    workflow_path: str
    job_name: str
    scenario: str
    requirement_id: str = ""
    requires_repeat: bool = True
    evidence_profile: str = DIRECT_RUNNER_OS


@dataclass(frozen=True)
class RepeatJob:
    key: str
    repository: str
    pr_number: int
    head_sha: str
    run_id: int
    workflow_id: int
    workflow_path: str
    job_name: str
    original_attempt: int
    original_job_id: int
    checkout_sha: str
    scenario: str
    requirement_id: str
    requires_repeat: bool = True
    evidence_profile: str = "native-receipt-v1"
    base_sha: str = ""


@dataclass(frozen=True)
class RepeatReviewer:
    backend_name: str
    backend_type: str
    model_name: str
    session_id: str = ""


@dataclass(frozen=True)
class RepeatReviewContext:
    original_prompt: str
    adoption_id: str
    manifest_identity: str
    context_identity: str


@dataclass(frozen=True)
class RepeatRequest:
    job: str
    scenario: str
    head_sha: str
    context_identity: str
    requirement_id: str
    reason: str
    total: int


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Native response is not an object")
    return value


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def load_repeat_jobs(path: Path) -> tuple[RepeatPolicy, ...]:
    """Read controller-owned opt-in policy; never a target checkout file."""
    if not path.exists():
        return ()
    raw = tomllib.loads(path.read_text())
    if set(raw) != {"jobs"} or not isinstance(raw["jobs"], list):
        raise ValueError("Expected only jobs in CI repeat policy")
    result = []
    for entry in raw["jobs"]:
        job = RepeatPolicy(**entry)
        if not all(isinstance(value, str) and value.strip() for value in (job.key, job.repository, job.workflow_path, job.job_name, job.scenario)) or not isinstance(job.requirement_id, str):
            raise ValueError("Incomplete CI repeat policy")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", job.repository):
            raise ValueError("Invalid policy repository")
        if not _positive(job.workflow_id) or type(job.requires_repeat) is not bool:
            raise ValueError("Invalid native policy identity")
        if (job.evidence_profile, job.workflow_path, job.job_name, job.scenario) != (DIRECT_RUNNER_OS, ".github/workflows/ci.yml", JOB_NAME, SCENARIO):
            raise ValueError("Unsupported existing-job evidence profile")
        result.append(job)
    if len({(job.repository, job.key) for job in result}) != len(result) or len(result) > 16:
        raise ValueError("Duplicate or excessive repeat jobs")
    return tuple(result)


class ReviewerCIRepeat:
    """Durable acquisition, with no review, repair, or merge decision authority."""

    def __init__(self, client: object, jobs: tuple[RepeatJob | RepeatPolicy, ...], path: Path, repository: str, pr_number: int, head_sha: str, context_identity: str, requirement_ids: tuple[str, ...]) -> None:
        self.client = client
        self.jobs = tuple(job for job in jobs if job.repository == repository and (not isinstance(job, RepeatJob) or (job.pr_number, job.head_sha) == (pr_number, head_sha)))
        self.path = path
        self.repository = repository
        self.pr_number = pr_number
        self.head_sha = head_sha
        self.context_identity = context_identity
        self.requirement_ids = requirement_ids
        self.reviewer: RepeatReviewer | None = None
        self.review_context: RepeatReviewContext | None = None

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA synchronous=FULL")
        db.execute("CREATE TABLE IF NOT EXISTS requests (key TEXT PRIMARY KEY, policy TEXT NOT NULL, request TEXT NOT NULL, packet TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS sends (key TEXT NOT NULL, attempt INTEGER NOT NULL, job INTEGER NOT NULL, state TEXT NOT NULL, PRIMARY KEY(key, attempt))")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS sends_native_job ON sends(job)")
        db.execute("CREATE TABLE IF NOT EXISTS deliveries (key TEXT PRIMARY KEY, digest TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS bindings (key TEXT PRIMARY KEY, policy TEXT NOT NULL, binding TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS reviewers (key TEXT PRIMARY KEY, owner TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS review_contexts (key TEXT PRIMARY KEY, review_id TEXT NOT NULL, context TEXT NOT NULL, original_request TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS review_results (key TEXT NOT NULL, digest TEXT NOT NULL, review_id TEXT NOT NULL, mode TEXT NOT NULL, response_sha256 TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY(key,digest))")
        db.commit()
        try:
            with db:
                yield db
        finally:
            db.close()

    def _key(self, job: RepeatJob | RepeatPolicy) -> str:
        # Count, context, and reason cannot create a second send identity.
        return json.dumps([self.repository, self.pr_number, self.head_sha, job.key])

    def prompt(self) -> str:
        if not self.jobs:
            return ""
        packets = []
        with self._db() as db:
            for job in self.jobs:
                row = db.execute("SELECT packet FROM requests WHERE key=?", (self._key(job),)).fetchone()
                if row:
                    packets.append(json.loads(row[0]))
        return render_prompt("pr.reviewer_ci_repeat", context_identity=self.context_identity, head_sha=self.head_sha, jobs=json.dumps([asdict(job) for job in self.jobs], sort_keys=True), evidence=json.dumps(packets, sort_keys=True))

    def resume(self, *, allow_send: bool = True) -> list[dict]:
        """Reconcile durable obligations before admitting the next normal turn."""
        packets = []
        for job in self.jobs:
            with self._db() as db:
                row = db.execute("SELECT request FROM requests WHERE key=?", (self._key(job),)).fetchone()
            if row:
                packets.append(self._advance(job, RepeatRequest(**json.loads(row[0])), allow_send=allow_send))
        return packets

    def retained_reviewer(self) -> RepeatReviewer | None:
        owners = []
        with self._db() as db:
            for job in self.jobs:
                row = db.execute("SELECT owner FROM reviewers WHERE key=?", (self._key(job),)).fetchone()
                if row:
                    owners.append(RepeatReviewer(**json.loads(row[0])))
        return owners[0] if owners and all(owner == owners[0] for owner in owners) else None

    def packets(self) -> list[dict]:
        with self._db() as db:
            return [json.loads(row[0]) for job in self.jobs if (row := db.execute("SELECT packet FROM requests WHERE key=?", (self._key(job),)).fetchone())]

    def restore_review_context(self, adoption_id: str, manifest_identity: str) -> str:
        """Only controller-captured context can restore this logical review."""
        preserved = []
        with self._db() as db:
            for job in self.jobs:
                key = self._key(job)
                row = db.execute("SELECT context,original_request,review_id FROM review_contexts WHERE key=?", (key,)).fetchone()
                request_row = db.execute("SELECT request,policy FROM requests WHERE key=?", (key,)).fetchone()
                if not request_row:
                    continue
                if not row:
                    raise ValueError("Original controller-owned review context is unavailable")
                context = RepeatReviewContext(**json.loads(row[0]))
                request = RepeatRequest(**json.loads(request_row[0]))
                if (
                    not adoption_id
                    or not manifest_identity
                    or request_row[1] != json.dumps(asdict(job), sort_keys=True)
                    or (context.adoption_id, context.manifest_identity, context.context_identity) != (adoption_id, manifest_identity, self.context_identity)
                    or (request.job, request.scenario, request.head_sha, request.context_identity) != (job.key, job.scenario, self.head_sha, self.context_identity)
                    or request.requirement_id not in self.requirement_ids
                ):
                    raise ValueError("Original adopted requirements or logical review target changed")
                preserved.append({"logical_review_id": row[2], "original_request": json.loads(row[1]), "current_request": asdict(request), "prior_review_context": context.original_prompt})
        if not preserved or not self._live():
            raise ValueError("Original logical review target is stale or absent")
        return json.dumps(preserved, sort_keys=True)

    def record_delivery(self, packets: list[dict], mode: str, response: str, session_id: str) -> list[dict]:
        receipts = []
        with self._db() as db:
            for packet in packets:
                job = next(job for job in self.jobs if job.key == packet["job"])
                key = self._key(job)
                row = db.execute("SELECT review_id FROM review_contexts WHERE key=?", (key,)).fetchone()
                if not row:
                    raise ValueError("Logical review identity unavailable")
                digest = hashlib.sha256(json.dumps([packet["status"], packet["attempts"]], sort_keys=True).encode()).hexdigest()
                response_hash = hashlib.sha256(response.encode()).hexdigest()
                db.execute("INSERT OR IGNORE INTO review_results VALUES (?, ?, ?, ?, ?, ?)", (key, digest, row[0], mode, response_hash, session_id))
                db.execute("INSERT OR REPLACE INTO deliveries VALUES (?, ?)", (key, digest))
                receipts.append({"logical_review_id": row[0], "delivery_mode": mode, "response_sha256": response_hash})
        return receipts

    def inspect(self, job_key: str) -> dict:
        """Read-only native preflight: an inert binding, never a send request."""
        selected = [job for job in self.jobs if job.key == job_key]
        if len(selected) != 1:
            return {"status": "environment_block", "reason": "Job is not configured"}
        policy = selected[0]
        request = RepeatRequest(policy.key, policy.scenario, self.head_sha, self.context_identity, "", "Operator read-only native evidence inspection", 2)
        try:
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                binding = self._binding(db, policy, request)
                api = self._api("read")
                run = self._run(api, binding)
                evidence = self._attempt(api, binding, binding.original_attempt)
                if not self._live() or self._run(api, binding)["run_attempt"] != run["run_attempt"]:
                    raise ValueError("Head or attempt changed during preflight")
                return {"status": "observed", "binding": asdict(binding), "evidence": evidence}
        except Exception as exc:
            detail = f": {exc}" if isinstance(exc, ValueError) else ""
            return {"status": "environment_block", "reason": f"Native preflight unavailable: {type(exc).__name__}{detail}"}

    def changed(self, *, delivered: bool = False) -> bool:
        changed = False
        with self._db() as db:
            for job in self.jobs:
                key = self._key(job)
                row = db.execute("SELECT packet FROM requests WHERE key=?", (key,)).fetchone()
                if not row:
                    continue
                packet = json.loads(row[0])
                digest = hashlib.sha256(json.dumps([packet["status"], packet["attempts"]], sort_keys=True).encode()).hexdigest()
                previous = db.execute("SELECT digest FROM deliveries WHERE key=?", (key,)).fetchone()
                changed = changed or previous is None or previous[0] != digest
                if delivered:
                    db.execute("INSERT OR REPLACE INTO deliveries VALUES (?, ?)", (key, digest))
        return changed

    def abandon_previous_heads(self) -> None:
        """A positively observed new live head permanently fences old work."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT key,request,packet FROM requests").fetchall()
            selected = [row for row in rows if json.loads(row[0])[:2] == [self.repository, self.pr_number] and json.loads(row[1])["head_sha"] != self.head_sha]
            if selected and self._live():
                for key, _request, raw_packet in selected:
                    packet = json.loads(raw_packet)
                    packet.update(status="stale", abandoned=True, reason="A newer live PR head abandoned this original acquisition")
                    db.execute("UPDATE requests SET packet=? WHERE key=?", (json.dumps(packet), key))

    def acknowledge(self, packets: list[dict]) -> None:
        """Acknowledge only the actual packet handed to the reviewer turn.

        A concurrent native observer may have stored newer evidence while the
        provider was running; that newer packet must remain undelivered.
        """
        with self._db() as db:
            for packet in packets:
                selected = [job for job in self.jobs if job.key == packet.get("job")]
                if len(selected) != 1:
                    continue
                digest = hashlib.sha256(json.dumps([packet["status"], packet["attempts"]], sort_keys=True).encode()).hexdigest()
                db.execute("INSERT OR REPLACE INTO deliveries VALUES (?, ?)", (self._key(selected[0]), digest))

    def request(self, response: str, *, reviewer: RepeatReviewer | None = None, review_context: RepeatReviewContext | None = None) -> dict | None:
        """Consume only one strict, bound document from the reviewer transport."""
        for extract in (extract_codex_jsonl_message, extract_claude_jsonl_result, extract_muse_jsonl_result):
            detected, payload, error = extract(response)
            if detected:
                if error or payload is None:
                    return None
                response = payload
                break
        try:
            document = json.loads(response.strip(), object_pairs_hook=_reject_duplicate_object)
        except ValueError:
            return None
        if not isinstance(document, dict) or "ci_repeat_request" not in document:
            return None
        try:
            if set(document) != {"result", "ci_repeat_request"} or document["result"] != "REQUEST_CI_EVIDENCE":
                raise ValueError("Evidence request must be an outstanding requirement, without a verdict")
            raw = _object(document["ci_repeat_request"])
            candidates = [job for job in self.jobs if job.key == raw.get("job")]
            if len(candidates) != 1:
                raise ValueError("Job is not enabled for the admitted repository/PR/head")
            job = candidates[0]
            request = RepeatRequest(**{**raw, "total": raw.get("total", 2 if job.requires_repeat else 1)})
            if type(request.total) is not int or not 1 <= request.total <= 3 or (job.requires_repeat and request.total < 2):
                raise ValueError("Requested total must satisfy scenario minimum and hard maximum 3")
            if (request.head_sha, request.context_identity, request.scenario) != (self.head_sha, self.context_identity, job.scenario) or (job.requirement_id and request.requirement_id != job.requirement_id) or request.requirement_id not in self.requirement_ids:
                raise ValueError("Request does not match reviewed head, context, scenario and adopted requirement")
            if not isinstance(request.reason, str) or not request.reason.strip() or len(request.reason) > 2000:
                raise ValueError("Request requires a bounded reason")
            self.reviewer = reviewer
            self.review_context = review_context
            if review_context is not None and not all((review_context.original_prompt, review_context.adoption_id, review_context.manifest_identity, review_context.context_identity)):
                raise ValueError("Adopted review context is required before requesting CI evidence")
            return self._advance(job, request)
        except (TypeError, ValueError) as exc:
            return {"status": "request_rejected", "reason": str(exc), "attempts": []}
        except (OSError, sqlite3.Error) as exc:
            return {"status": "environment_block", "reason": f"Durable CI evidence state unavailable: {type(exc).__name__}; retained send intents require native readback", "attempts": []}

    def _api(self, permission: str) -> Callable:
        # gh_cache supplies the existing normal controller authentication and
        # request transport. This never mints or widens an installation grant.
        hooks = {}
        if permission == "write":
            self.client.authority_key_for(self.repository, required_permissions={"actions": "write"})  # type: ignore[attr-defined]
            admission, observation = boundary_hooks()
            governor = getattr(admission, "__self__", None)
            if isinstance(governor, GitHubRequestGovernor):
                hooks = {"admission_hook": governor.admit, "observation_hook": observation}
        return cast(Callable, self.client.api_for(self.repository, required_permissions={"actions": permission}, extra_headers={"Cache-Control": "no-cache"}, subsystem="reviewer-ci-repeat", **hooks))  # type: ignore[attr-defined]

    def _live(self) -> bool:
        return self.client.get_pull_request_head_sha_strict(self.repository, self.pr_number) == self.head_sha  # type: ignore[attr-defined]

    def _run(self, api: Callable, job: RepeatJob) -> dict:
        run = _object(api(f"/repos/{self.repository}/actions/runs/{job.run_id}", verb="GET"))
        prs = run.get("pull_requests")
        if (run.get("id"), run.get("workflow_id"), run.get("path"), run.get("head_sha")) != (job.run_id, job.workflow_id, job.workflow_path, self.head_sha):
            raise ValueError("Native workflow/run/head mismatch")
        if _object(run.get("repository")).get("full_name") != self.repository or _object(run.get("head_repository")).get("full_name") != self.repository:
            raise ValueError("Native repository mismatch")
        if run.get("event") != "pull_request" or not isinstance(prs, list) or not any(_object(pr).get("number") == self.pr_number and _object(_object(pr).get("head")).get("sha") == self.head_sha for pr in prs):
            raise ValueError("Native PR association mismatch")
        if not _positive(run.get("run_attempt")):
            raise ValueError("Missing run attempt")
        return run

    def _binding(self, db: sqlite3.Connection, policy: RepeatJob | RepeatPolicy, request: RepeatRequest) -> RepeatJob:
        """Resolve once at admission; never rediscover after a send/restart."""
        if isinstance(policy, RepeatJob):
            return policy
        key, fingerprint = self._key(policy), json.dumps(asdict(policy), sort_keys=True)
        retained = db.execute("SELECT policy,binding FROM bindings WHERE key=?", (key,)).fetchone()
        if retained:
            if retained[0] != fingerprint:
                raise ValueError("Stable policy changed while a binding is retained")
            binding = RepeatJob(**json.loads(retained[1]))
            if not binding.base_sha:
                raise ValueError("Retained checkout lacks native head/base proof; no send authorized")
            return binding
        if not self._live():
            raise ValueError("PR head changed before native discovery")
        api = self._api("read")
        catalog = _object(api(f"/repos/{self.repository}/actions/workflows/{policy.workflow_id}/runs", verb="GET", query={"head_sha": self.head_sha, "event": "pull_request", "per_page": 100, "page": 1}))
        runs = catalog.get("workflow_runs")
        if not isinstance(runs, list) or type(catalog.get("total_count")) is not int or catalog["total_count"] != len(runs) or len(runs) > 100:
            raise ValueError("Incomplete native workflow discovery")
        candidates = []
        for run in runs:
            run = _object(run)
            if not _positive(run.get("id")) or not _positive(run.get("run_attempt")):
                raise ValueError("Malformed native run discovery")
            probe = RepeatJob(policy.key, self.repository, self.pr_number, self.head_sha, run["id"], policy.workflow_id, policy.workflow_path, policy.job_name, run["run_attempt"], 1, "", policy.scenario, request.requirement_id, policy.requires_repeat, evidence_profile=policy.evidence_profile)
            try:
                self._run(lambda *_args, **_kwargs: run, probe)
            except ValueError:
                continue
            candidates.append(probe)
        if not candidates:
            raise ValueError("No trusted native workflow for the exact PR/head")
        binding = max(candidates, key=lambda candidate: candidate.run_id)
        current = self._run(api, binding)
        if current["run_attempt"] != binding.original_attempt:
            raise ValueError("Native attempt changed during discovery")
        native = self._native_job(api, binding, binding.original_attempt, check_original=False)
        checkout = actual_checkout(native, official_job_log(api, self.repository, native["id"]))
        base = self._verify_checkout(checkout)
        binding = replace(binding, original_job_id=native["id"], checkout_sha=checkout, base_sha=base)
        if not self._live() or self._run(api, binding)["run_attempt"] != binding.original_attempt:
            raise ValueError("Head/attempt changed during binding")
        db.execute("INSERT INTO bindings VALUES (?, ?, ?)", (key, fingerprint, json.dumps(asdict(binding))))
        return binding

    def _verify_checkout(self, checkout: str) -> str:
        """Authenticate checkout ancestry against the strict current PR identity."""
        api = self.client.api_for(self.repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"}, subsystem="reviewer-ci-repeat")  # type: ignore[attr-defined]

        def ref_sha(ref: str) -> str:
            result = _object(api(f"/repos/{self.repository}/git/ref/{quote(ref, safe='/')}", verb="GET"))
            obj = _object(result.get("object"))
            sha = obj.get("sha")
            if result.get("ref") != f"refs/{ref}" or obj.get("type") != "commit" or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise ValueError("Canonical native ref identity/type/SHA unavailable")
            return sha

        def target() -> tuple[str, str, str, str]:
            pr = _object(self.client.get_pull_request_metadata_strict(self.repository, self.pr_number))  # type: ignore[attr-defined]
            head, base = _object(pr.get("head")), _object(pr.get("base"))
            branch = base.get("ref")
            if (
                pr.get("number") != self.pr_number
                or pr.get("state") != "open"
                or head.get("sha") != self.head_sha
                or _object(head.get("repo")).get("full_name") != self.repository
                or _object(base.get("repo")).get("full_name") != self.repository
                or not isinstance(branch, str)
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch)
                or ".." in branch
                or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in branch.split("/"))
            ):
                raise ValueError("Strict PR head/base/repository identity unavailable")
            actual_base = ref_sha(f"heads/{branch}")
            if ref_sha(f"pull/{self.pr_number}/head") != self.head_sha:
                raise ValueError("Canonical PR head ref does not match strict PR head")
            merge = ""
            if checkout != self.head_sha:
                merge = ref_sha(f"pull/{self.pr_number}/merge")
                if merge != checkout or pr.get("merge_commit_sha") != merge:
                    raise ValueError("Canonical merge ref and strict PR merge identity do not match checkout")
            # base.sha in /pulls can be cached behind the actual branch tip.
            return head["sha"], branch, actual_base, merge

        identity = target()
        head, _branch, base, _merge = identity
        commit = _object(api(f"/repos/{self.repository}/git/commits/{checkout}", verb="GET"))
        if commit.get("sha") != checkout:
            raise ValueError("Native checkout commit identity mismatch")
        if checkout != head:
            parents = commit.get("parents")
            if not isinstance(parents, list) or len(parents) != 2 or [_object(parent).get("sha") for parent in parents] != [base, head]:
                raise ValueError("Checkout is neither exact PR head nor native synthetic merge of current base and head")
        if target() != identity:
            raise ValueError("Canonical PR refs changed during checkout verification")
        return base

    @staticmethod
    def _complete_attempt_catalog(api: Callable, path: str) -> list[dict]:
        def page(size: int, number: int) -> tuple[int, list[dict]]:
            catalog = _object(api(path, verb="GET", query={"per_page": size, "page": number}))
            total, rows = catalog.get("total_count"), catalog.get("jobs")
            if type(total) is not int or not 0 <= total <= 100 or not isinstance(rows, list) or len(rows) != max(0, min(size, total - (number - 1) * size)):
                raise ValueError("Incomplete job catalog")
            return total, [_object(item) for item in rows]

        try:
            total, entries = page(100, 1)
        except (GitHubRequestError, HTTPStatusError) as exc:
            status = exc.outcome.status if isinstance(exc, GitHubRequestError) else exc.response.status_code
            if status != 502:
                raise
            # GitHub may reject a large page while exact-attempt small pages work.
            # Limit fallback to five pages; prove their full, unique coverage.
            total, entries = page(20, 1)
            for number in range(2, (total + 19) // 20 + 1):
                page_total, rows = page(20, number)
                if page_total != total:
                    raise ValueError("Job catalog changed during pagination")
                entries.extend(rows)
        ids = [item.get("id") for item in entries]
        if len(ids) != total or any(not _positive(job_id) for job_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("Incomplete or duplicate job catalog")
        return entries

    def _native_job(self, api: Callable, job: RepeatJob, attempt: int, *, check_original: bool = True) -> dict:
        root = f"/repos/{self.repository}/actions/runs/{job.run_id}"
        entries = self._complete_attempt_catalog(api, f"{root}/attempts/{attempt}/jobs")
        selected = [item for item in entries if _object(item).get("name") == job.job_name and item.get("run_attempt") == attempt]
        if len(selected) != 1:
            raise ValueError("Selected job did not actually run in this attempt")
        native = selected[0]
        job_id = native.get("id")
        if not _positive(job_id) or native.get("run_id") != job.run_id or native.get("head_sha") != self.head_sha or (check_original and attempt == job.original_attempt and job_id != job.original_job_id):
            raise ValueError("Native job identity mismatch")
        return native

    def _attempt(self, api: Callable, job: RepeatJob, attempt: int) -> dict:
        native = self._native_job(api, job, attempt)
        job_id = native["id"]
        packet = {"run_id": job.run_id, "job_id": job_id, "attempt": attempt, "head_sha": self.head_sha, "checkout_sha": "unknown", "scenario": job.scenario, "status": "pending", "log_reference": f"https://api.github.com/repos/{self.repository}/actions/jobs/{job_id}/logs"}
        if native.get("status") != "completed":
            return packet
        if job.evidence_profile == DIRECT_RUNNER_OS:
            log = official_job_log(api, self.repository, job_id)
            return {**packet, **direct_runner_os_evidence(api, self.repository, job.run_id, attempt, self.head_sha, job.checkout_sha, native, log)}
        log = api(f"/repos/{self.repository}/actions/jobs/{job_id}/logs", verb="GET")
        if not isinstance(log, (str, bytes)) or len(log) > 262144:
            raise ValueError("Official log unavailable or exceeds 256 KiB")
        text = log.decode("utf-8", errors="strict") if isinstance(log, bytes) else log
        # The trusted existing job emits its own native-bound receipt. A green
        # conclusion, timestamp, copied receipt, or checkout association cannot
        # stand in for this evidence. Unknown/setup results never count.
        receipts = []
        for line in text.splitlines():
            if "AC_SCENARIO_RECEIPT: " in line:
                receipts.append(json.loads(line.split("AC_SCENARIO_RECEIPT: ", 1)[1], object_pairs_hook=_reject_duplicate_object))
        matching = [
            receipt
            for receipt in receipts
            if isinstance(receipt, dict)
            and all(receipt.get(key) == value for key, value in {"repository": self.repository, "pr_number": self.pr_number, "run_id": job.run_id, "job_id": job_id, "attempt": attempt, "head_sha": self.head_sha, "checkout_sha": job.checkout_sha, "scenario": job.scenario}.items())
        ]
        packet["log_sha256"] = hashlib.sha256(text.encode()).hexdigest()
        if len(matching) != 1:
            packet.update(status="unknown", reason="No unique official scenario and actual-checkout receipt")
            return packet
        receipt = matching[0]
        outcome = receipt.get("status")
        if outcome not in {"success", "assertion_failure", "setup_failure", "unknown"}:
            outcome = "unknown"
        if outcome == "success" and (native.get("conclusion") != "success" or receipt.get("executed") is not True):
            outcome = "unknown"
        packet.update(status=outcome, checkout_sha=job.checkout_sha, reason=str(receipt.get("reason", ""))[:1000])
        return packet

    def _advance(self, configured_job: RepeatJob | RepeatPolicy, request: RepeatRequest, *, allow_send: bool = True) -> dict:
        job = configured_job
        key = self._key(job)
        policy = json.dumps(asdict(job), sort_keys=True)
        packet: dict = {"job": job.key, "scenario": job.scenario, "requirement_id": request.requirement_id, "reason": request.reason, "requested_total": request.total, "status": "unknown", "attempts": []}
        send = None
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT policy, request, packet FROM requests WHERE key=?", (key,)).fetchone()
            if row and (row[0] != policy or json.loads(row[1])["context_identity"] != request.context_identity):
                return {**packet, "status": "blocked", "reason": "Retained policy/context changed; no new send authorized"}
            if row:
                request = RepeatRequest(**{**asdict(request), "total": max(request.total, json.loads(row[1])["total"])})
                packet["requested_total"] = request.total
                previous_packet = json.loads(row[2])
                if previous_packet["status"] == "assertion_failure" or previous_packet.get("abandoned"):
                    return previous_packet
            if self.reviewer is not None:
                owner = json.dumps(asdict(self.reviewer), sort_keys=True)
                prior_owner = db.execute("SELECT owner FROM reviewers WHERE key=?", (key,)).fetchone()
                if prior_owner and any(json.loads(prior_owner[0])[name] != getattr(self.reviewer, name) for name in ("backend_name", "backend_type", "model_name")):
                    return {**packet, "status": "blocked", "reason": "Independent reviewer owner changed"}
                db.execute("INSERT OR IGNORE INTO reviewers VALUES (?, ?)", (key, owner))
                if self.review_context is not None:
                    if self.review_context.context_identity != request.context_identity:
                        raise ValueError("Review context does not bind the authenticated request")
                    review_id = hashlib.sha256(json.dumps([key, request.context_identity, self.review_context.adoption_id, self.review_context.manifest_identity, self.reviewer.backend_name, self.reviewer.backend_type, self.reviewer.model_name], sort_keys=True).encode()).hexdigest()
                    db.execute("INSERT OR IGNORE INTO review_contexts VALUES (?, ?, ?, ?)", (key, review_id, json.dumps(asdict(self.review_context)), json.dumps(asdict(request))))
            try:
                if not self._live():
                    packet.update(status="stale", abandoned=True, reason="Live PR head changed; acquisition abandoned")
                elif request.context_identity != self.context_identity:
                    packet.update(status="blocked", reason="Reviewed context changed")
                else:
                    job = self._binding(db, configured_job, request)
                    api = self._api("read")
                    run = self._run(api, job)
                    latest = run["run_attempt"]
                    if not job.original_attempt <= latest < job.original_attempt + 3:
                        raise ValueError("Run attempt outside hard acquisition bound")
                    attempts = packet["attempts"]
                    for attempt in range(job.original_attempt, latest + 1):
                        attempts.append(self._attempt(api, job, attempt))
                        if attempts[-1]["status"] in {"assertion_failure", "setup_failure", "unknown"}:
                            break
                    if not self._live():
                        packet.update(status="stale", abandoned=True, reason="Live PR head changed during evidence read; acquisition abandoned")
                    elif self._run(api, job)["run_attempt"] != latest:
                        packet.update(status="pending", reason="Run attempt changed during evidence read; recollection required")
                    elif any(item["status"] == "assertion_failure" for item in attempts):
                        packet.update(status="assertion_failure", reason="Actual assertion failure retained; no rerun")
                    elif any(item["status"] in {"setup_failure", "unknown"} for item in attempts):
                        packet.update(status="environment_block", reason="Setup or unverified scenario evidence; no automatic retry")
                    elif any(item["status"] == "pending" for item in attempts):
                        packet.update(status="pending", reason="Selected job is not completed")
                    elif len(attempts) >= request.total:
                        packet.update(status="evidence_ready", reason="Verified repetitions supplied for reviewer decision")
                    else:
                        prior = db.execute("SELECT state FROM sends WHERE key=? AND attempt=?", (key, latest)).fetchone()
                        if prior:
                            packet.update(status=prior[0], reason="Retained single-job send; awaiting native attempt readback; never resend")
                        elif not allow_send:
                            packet.update(status="repeat_needed", reason="Next repeat requires current reviewed-context admission")
                        elif run.get("status") != "completed":
                            packet.update(status="pending", reason="Workflow still running")
                        else:
                            # Preflight auth before retaining a non-idempotent
                            # intent. The transport revalidates at wire time.
                            write_api = self._api("write")
                            if not self._live():
                                packet.update(status="stale", abandoned=True, reason="Head changed before send")
                            else:
                                db.execute("INSERT INTO sends VALUES (?, ?, ?, ?)", (key, latest, attempts[-1]["job_id"], "send_unknown"))
                                send = (api, write_api, attempts[-1]["job_id"], latest)
                                packet.update(status="send_unknown", reason="Durable intent committed before single-job POST")
            except Exception as exc:
                status = exc.outcome.status if isinstance(exc, GitHubRequestError) else exc.response.status_code if isinstance(exc, HTTPStatusError) else None
                accepted = db.execute("SELECT state FROM sends WHERE key=? ORDER BY attempt DESC LIMIT 1", (key,)).fetchone()
                retryable = status in {408, 425, 429, 500, 502, 503, 504} or isinstance(exc, (RequestError, TimeoutError, ConnectionError))
                if accepted and accepted[0] in {"accepted_pending", "send_unknown"} and retryable:
                    old_packet = json.loads(row[2]) if row else {}
                    old = old_packet.get("attempts", [])
                    merged = {(item["run_id"], item["attempt"]): item for item in old}
                    merged.update({(item["run_id"], item["attempt"]): item for item in packet["attempts"]})
                    terminal = old_packet.get("status") == "evidence_ready" or any(item["status"] in {"assertion_failure", "setup_failure", "unknown"} for item in old)
                    packet.update(
                        status=old_packet["status"] if terminal else accepted[0],
                        attempts=old if terminal else list(merged.values()),
                        readback_status="retryable_unavailable",
                        reason=f"Native read temporarily unavailable (HTTP {status or 'transport'}); retained send and verified evidence preserved, never resend",
                    )
                else:
                    detail = f": {exc}" if isinstance(exc, ValueError) else ""
                    packet.update(status="environment_block", permission_refused=status in {401, 403}, reason=f"Native CI evidence or Actions permission unavailable: HTTP {status or 'unknown'} {type(exc).__name__}{detail}")
            queued_packet = json.dumps(packet)
            db.execute("INSERT OR REPLACE INTO requests VALUES (?, ?, ?, ?)", (key, policy, json.dumps(asdict(request)), queued_packet))
            db.commit()
        if send is not None:
            assert isinstance(job, RepeatJob)
            api, write_api, job_id, attempt = send
            state = "accepted_pending"
            refusal = ""
            try:
                # No POST retry: a lost response remains an unresolved intent.
                target = RerunTarget(self.repository, self.pr_number, self.head_sha, job.workflow_id, job.workflow_path, job.run_id, attempt, job_id)
                end_ci_read_phase("reviewer-ci-repeat")
                with ci_effect_authority() as still_current:
                    post_current_job_rerun(self.client, api, write_api, target, still_current)
            except RerunRefused as exc:
                refusal = str(exc)
                state = "stale" if refusal == "stale_head" else "pending"
                if state == "stale":
                    packet["abandoned"] = True
                elif refusal == "permission_refused":
                    state = "environment_block"
                    packet["permission_refused"] = True
            except GitHubRequestError as exc:
                state = "environment_block" if exc.outcome.status in {401, 403} else "send_unknown"
            except Exception:
                state = "send_unknown"
            packet.update(status=state, reason=f"Single-job rerun withheld before send ({refusal})" if refusal else "Single-job rerun awaiting official exact-attempt evidence; no automatic resend")
            with self._db() as db:
                if refusal:
                    # Only this provably unsent reservation can be released.
                    db.execute("DELETE FROM sends WHERE key=? AND attempt=? AND job=? AND state='send_unknown'", (key, attempt, job_id))
                else:
                    db.execute("UPDATE sends SET state=? WHERE key=? AND attempt=?", (state, key, attempt))
                db.execute("UPDATE requests SET packet=? WHERE key=? AND packet=?", (json.dumps(packet), key, queued_packet))
            logger.info("Reviewer CI evidence acquisition repo={} pr={} head={} job={} state={}", self.repository, self.pr_number, self.head_sha, job.key, state)
        return packet


def configured_repeat_service(client: object, repository: str, pr_number: int, head_sha: str, context_identity: str, requirement_ids: tuple[str, ...]) -> ReviewerCIRepeat:
    root = Path.home() / ".auto-coder"
    policy, ledger = root / "reviewer-ci-repeat.toml", root / "reviewer-ci-repeat.sqlite3"
    override = tuple(os.environ.get(name, "") for name in ("AUTO_CODER_CI_REPEAT_POLICY", "AUTO_CODER_CI_REPEAT_LEDGER", "AUTO_CODER_CI_REPEAT_TARGET"))
    if any(override):
        if not all(override) or not Path(override[0]).is_absolute() or not Path(override[1]).is_absolute():
            raise ValueError("CI repeat experiment requires absolute policy/ledger paths and one exact target")
        if not re.fullmatch(r"[\w.-]+/[\w.-]+#[1-9][0-9]*@[0-9a-f]{40}", override[2]):
            raise ValueError("Invalid exact CI repeat experiment target")
        policy, ledger = Path(override[0]), Path(override[1])
        if override[2] != f"{repository}#{pr_number}@{head_sha}":
            return ReviewerCIRepeat(client, (), ledger, repository, pr_number, head_sha, context_identity, requirement_ids)
    return ReviewerCIRepeat(client, load_repeat_jobs(policy), ledger, repository, pr_number, head_sha, context_identity, requirement_ids)


def repeat_continuation_due(client: object, repository: str, pr_number: int, head_sha: str) -> bool:
    """Refresh only previously authenticated requests, before saved-result reuse."""
    try:
        service = configured_repeat_service(client, repository, pr_number, head_sha, "", ())
    except (ValueError, TypeError, OSError):
        return False
    if not service.jobs or not service.path.exists():
        return False
    try:
        service.abandon_previous_heads()
        for job in service.jobs:
            with service._db() as db:
                row = db.execute("SELECT request FROM requests WHERE key=?", (service._key(job),)).fetchone()
            if row:
                request = RepeatRequest(**json.loads(row[0]))
                service.context_identity = request.context_identity
                service._advance(job, request, allow_send=False)
        return service.changed()
    except (OSError, sqlite3.Error):
        logger.warning("Reviewer CI evidence continuation state unavailable repo={} pr={}; retained intents cannot resend", repository, pr_number)
        return False
