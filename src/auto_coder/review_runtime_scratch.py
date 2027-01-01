"""Controller-only allocation and guarded execution for opted-in review suites."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import stat
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable, Iterator

from .ci_review_logs import review_runtime_inputs
from .invocation_process_supervisor import InvocationLaunch, InvocationOutcome, InvocationProcessSupervisor, WriterState
from .review_runtime_provider import CHECKS_FAILED, DESCRIPTOR, GRANT, LAUNCHER, RELEASED_FAILURE, SCRATCH_LIMIT, SLOT_COUNT, Provider, _read_object, _unique, scratch_directory, slot_name
from .review_test_workspace import record_supervised_preparation, supervised_review_tier
from .security_utils import redact_string
from .shutdown_interrupt import mark_invocation_active
from .utils import editable_codex_cache_paths
from .worktree_utils import LocalWorkspaceBinding, WorkspacePreparationError

RESULTS = "review-runtime-results.json"


@dataclass
class _Allocation:
    path: Path
    slot: int
    reusable: bool = True


def _require_current(parent: int, name: str, held: int) -> None:
    current = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not os.path.samestat(current, os.fstat(held)) or not stat.S_ISDIR(current.st_mode) or stat.S_IMODE(current.st_mode) != 0o700:
        raise RuntimeError("review scratch ownership changed")


@contextmanager
def _owned_directory(parent: int, path: Path, allocation: _Allocation) -> Iterator[int]:
    with scratch_directory(path) as held:
        _require_current(parent, path.name, held)
        try:
            yield held
        finally:
            if allocation.reusable:
                # Never recurse through scratch content. Any residue or lost
                # identity keeps both the leaf and its partition unavailable.
                try:
                    _require_current(parent, path.name, held)
                    os.rmdir(path.name, dir_fd=parent)
                except (OSError, RuntimeError) as exc:
                    allocation.reusable = False
                    raise RuntimeError(f"review scratch cleanup unconfirmed, slot {allocation.slot} retained") from exc


@contextmanager
def _allocate(workspace: Path, excluded: tuple[Path, ...], head: str) -> Iterator[_Allocation]:
    configured = os.environ.get("AUTO_CODER_RUNTIME_ROOT", "")
    root = Path(configured)
    if not configured or str(root) != configured or root == Path("/"):
        raise ValueError("review scratch needs an explicit canonical AUTO_CODER_RUNTIME_ROOT")
    if any(root.is_relative_to(path) or any(path.is_relative_to(root / slot_name(i)) for i in range(SLOT_COUNT)) for path in (workspace.parent, *excluded)):
        raise ValueError("review scratch root overlaps review or protected data")
    # mkdir is the worker-wide claim. Never open or recover a busy slot, even
    # after a controller restart. A new leaf avoids recycling a granted path.
    # Eight path-safe bytes for the same 48 random bits. Keep the existing
    # claim names so live and retained partitions stay exclusive.
    leaf = secrets.token_urlsafe(6)
    if len(os.fsencode(root / slot_name(SLOT_COUNT - 1) / leaf)) > SCRATCH_LIMIT:
        raise ValueError("AUTO_CODER_RUNTIME_ROOT is too long for private review scratch")
    with scratch_directory(root) as pool:
        for slot in range(SLOT_COUNT):
            name = slot_name(slot)
            try:
                os.mkdir(name, 0o700, dir_fd=pool)
            except FileExistsError:
                continue
            break
        else:
            raise RuntimeError("all review scratch slots are busy or retained")
        path = root / name / leaf
        allocation = _Allocation(path, slot)
        with _owned_directory(pool, path.parent, allocation) as claim:
            os.mkdir(leaf, 0o700, dir_fd=claim)
            with _owned_directory(claim, path, allocation) as held:
                info = os.fstat(held)
                grant = workspace.parent / GRANT
                with grant.open("x", encoding="utf-8") as stream:
                    json.dump(dict(head=head, path=str(path), slot=slot, slots=SLOT_COUNT, device=info.st_dev, inode=info.st_ino), stream)
                try:
                    yield allocation
                finally:
                    grant.unlink()


def _check_status(provider: Provider, checks: object, launcher_exit: object) -> int:
    if not isinstance(checks, dict) or tuple(checks) != tuple(provider.checks):
        raise ValueError("supervised suite lacks the configured checks")
    status = 0
    for name, check in checks.items():
        if not isinstance(check, dict) or check.keys() != {"exit", "report"} or not isinstance(check["report"], dict) or not check["report"]:
            raise ValueError(f"incomplete native evidence for check {name}")
        code = check["exit"]
        if type(code) is not int or not 0 <= code <= 255:
            raise ValueError(f"invalid exit for check {name}")
        status = status or code
    if type(launcher_exit) is not int or launcher_exit != (CHECKS_FAILED if status else 0):
        raise ValueError("supervised launcher and check outcomes disagree")
    return status


def run_supervised_suite(binding: LocalWorkspaceBinding, provider: Provider, supervisor: InvocationProcessSupervisor, *, cancellation: Event | None = None) -> None:
    """Run the staged launcher as its own guarded direct child before the model."""
    if not provider.supervised_scratch or os.geteuid() == 0:
        raise ValueError("review scratch requires an opted-in non-root local runner")
    tier = supervised_review_tier()
    protected = (binding.caller_root, binding.caller_git_dir, binding.caller_common_dir, binding.workspace)
    inputs = review_runtime_inputs(os.geteuid(), os.getegid())
    _, cache = editable_codex_cache_paths(binding.workspace, os.environ.copy())
    # Keep bootstrap files and any changes to Git state out of subsequent
    # reviewer startup, evidence and handoff. Never share writable hardlinks.
    parent = binding.workspace.parent
    suite = parent / "suite"
    suite.mkdir(mode=0o700)
    workspace = suite / "repository"
    with _allocate(workspace, (*protected, *inputs, cache), binding.initial_commit) as allocation:
        for name in (DESCRIPTOR, LAUNCHER):
            if not stat.S_ISREG((parent / name).lstat().st_mode):
                raise ValueError("supervised review requires regular staged files")
            shutil.copyfile(parent / name, suite / name, follow_symlinks=False)
        shutil.copytree(binding.workspace, workspace, symlinks=True)
        check_count = len(provider.checks)
        # Two bounded Git commands per tracked-source verification.
        startup_budget = (2 + 2 * (check_count + 3)) * provider.startup_timeout
        request = InvocationLaunch(
            invocation_id=f"{binding.invocation_id}-runtime",
            backend_type="codex",
            effective_mode="editable",
            result_root=workspace,
            runtime_paths=(allocation.path,),
            executable=sys.executable,
            arguments=("-I", f"../{LAUNCHER}", "all"),
            cwd=workspace,
            environment={"PATH": os.defpath, "TMPDIR": str(allocation.path)},
            protected_paths=protected,
            runtime_inputs=inputs,
            timeout_seconds=60 + startup_budget + check_count * (provider.check_timeout + 10),
            cancellation=cancellation,
            max_output_bytes=4 * 1024 * 1024,
        )
        # Pin this fresh checkout across an uncertain start/stop. This command
        # supplies no backend success or continuation evidence for the model.
        binding.ownership.retain_session()
        allocation.reusable = False
        result = supervisor.run(request)
        if result.invocation_id != request.invocation_id:
            raise RuntimeError("review scratch result identity mismatch, retaining slot")
        never_started = result.outcome is InvocationOutcome.PRESTART_UNAVAILABLE and result.started is False and result.writer_state is WriterState.NOT_STARTED
        stopped = result.direct_process_complete and result.writer_state is WriterState.DIRECT_PROCESS_STOPPED
        guarded = result.denial_observation_complete and any(item.installed and item.establishes_filesystem_enforcement and item.denial_monitor is not None for item in result.policy_installations)
        # A protocol error after verified release permits cleanup only. A
        # completed failing check still needs the entire supervised receipt.
        complete = (result.outcome is InvocationOutcome.SUCCEEDED and result.returncode == 0) or (result.outcome is InvocationOutcome.FAILED and result.returncode == CHECKS_FAILED)
        released_failure = result.outcome is InvocationOutcome.FAILED and result.returncode == RELEASED_FAILURE
        released = stopped and guarded and result.completed is True and result.started is True and result.stdout_complete and result.stderr_complete and (complete or released_failure)
        allocation.reusable = bool(never_started or released)
    if allocation.reusable:
        binding.ownership.release_session()
        shutil.rmtree(suite)
    if not (released and complete) or result.policy_violation or result.stdout_truncated or result.stderr_truncated:
        reason = redact_string(result.stderr)[-500:]
        retained = "" if allocation.reusable else f"; scratch slot {allocation.slot} retained"
        if result.stdout_truncated or result.stderr_truncated:
            reason = "launcher output exceeded the capture limit"
        raise RuntimeError(f"supervised review suite failed ({result.outcome.value}, exit={result.returncode}){retained}: {result.detail[:300]} {reason}")
    evidence = json.loads(result.stdout, object_pairs_hook=_unique)
    assignment = dict(path=str(allocation.path), slot=allocation.slot, slots=SLOT_COUNT)
    if not isinstance(evidence, dict) or evidence.keys() != {"head", "scratch", "checks"} or evidence["head"] != binding.initial_commit or json.dumps(evidence["scratch"], sort_keys=True) != json.dumps(assignment, sort_keys=True):
        raise ValueError("supervised suite evidence does not match its grant")
    checks = evidence["checks"]
    status = _check_status(provider, checks, result.returncode)
    receipt = dict(head=binding.initial_commit, invocation=request.invocation_id, tier=tier, slot=allocation.slot, slots=SLOT_COUNT, exit=status, launcher_exit=result.returncode, checks=checks, stderr=result.stderr)
    with (parent / RESULTS).open("x", encoding="utf-8") as stream:
        json.dump(receipt, stream, allow_nan=False)


def prepare_supervised_review(binding: LocalWorkspaceBinding, provider: Provider, backend_type: str, supervisor_factory: Callable[[], InvocationProcessSupervisor], *, retained: bool) -> None:
    try:
        if backend_type.lower() != "codex":
            raise ValueError("supervised review scratch requires local Codex")
        if retained:
            receipt = _read_object(binding.workspace.parent / RESULTS, 32 * 1024 * 1024)
            if receipt.get("head") != binding.initial_commit or receipt.get("invocation") != f"{binding.invocation_id}-runtime" or receipt.get("tier") != supervised_review_tier():
                raise ValueError("retained review lacks its own supervised suite results")
            if receipt.get("exit") != _check_status(provider, receipt.get("checks"), receipt.get("launcher_exit")):
                raise ValueError("retained review check outcomes disagree")
            return
        with record_supervised_preparation(binding.initial_commit, binding.invocation_id), mark_invocation_active():
            run_supervised_suite(binding, provider, supervisor_factory())
    except (OSError, ValueError, RuntimeError) as exc:
        raise WorkspacePreparationError(f"Supervised review runtime unavailable: {exc}") from exc
