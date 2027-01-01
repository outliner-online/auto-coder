"""Verify a single managed Cloud delivery before private workspace handoff."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .local_job_handoff import LocalJobKind, LocalJobRecord
from .muse_background_observation import MuseJobObservationContext
from .worktree_utils import LocalWorkspaceBinding, WorkspaceHandoffError


def _git(root: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1")
    result = subprocess.run(["git", *args], cwd=root, env=env, capture_output=True, timeout=120)
    if result.returncode:
        raise WorkspaceHandoffError(f"Cloud delivery failed Git {args[0]} verification")
    return result.stdout.decode().rstrip("\n")


def _origin(root: Path, repository: str) -> str:
    url = _git(root, "remote", "get-url", "--all", "origin")
    github = r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)" + re.escape(repository) + r"(?:\.git)?/?"
    if not re.fullmatch(r"[\w-]+/[\w.-]+", repository, re.ASCII) or repository.split("/")[1] in {".", ".."} or not re.fullmatch(github, url, re.I | re.ASCII) or not re.fullmatch(github, _git(root, "remote", "get-url", "--push", "--all", "origin"), re.I | re.ASCII):
        raise WorkspaceHandoffError("Cloud delivery repository mismatch")
    return url


def staging_ref(job: LocalJobRecord, execution_id: str) -> str:
    token = hashlib.sha256(f"{job.job_id}:{job.execution_incarnation}:{execution_id}".encode()).hexdigest()
    return "refs/heads/auto-coder/staging/" + token


@dataclass(frozen=True)
class CloudDelivery:
    managed: MuseJobObservationContext
    binding: LocalWorkspaceBinding
    remote: str
    source: str
    ref: str

    @classmethod
    def prepare(cls, managed: MuseJobObservationContext, binding: LocalWorkspaceBinding, execution_id: str) -> CloudDelivery:
        delivery = cls.for_execution(managed, binding, execution_id)
        delivery.verify(preparing=True)
        return delivery

    @classmethod
    def for_execution(cls, managed: MuseJobObservationContext, binding: LocalWorkspaceBinding, execution_id: str) -> CloudDelivery:
        """Bind the reserved ref. A retained delivery verifies it during fetch."""
        job = managed.job
        if job.kind == LocalJobKind.PR_CI_FAILURE:
            claim = managed.store.get_pr_repair_claim(job.job_id)
            if (
                not claim
                or claim.workspace_source_ref != job.source_ref
                or claim.upstream_incarnation != job.upstream_incarnation
                or (claim.repository, claim.base_repository, claim.head_repository) != (job.repository,) * 3
                or (claim.head_sha, claim.pr_number) != (job.source_commit, job.target_number)
            ):
                raise WorkspaceHandoffError("Cloud delivery CI source mismatch")
            branch = claim.head_ref
        elif job.kind == LocalJobKind.ISSUE_IMPLEMENTATION:
            if not job.implementation_target_branch or job.source_ref != f"refs/remotes/origin/{job.implementation_target_branch}":
                raise WorkspaceHandoffError("Cloud delivery Issue source mismatch")
            branch = job.implementation_target_branch
        else:
            if job.work_branch != job.source_ref:
                raise WorkspaceHandoffError("Cloud delivery review source mismatch")
            branch = job.source_ref
        source = "refs/heads/" + branch
        _git(binding.workspace, "check-ref-format", source)
        return cls(managed, binding, _origin(binding.caller_root, job.repository), source, staging_ref(job, execution_id))

    @property
    def _local_ref(self) -> str:
        return "refs/auto-coder/" + self.ref.rsplit("/", 1)[1]

    def verify(self, sha: str | None = None, *, preparing: bool = False) -> None:
        job = self.managed.job
        root = self.binding.caller_root
        parent = root.parent.stat(follow_symlinks=False)
        if (
            (parent.st_dev, parent.st_ino) != (job.workspace_device, job.workspace_inode)
            or self.managed.store.get(job.job_id) != job
            or not job.provider_entered
            or job.runner_owner != self.managed.executor_token
            or job.source_commit != self.binding.initial_commit
            or Path(job.workspace_path) != root
            or _git(root, "rev-parse", "HEAD") != job.source_commit
            or _origin(root, job.repository) != self.remote
            or job.publication_remote != ("origin" if job.kind == LocalJobKind.PR_REVIEW_CORRECTION else self.remote)
        ):
            raise WorkspaceHandoffError("Cloud delivery lost job or workspace authority")
        if job.kind == LocalJobKind.PR_CI_FAILURE and sha is None:
            from .cloud_pr_followup import follows_pr_head
            from .operator_followup import ci_followup_input

            # Reserve only the unique staging ref. The destination may advance
            # during the turn. Readback and publication still bind the edit base.
            if follows_pr_head(job) and not ci_followup_input(job):
                if self.source == self.ref or (not preparing and _git(root, "ls-remote", "--refs", self.remote, self.ref)):
                    raise WorkspaceHandoffError("Cloud staging ref already exists")
                return
        refs = [self.source, self.ref]
        if job.kind == LocalJobKind.ISSUE_IMPLEMENTATION:
            refs.append("refs/heads/" + job.work_branch)
            _git(root, "check-ref-format", refs[-1])
        tip = job.source_commit
        if sha and job.kind == LocalJobKind.ISSUE_IMPLEMENTATION:
            # Bind the joint readback to the same tip fetched with staging.
            # A changed tip after this fetch requires a new proof, so fail closed.
            workspace = self.binding.workspace
            tip = _git(workspace, "rev-parse", "--verify", self._local_ref + "-source")
            if job.cloud_predecessor and tip != job.source_commit:
                raise WorkspaceHandoffError("Cloud follow-up source changed during delivery")
            if tip != job.source_commit:
                _git(workspace, "merge-base", "--is-ancestor", job.source_commit, tip)
                if _git(workspace, "rev-list", "-1", sha, "--not", tip) != sha:
                    raise WorkspaceHandoffError("Cloud delivery source already contains the staged commit")
        expected = [f"{tip}\t{self.source}"]
        if sha:
            expected.append(f"{sha}\t{self.ref}")
        if len(set(refs)) != len(refs) or sorted(_git(root, "ls-remote", "--refs", self.remote, *refs).splitlines()) != sorted(expected):
            raise WorkspaceHandoffError("Cloud delivery remote refs changed or unavailable")

    @staticmethod
    def parse_receipt(message: str) -> tuple[str, str]:
        match = re.fullmatch(r"PUSHED_COMMIT: ([0-9a-f]{40})\n(ACTION_SUMMARY: [^\r\n\x00]{1,500})", message)
        if not match or len(message.splitlines()) != 2:
            raise WorkspaceHandoffError("Invalid Cloud delivery receipt")
        return match[1], match[2]

    def fetch(self, message: str) -> tuple[str, str]:
        sha, summary = self.parse_receipt(message)
        workspace = self.binding.workspace
        local = self._local_ref
        # The manager clone points at a local path. Never use its origin,
        # tracking refs, or an implicit URL rewrite for delivery.
        if _git(workspace, "ls-remote", "--get-url", self.remote) != self.remote:
            raise WorkspaceHandoffError("Cloud delivery repository was redirected")
        refspecs = [f"{self.ref}:{local}"]
        if self.managed.job.kind == LocalJobKind.ISSUE_IMPLEMENTATION:
            refspecs.append(f"{self.source}:{local}-source")
        _git(workspace, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", self.remote, *refspecs)
        if _git(workspace, "rev-list", "--parents", "-1", local) != f"{sha} {self.binding.initial_commit}":
            raise WorkspaceHandoffError("Cloud delivery commit or parent mismatch")
        self.verify(sha)
        return sha, summary
