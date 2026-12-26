"""Opt-in Outliner PR scheduler; native process-issues retains all review authority."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from loguru import logger

from .lock_manager import LockManager

REPO = "outliner-online/outliner"
BOT = "outliner-online-reviewer[bot]"
SHA = re.compile(r"[0-9a-f]{40}")
WORKFLOWS = {".github/workflows/ci.yml": "CI", ".github/workflows/ci-onprem.yml": "On-premises Compose"}


class CIObservationUnavailable(ValueError):
    """This target lacks consistent CI evidence; unrelated PRs may proceed."""


@dataclass(frozen=True)
class Settings:
    source: Path
    revision: str
    python: Path
    workspace: Path
    state: Path
    only: int | None = None
    interval: int = 150
    legacy_root: Path | None = None
    legacy_exit: Path | None = None
    legacy_pr: int | None = None
    legacy_heads: tuple[str, ...] = ()
    expected_head: str | None = None
    auto_merge: bool = False
    recovery_baseline: str | None = None


@dataclass(frozen=True)
class PrimaryCI:
    run_id: int
    attempt: int
    head: str
    status: str
    conclusion: str | None
    workflow_id: int = 0
    workflow_path: str = ""

    @property
    def successful(self) -> bool:
        return self.status == "completed" and self.conclusion == "success"

    @property
    def actionable(self) -> bool:
        return self.status == "completed" and self.conclusion in {"failure", "timed_out"}


def write_json(path: Path, value: dict) -> None:
    """Publish receipts durably before any possible external effect."""
    temporary = path.with_suffix(".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    sync_directory(path.parent)


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def lock(stack: ExitStack, path: Path) -> int:
    stream = stack.enter_context(path.open("a"))
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return stream.fileno()


class GitHub:
    """Same repository-bound authentication and REST adapter as the native CLI."""

    def __init__(self, client=None) -> None:
        from .util.gh_cache import create_controller_client

        self.client = client if client is not None else create_controller_client(REPO)
        identity = self.client.get_authenticated_controller_identity(REPO)
        if not identity.login or type(identity.account_id) is not int or identity.account_id <= 0:
            raise ValueError("unexpected_controller_identity")
        reviewer = self.client.reviewer_app_identity(REPO)
        if reviewer.login != BOT or type(reviewer.app_id) is not int or reviewer.app_id <= 0:
            raise ValueError("unexpected_reviewer_app")
        self.api = self.client.api_for(REPO, extra_headers={"Cache-Control": "no-cache, no-store"})
        account = self.api(f"/users/{quote(reviewer.login, safe='')}", verb="GET", timeout=25)
        reviewer_id = account["id"]
        if account["login"] != reviewer.login or type(reviewer_id) is not int or reviewer_id <= 0 or reviewer_id == identity.account_id:
            raise ValueError("unexpected_reviewer_account")
        self.reviewer_login = reviewer.login
        self.account_id = reviewer_id

    def get(self, suffix: str, **query):
        return self.api(f"/repos/{REPO}/{suffix}", verb="GET", query=query, timeout=25)

    def pages(self, suffix: str, key: str | None = None, **query) -> list:
        result = []
        for page in range(1, 101):
            response = self.get(suffix, per_page=100, page=page, **query)
            batch = response[key] if key else response
            if not isinstance(batch, list):
                raise ValueError("invalid_page")
            result.extend(batch)
            if len(batch) < 100:
                return result
        raise ValueError("pagination_bound")

    def candidates(self, only: int | None) -> list:
        if only is not None:
            return [self.get(f"pulls/{only}")]
        return self.pages("pulls", state="open", base="main", sort="created", direction="asc")

    def current(self, number: int):
        return self.get(f"pulls/{number}")

    def ci(self, head: str) -> PrimaryCI | None:
        def selected() -> PrimaryCI | None:
            runs = self.pages("actions/runs", "workflow_runs", head_sha=head, event="pull_request")
            matching = [run for run in runs if run["name"] == "CI" and run["head_sha"] == head and run["event"] == "pull_request"]
            latest = max(matching, key=lambda run: (int(run["id"]), int(run["run_attempt"])), default=None)
            return snapshot(latest) if latest is not None else None

        def snapshot(run: dict) -> PrimaryCI:
            if run["head_sha"] != head or run["name"] != "CI" or run["event"] != "pull_request" or type(run["id"]) is not int or run["id"] <= 0 or type(run["run_attempt"]) is not int or run["run_attempt"] <= 0:
                raise CIObservationUnavailable("invalid_primary_ci_identity")
            return PrimaryCI(run["id"], run["run_attempt"], head, run["status"], run["conclusion"])

        latest = selected()
        if latest is None:
            return None
        # Read the run itself, then reject any newer run/attempt or state change.
        exact = snapshot(self.get(f"actions/runs/{latest.run_id}"))
        return exact if exact == latest == selected() else None

    def reviewed(self, number: int, head: str, *, published: bool = False) -> bool:
        return any(
            review.get("commit_id") == head
            and (review.get("user") or {}).get("login") == self.reviewer_login
            and (review.get("user") or {}).get("id") == self.account_id
            and (not published or (review.get("state") in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"} and isinstance(review.get("submitted_at"), str) and bool(review["submitted_at"])))
            for review in self.pages(f"pulls/{number}/reviews")
        )

    def workflow_ci(self, head: str, number: int, workflow: int, path: str, failed_run: int = 0, failed_attempt: int = 0) -> PrimaryCI | None:
        """Join a configured workflow, immutable attempt and current native selection."""
        definition = self.get(f"actions/workflows/{workflow}")
        if type(definition.get("id")) is not int or (definition.get("id"), definition.get("path"), definition.get("name"), definition.get("state")) != (workflow, path, WORKFLOWS[path], "active"):
            return None

        def snapshot(run: dict) -> PrimaryCI:
            if (
                type(run.get("workflow_id")) is not int
                or run.get("workflow_id") != workflow
                or run.get("path") != path
                or run.get("name") != WORKFLOWS[path]
                or run.get("head_sha") != head
                or run.get("event") != "pull_request"
                or (run.get("repository") or {}).get("full_name") != REPO
                or [p.get("number") for p in run.get("pull_requests", [])] != [number]
                or any(type(p.get("number")) is not int for p in run.get("pull_requests", []))
                or type(run.get("id")) is not int
                or run["id"] <= 0
                or type(run.get("run_attempt")) is not int
                or run["run_attempt"] <= 0
            ):
                raise CIObservationUnavailable("invalid_recovery_workflow_identity")
            return PrimaryCI(run["id"], run["run_attempt"], head, run["status"], run["conclusion"], workflow, path)

        if failed_run:
            failed = snapshot(self.get(f"actions/runs/{failed_run}/attempts/{failed_attempt}"))
            if (failed.run_id, failed.attempt) != (failed_run, failed_attempt) or not failed.actionable:
                return None

        def selected() -> PrimaryCI | None:
            runs = self.pages(f"actions/workflows/{workflow}/runs", "workflow_runs", head_sha=head, event="pull_request")
            matching = [r for r in runs if r.get("head_sha") == head and r.get("event") == "pull_request"]
            latest = max(matching, key=lambda r: (int(r["id"]), int(r["run_attempt"])), default=None)
            return snapshot(latest) if latest is not None else None

        latest = selected()
        if latest is None:
            return None
        exact = snapshot(self.get(f"actions/runs/{latest.run_id}"))
        return exact if exact == latest == selected() else None

    def failed_ci(self, head: str, number: int) -> PrimaryCI | None:
        """Return a configured failure or unsettled observation, never infer success."""
        runs = self.pages("actions/runs", "workflow_runs", head_sha=head, event="pull_request")
        for path in WORKFLOWS:
            matching = [r for r in runs if r.get("path") == path and r.get("head_sha") == head and r.get("event") == "pull_request"]
            latest = max(matching, key=lambda r: (int(r["id"]), int(r["run_attempt"])), default=None)
            if latest is not None:
                observed = self.workflow_ci(head, number, latest["workflow_id"], path)
                if observed is None:
                    raise CIObservationUnavailable("inconsistent_failed_workflow_selection")
                if not observed.successful:
                    return observed
        return None


def pr_identity(pr: dict) -> tuple[int, str] | None:
    """Validate the fixed repository/base/URL scope for open or merged readbacks."""
    number = pr["number"]
    head = pr["head"]["sha"]
    if type(number) is not int or number <= 0 or not isinstance(head, str) or not SHA.fullmatch(head):
        raise ValueError("invalid_target")
    if pr["base"]["repo"]["full_name"] != REPO or pr["base"]["ref"] != "main" or pr["html_url"] != f"https://github.com/{REPO}/pull/{number}" or pr["draft"] is not False:
        return None
    return number, head


def target(pr: dict) -> tuple[int, str] | None:
    identity = pr_identity(pr)
    return identity if pr["state"] == "open" and not pr.get("merged", False) else None


def merged_head(pr: dict, admitted: tuple[int, str]) -> bool:
    """Observe integration, never infer it from native exit/result text."""
    merge_sha = pr.get("merge_commit_sha")
    return pr_identity(pr) == admitted and pr["state"] == "closed" and pr.get("merged") is True and isinstance(merge_sha, str) and SHA.fullmatch(merge_sha) is not None


def recovery_baseline(value: str) -> tuple[str, int, int, int, str]:
    """Parse the immutable failed scheduling identity, never an event verdict."""
    if not re.fullmatch(r"[0-9a-f]{40}:[1-9][0-9]*:[1-9][0-9]*:[1-9][0-9]*:\.github/workflows/(?:ci|ci-onprem)\.yml", value):
        raise ValueError("invalid_ci_recovery_baseline")
    head, workflow, run, attempt, path = value.split(":")
    return head, int(workflow), int(run), int(attempt), path


def fresh_recovery(github: GitHub, number: int, baseline: str) -> PrimaryCI | None:
    head, workflow, run, attempt, path = recovery_baseline(baseline)
    if target(github.current(number)) != (number, head):
        return None
    ci = github.workflow_ci(head, number, workflow, path, run, attempt)
    if ci is None or not ci.successful or ci.head != head or (ci.workflow_id, ci.workflow_path) != (workflow, path) or (ci.run_id, ci.attempt) <= (run, attempt) or github.reviewed(number, head) or target(github.current(number)) != (number, head):
        return None
    return ci


def independent_review_absent(number: int, head: str) -> bool:
    """Absence checks supplement, never replace, scoped invocation evidence."""
    from .adversarial_validation_attempts import AdversarialValidationAttemptRepository
    from .deferred_pr_validation import DeferredPRValidationStore
    from .editable_review import REVIEW_OUTPUT_PREFIX
    from .effective_decision_application import EffectiveDecisionStore
    from .local_review_repair import LocalReviewRepairRequest, LocalReviewRepairStore, local_review_repair_db_path
    from .review_audit import ExecutionMode, ReviewAuditStore, StorageHealth

    if AdversarialValidationAttemptRepository(REPO).latest_sequence(number, head):
        return False
    pending = DeferredPRValidationStore(REPO).load(number)
    if pending is not None and pending.head_sha == head:
        return False
    retained = EffectiveDecisionStore(REPO).load(number)
    if retained is not None and (not retained.head_sha or retained.head_sha == head):
        return False
    legacy_path = local_review_repair_db_path(REPO)
    if legacy_path.exists():
        lookup = LocalReviewRepairRequest(REPO, number, REPO, "", "", (), "")
        if LocalReviewRepairStore(legacy_path).get_unfinished(lookup, feedback_prefix=REVIEW_OUTPUT_PREFIX, recover_dead_owners=False) is not None:
            return False
    audit = ReviewAuditStore().get_related_evaluations(REPO, "pr", str(number), review_kind="pr_adversarial")
    return audit.health is not StorageHealth.UNAVAILABLE and not audit.truncated and not any((not record.reviewed_generation or record.reviewed_generation == head) and record.execution_mode is not ExecutionMode.BYPASSED for record in audit.records)


def repair_baseline(receipt: Path, number: int, head: str, explicit: str | None = None) -> str | None:
    """Only a completed, bound repair evaluation can release its review slot."""
    try:
        attempt = json.loads((receipt / "attempt.json").read_text())
        outcome = json.loads((receipt / "outcome.json").read_text())
        result = json.loads((receipt / "result.json").read_text())
        if type(attempt["number"]) is not int or type(outcome["exit"]) is not int or (attempt["repository"], attempt["number"], attempt["head"]) != (REPO, number, head) or outcome["exit"] != 0:
            return None
        if outcome["state"] not in {"uncertain", "native_repair_evaluated"}:
            return None
        if explicit is None and (attempt.get("route") != "native_repair" or outcome["state"] != "native_repair_evaluated"):
            return None
        if explicit is not None and attempt.get("failure_baseline") not in {None, explicit}:
            return None
        if result.get("independent_review") != {"repository": REPO, "number": number, "head": head, "state": "not_started"}:
            return None
        # The native CI adapter reports this disposition only for confirmed
        # delivery. Deferred/failed/unknown transport does not release review.
        if (
            type(result["schema_version"]) is not int
            or result["schema_version"] != 1
            or not isinstance(result["invocation_id"], str)
            or not result["invocation_id"]
            or type(result["target_number"]) is not int
            or (result["repository"], result["target_number"], result["target_type"], result["execution_origin"]) != (REPO, number, "pr", "ordinary-explicit-process-issues")
            or result["target_outcome"] not in {"success", "deferred"}
            or result["repair"]["disposition"] != "accepted_or_uncertain"
        ):
            return None
        baseline = explicit or attempt["failure_baseline"]
        if recovery_baseline(baseline)[0] != head:
            return None
        return baseline
    except (OSError, ValueError, KeyError, TypeError):
        return None


def history_digest(receipt: Path) -> str:
    digest = hashlib.sha256()
    for name in ("attempt.json", "outcome.json", "result.json"):
        content = (receipt / name).read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def recovery_receipt(path: Path | None, number: int, baseline: str) -> PrimaryCI | None:
    """Authenticate the local reservation against unchanged original evidence."""
    try:
        if path is None or path.name != "attempt.json" or path.parent.name != "recovered-review":
            return None
        head = recovery_baseline(baseline)[0]
        retained = path.parent.parent
        reservation = json.loads(path.read_text())
        if (retained.name, retained.parent.name) != (head, str(number)) or (reservation["repository"], reservation["number"], reservation["head"], reservation["route"], reservation["state"], reservation["recovery_baseline"]) != (REPO, number, head, "native_review", "uncertain", baseline):
            return None
        if reservation["history_digest"] != history_digest(retained) or repair_baseline(retained, number, head, baseline) != baseline:
            return None
        _, workflow, _, _, workflow_path = recovery_baseline(baseline)
        if any(type(reservation[key]) is not int or reservation[key] <= 0 for key in ("ci_run_id", "ci_attempt")):
            return None
        return PrimaryCI(reservation["ci_run_id"], reservation["ci_attempt"], head, "completed", "success", workflow, workflow_path)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def external_worker(proc: Path = Path("/proc")) -> bool:
    """Fail closed if this host cannot inventory ordinary native workers."""
    if not (proc / "self/cmdline").is_file():
        raise RuntimeError("process_inventory_unavailable")
    for directory in proc.iterdir():
        if not directory.name.isdigit():
            continue
        try:
            args = (directory / "cmdline").read_bytes().split(b"\0")
        except FileNotFoundError:
            continue
        # Permission errors are intentionally not treated as proof of absence.
        if b"process-issues" in args and (b"auto_coder.cli" in args or any(Path(os.fsdecode(arg)).name == "auto-coder" for arg in args if arg)):
            return True
    return False


def environment(settings: Settings, evidence: Path) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT", "PYTHONHOME", "AUTO_CODER_SOURCE_REVISION", "AUTO_CODER_BUILD_IDENTITY_FILE"):
        env.pop(key, None)
    env.update(
        PYTHONPATH=str(settings.source / "src"),
        AUTO_CODER_WORKSPACE_ROOT=str(settings.workspace),
        AUTO_CODER_LOCAL_CI_EVIDENCE_DIR=str(evidence),
        AUTO_CODER_DISABLE_AUTO_UPDATE="1",
        MUSE_NO_AUTO_UPDATE="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return env


def preflight(settings: Settings, evidence: Path) -> dict[str, str]:
    def git(directory: Path, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(directory), *args], text=True, stderr=subprocess.DEVNULL, timeout=25).strip()

    if os.getuid() == 0 or settings.source == settings.workspace or settings.source in settings.workspace.parents or settings.workspace in settings.source.parents:
        raise ValueError("isolated_nonroot_checkout_required")
    if git(settings.source, "rev-parse", "HEAD") != settings.revision:
        raise ValueError("source_revision_mismatch")
    if Path(__file__).resolve() != settings.source / "src/auto_coder/development_review_supervisor.py":
        raise ValueError("supervisor_source_mismatch")
    for directory in (settings.source, settings.workspace):
        if git(directory, "--no-optional-locks", "status", "--porcelain"):
            raise ValueError("dirty_checkout")
    if not (settings.workspace / ".git").is_dir():
        raise ValueError("dedicated_clone_required")
    origins = git(settings.workspace, "config", "--no-includes", "--get-all", "remote.origin.url").splitlines()
    if origins not in ([f"https://github.com/{REPO}.git"], [f"https://github.com/{REPO}"], [f"git@github.com:{REPO}.git"]):
        raise ValueError("unexpected_origin")
    env = environment(settings, evidence)
    # Fixed local smoke program, never supplied by a PR or reviewer.
    smoke = (
        "from auto_coder.automation_config import AutomationConfig\n"
        "from auto_coder.lock_manager import LockManager\n"
        "from pathlib import Path\n"
        "import auto_coder.cli\n"
        f"if Path(auto_coder.cli.__file__).resolve() != Path({str(settings.source / 'src/auto_coder/cli.py')!r}):\n"
        "    raise RuntimeError('native_source_mismatch')\n"
        f"c = AutomationConfig(repo_name={REPO!r})\n"
        "if c.VERIFICATION_PROBE_CONFIGURATION_ERROR is not None or c.VERIFICATION_PROBE_CONFIGURATION.enabled is not False:\n"
        "    raise RuntimeError('verification_probes_not_disabled')\n"
        "if LockManager().lock_file_path != Path.cwd()/'.git/auto-coder.lock':\n"
        "    raise RuntimeError('unexpected_native_lock')\n"
    )
    subprocess.run([str(settings.python), "-B", "-c", smoke], cwd=settings.workspace, env=env, timeout=35, check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return env


def run_child(settings: Settings, number: int, attempt: Path, env: dict[str, str], descriptors: tuple[int, ...], admitted_head: str | None = None) -> int:
    if settings.auto_merge and (admitted_head is None or not SHA.fullmatch(admitted_head)):
        raise ValueError("missing_admitted_head")
    command = [
        str(settings.python),
        "-B",
        "-m",
        "auto_coder.cli",
        "process-issues",
        "--repo",
        REPO,
        "--only",
        f"https://github.com/{REPO}/pull/{number}",
        *(["--auto-merge", "--ignore-dependabot-prs"] if settings.auto_merge else ["--review-without-merge", "--no-auto-merge"]),
        *(["--outliner-admitted-head", admitted_head or ""] if settings.auto_merge else []),
        "--no-auto-merge-dependabot-prs",
        "--skip-main-update",
        "--no-force-clean-before-checkout",
        "--disable-webhook",
        "--log-level",
        "INFO",
        "--result-file",
        str(attempt / "result.json"),
        "--log-file",
        str(attempt / "operator.log"),
    ]
    reservation = json.loads((attempt / "attempt.json").read_text())
    if reservation.get("recovery_baseline"):
        if settings.auto_merge:
            raise ValueError("recovery_requires_review_only")
        command.extend(["--review-after-ci-recovery", reservation["recovery_baseline"], "--review-recovery-receipt", str(attempt / "attempt.json")])
    return subprocess.run(command, cwd=settings.workspace, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=descriptors).returncode


class Supervisor:
    def __init__(self, settings: Settings, github: GitHub, descriptors: tuple[int, ...]):
        self.settings = settings
        self.github = github
        self.descriptors = descriptors
        self.details: dict = {}

    def status(self, state: str, **details: object) -> None:
        write_json(
            self.settings.state / "status.json",
            {
                "state": state,
                "repository": REPO,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "pid": os.getpid(),
                **self.details,
                **details,
            },
        )

    def cycle(self) -> str:
        settings, github = self.settings, self.github
        if external_worker() or LockManager(cwd=settings.workspace).is_locked():
            return "existing_runner"
        if settings.legacy_exit is not None and not settings.legacy_exit.is_file():
            return "legacy_in_flight"
        candidates = [candidate for pr in github.candidates(settings.only) if (candidate := target(pr)) is not None]
        self.details = {"eligible": len(candidates), "observed": [], "auto_merge": settings.auto_merge}
        observations = self.details["observed"]
        for admitted in candidates:
            number, head = admitted
            if settings.only is not None and number != settings.only:
                raise ValueError("pinned_target_mismatch")
            if settings.expected_head is not None and head != settings.expected_head:
                observations.append({"number": number, "head": head, "state": "changed_head_or_scope"})
                continue
            receipt = settings.state / REPO / str(number) / head
            reason = None
            baseline = None
            recovery = False
            if number == settings.legacy_pr and settings.legacy_root is not None and (head in settings.legacy_heads or (settings.legacy_root / head).exists()):
                reason = "legacy_receipt"
            elif receipt.exists() and settings.auto_merge:
                # Auto-merge never reopens an existing head reservation.
                reason = "existing_receipt"
            elif receipt.exists():
                baseline = repair_baseline(receipt, number, head, settings.recovery_baseline)
                if baseline is None or (receipt / "recovered-review").exists() or not independent_review_absent(number, head):
                    reason = "historical_scope_or_review_absence_unproved" if baseline is None and settings.recovery_baseline else "existing_receipt"
                else:
                    try:
                        ci = fresh_recovery(github, number, baseline)
                    except CIObservationUnavailable:
                        ci = None
                    if ci is None:
                        reason = "required_ci"
                    else:
                        recovery = True
                        repair = False
                        receipt = receipt / "recovered-review"
            elif settings.recovery_baseline is not None:
                reason = "missing_historical_receipt"
            elif target(github.current(number)) != admitted:
                reason = "changed_head_or_scope"
            else:
                try:
                    ci = github.ci(head)
                    repair = ci is not None and ci.actionable and settings.only == number
                    if (ci is None and settings.only != number) or (ci is not None and not (ci.successful or repair)):
                        reason = "required_ci"
                    elif ci is not None and ci.successful and settings.only != number and github.reviewed(number, head):
                        reason = "already_reviewed"
                    else:
                        failed = github.failed_ci(head, number)
                        if failed is not None:
                            ci = failed
                        # Failed CI is an explicit development repair, never broad discovery.
                        repair = ci is not None and ci.actionable and settings.only == number
                        if ci is None or not (ci.successful or repair):
                            reason = "required_ci"
                        elif not repair and settings.only == number and github.reviewed(number, head):
                            reason = "already_reviewed"
                except CIObservationUnavailable:
                    reason = "required_ci"
            observations.append({"number": number, "head": head, "state": reason or "eligible"})
            if reason is not None:
                continue
            assert ci is not None
            evidence = settings.state / REPO / "ci-evidence" / str(number) / head
            evidence.mkdir(parents=True, mode=0o700, exist_ok=True)
            env = preflight(settings, evidence)
            # Repeat fresh observations after preflight and immediately before the effect.
            if external_worker() or LockManager(cwd=settings.workspace).is_locked():
                return "existing_runner"
            if target(github.current(number)) != admitted:
                observations[-1]["state"] = "eligibility_changed"
                continue
            try:
                current_ci = fresh_recovery(github, number, baseline) if recovery and baseline else github.workflow_ci(head, number, ci.workflow_id, ci.workflow_path) if repair else github.ci(head)
                if not recovery and not repair and current_ci == ci:
                    current_ci = github.failed_ci(head, number) or current_ci
            except CIObservationUnavailable:
                current_ci = None
            if current_ci != ci or (not repair and github.reviewed(number, head)) or (recovery and not independent_review_absent(number, head)):
                observations[-1]["state"] = "eligibility_changed"
                continue
            receipt.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            receipt.mkdir(mode=0o700)
            failure_baseline = f"{head}:{ci.workflow_id}:{ci.run_id}:{ci.attempt}:{ci.workflow_path}" if repair else None
            write_json(
                receipt / "attempt.json",
                {
                    "repository": REPO,
                    "number": number,
                    "head": head,
                    "state": "uncertain",
                    "route": "native_repair" if repair else "native_review",
                    "auto_merge": settings.auto_merge,
                    "ci_run_id": ci.run_id,
                    "ci_attempt": ci.attempt,
                    **({"failure_baseline": failure_baseline} if repair else {}),
                    **({"recovery_baseline": baseline, "history_digest": history_digest(receipt.parent)} if recovery else {}),
                },
            )
            # Persist the reservation's directory entries before any external effect.
            for ancestor in receipt.parents:
                sync_directory(ancestor)
                if ancestor == settings.state.parent:
                    break
            self.details.update(number=number, head=head)
            self.status("running")
            logger.info("running PR {}", number)
            code = run_child(settings, number, receipt, env, self.descriptors, **({"admitted_head": head} if settings.auto_merge else {}))
            outcome = "uncertain"
            try:
                current = github.current(number) if settings.auto_merge else None
                if current is not None and merged_head(current, admitted):
                    # Readback proves integration, not which actor caused it. Even
                    # a lost/nonzero child response cannot undo that observation.
                    outcome = "merge_observed"
                result = json.loads((receipt / "result.json").read_text())
                bound = (
                    result["schema_version"] == 1
                    and bool(result["invocation_id"])
                    and result["repository"] == REPO
                    and result["target_number"] == number
                    and result["target_type"] == "pr"
                    and result["execution_origin"] == "ordinary-explicit-process-issues"
                    and result["target_outcome"] in {"success", "deferred"}
                )
                if outcome != "merge_observed" and code == 0 and bound and target(current if current is not None else github.current(number)) == admitted:
                    if repair:
                        outcome = "native_repair_evaluated"
                    elif github.reviewed(number, head, published=True):
                        outcome = "native_review_observed"
            except (OSError, ValueError, KeyError, TypeError):
                pass
            observations[-1]["state"] = outcome
            write_json(receipt / "outcome.json", {"exit": code, "state": outcome, **({"merge_commit_sha": current["merge_commit_sha"]} if outcome == "merge_observed" and current is not None else {})})
            return outcome
        return "idle"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "python", "workspace", "state"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--only", type=int)
    parser.add_argument("--expected-head", help="require this exact PR head with --only")
    parser.add_argument("--recover-workflow", choices=tuple(WORKFLOWS), help="explicit historical receipt recovery; requires exact target, native workflow/run/attempt and --once")
    parser.add_argument("--workflow-id", type=int)
    parser.add_argument("--failed-run", type=int)
    parser.add_argument("--failed-attempt", type=int)
    parser.add_argument("--interval", type=int, default=150)
    parser.add_argument("--once", action="store_true", help="one bounded cycle, at most one child")
    parser.add_argument("--auto-merge", action="store_true", help="opt in to ordinary native exact-PR merge gates; retained heads are never retried")
    migration = parser.add_mutually_exclusive_group(required=True)
    migration.add_argument("--fresh-start", action="store_true")
    migration.add_argument("--legacy-root", type=Path)
    parser.add_argument("--legacy-exit", type=Path)
    parser.add_argument("--legacy-pr", type=int)
    parser.add_argument("--legacy-head", action="append", default=[])
    args = parser.parse_args(argv)
    if not SHA.fullmatch(args.revision) or (args.only is not None and args.only <= 0) or not 15 <= args.interval <= 900:
        parser.error("invalid revision, PR number or interval (15..900)")
    if args.expected_head is not None and (args.only is None or not SHA.fullmatch(args.expected_head)):
        parser.error("expected-head requires --only and a full lowercase commit SHA")
    explicit_recovery = any(value is not None for value in (args.recover_workflow, args.workflow_id, args.failed_run, args.failed_attempt))
    if explicit_recovery and (not args.recover_workflow or args.only is None or args.expected_head is None or not args.once or any(type(value) is not int or value <= 0 for value in (args.workflow_id, args.failed_run, args.failed_attempt))):
        parser.error("historical recovery requires --only, --expected-head, --once, --recover-workflow, --workflow-id, --failed-run and --failed-attempt")
    if explicit_recovery and args.auto_merge:
        parser.error("historical recovery requires review-only mode (omit --auto-merge)")
    has_legacy_args = bool(args.legacy_exit or args.legacy_pr is not None or args.legacy_head)
    if args.legacy_root and (args.legacy_exit is None or args.legacy_pr is None or args.legacy_pr <= 0):
        parser.error("legacy-root requires legacy-exit and a positive legacy-pr")
    if not args.legacy_root and has_legacy_args:
        parser.error("legacy migration options require legacy-root")
    if not all(SHA.fullmatch(head) for head in args.legacy_head):
        parser.error("invalid legacy head")
    if not args.python.is_file():
        parser.error("python interpreter is missing")
    settings = Settings(
        args.source.resolve(strict=True),
        args.revision,
        args.python.absolute(),
        args.workspace.resolve(strict=True),
        args.state.resolve(),
        args.only,
        args.interval,
        args.legacy_root.resolve(strict=True) if args.legacy_root else None,
        args.legacy_exit.resolve() if args.legacy_exit else None,
        args.legacy_pr,
        tuple(args.legacy_head),
        args.expected_head,
        auto_merge=args.auto_merge,
        recovery_baseline=f"{args.expected_head}:{args.workflow_id}:{args.failed_run}:{args.failed_attempt}:{args.recover_workflow}" if explicit_recovery else None,
    )
    # Fixed per-repository ownership, independent of the selected receipt directory.
    singleton = Path.home() / ".auto-coder/outliner-development"
    singleton.mkdir(parents=True, mode=0o700, exist_ok=True)
    settings.state.mkdir(parents=True, mode=0o700, exist_ok=True)
    logger.remove()
    log_format = "{time} | {level} | {file}:{function}:{line} | {message}"
    logger.add(sys.stderr, colorize=True, format=log_format)
    logger.add(settings.state / "supervisor.log", rotation="1 MB", retention=3, format=log_format)
    with ExitStack() as stack:
        try:
            descriptors = [lock(stack, singleton / "supervisor.lock")]
            if settings.legacy_root is not None:
                descriptors.append(lock(stack, settings.legacy_root / "supervisor.lock"))
        except BlockingIOError:
            logger.warning("existing_supervisor")
            return 2
        # Authentication stays lazy until the worker/migration wait fences clear.
        supervisor = None
        while True:
            try:
                if external_worker() or LockManager(cwd=settings.workspace).is_locked():
                    state = "existing_runner"
                elif settings.legacy_exit is not None and not settings.legacy_exit.is_file():
                    state = "legacy_in_flight"
                else:
                    if supervisor is None:
                        supervisor = Supervisor(settings, GitHub(), tuple(descriptors))
                    state = supervisor.cycle()
                if supervisor is not None:
                    supervisor.status(state)
                else:
                    write_json(settings.state / "status.json", {"state": state, "repository": REPO, "checked_at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid()})
                logger.info(state)
            except Exception as error:
                # Never log exception text, HTTP bodies, argv or environment credentials.
                logger.warning("held: {}", type(error).__name__)
                if supervisor is not None:
                    supervisor.status("held", error=type(error).__name__)
                else:
                    write_json(settings.state / "status.json", {"state": "held", "error": type(error).__name__, "checked_at": datetime.now(timezone.utc).isoformat(), "pid": os.getpid()})
                if args.once:
                    return 1
            if args.once:
                return 0
            time.sleep(settings.interval)


if __name__ == "__main__":
    # This mask protects the standalone daemon's state. Do not leak a
    # process-global change to a caller running main() in its own process.
    os.umask(0o077)
    raise SystemExit(main())
