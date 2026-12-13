"""Import an explicit Cloud result into one private Auto-Coder Git workspace."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES, WorkspaceHandoffError


def apply_cloud_edit(workspace: Path, base: str, response: str) -> str:
    """Apply one base-bound diff, leaving publication and caller handoff to the controller."""
    if response.strip() == "CANNOT_FIX":
        return "CANNOT_FIX"
    parts = response.removesuffix("\n").split("\n", 3)
    if len(parts) != 4 or parts[0] != f"BASE_COMMIT: {base}" or parts[2] != "<<<PATCH>>>" or not parts[3].endswith("\n<<<END_PATCH>>>"):
        raise WorkspaceHandoffError("Missing or mismatched Codex Cloud edit envelope")
    summary = parts[1].rstrip()
    if not summary.startswith("ACTION_SUMMARY: ") or len(summary.splitlines()) != 1 or "\x00" in summary:
        raise WorkspaceHandoffError("Missing or invalid Codex Cloud action summary")
    patch = parts[3].removesuffix("<<<END_PATCH>>>").encode("utf-8")
    if not patch.startswith(b"diff --git ") or b"\x00" in patch or b"\n<<<END_PATCH>>>" in patch:
        raise WorkspaceHandoffError("Invalid Codex Cloud edit payload")

    # Never let ambient Git settings redirect validation or mutation to a peer.
    env = {key: value for key, value in os.environ.items() if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"}}

    def git(*args: str, data: bytes = b"", index: str | None = None) -> bytes:
        environment = env if index is None else {**env, "GIT_INDEX_FILE": index}
        result = subprocess.run(["git", "--no-optional-locks", *args], cwd=workspace, input=data, capture_output=True, env=environment)
        if result.returncode:
            raise WorkspaceHandoffError(f"Codex Cloud edit failed Git {args[0]} validation")
        return result.stdout

    if git("rev-parse", "--show-prefix") != b"\n" or git("rev-parse", "--verify", "HEAD").strip().decode() != base:
        raise WorkspaceHandoffError("Codex Cloud edit requires the original workspace root and commit")

    # Git can accept leading/trailing debris and silently skip malformed file
    # headers. Validate the entire patch against the base before touching files.
    apply = ("apply", "--binary", "--whitespace=nowarn")
    with tempfile.TemporaryDirectory() as directory:
        index = str(Path(directory) / "index")
        git("read-tree", base, index=index)
        stats = git(*apply, "--cached", "--numstat", "-z", "--apply", index=index, data=patch)
        if stats.count(b"\0") != 1 + patch.count(b"\ndiff --git "):
            raise WorkspaceHandoffError("Codex Cloud edit contains skipped files")
        # With rename detection disabled each raw record has one NUL-separated
        # path, including both the source and destination of a rename.
        raw = git("diff", "--cached", "--raw", "--no-renames", "-z", base, index=index).split(b"\0")
        if not raw[0]:
            raise WorkspaceHandoffError("Codex Cloud edit contains no changes")
        changed = set(raw[1::2])
        additions = set()
        for metadata, path in zip(raw[0:-1:2], raw[1::2], strict=True):
            if metadata.split()[1] == b"160000":
                raise WorkspaceHandoffError("Codex Cloud edit adds an unsupported gitlink")
            if metadata.endswith(b" A"):
                additions.add(path)
        if additions and additions.intersection(git("ls-files", "--cached", "--ignored", "--exclude-standard", "-z", index=index).split(b"\0")):
            raise WorkspaceHandoffError("Codex Cloud edit adds an ignored file")
        if any(DISPOSABLE_DIRECTORY_NAMES.intersection(Path(os.fsdecode(path)).parts) for path in additions):
            raise WorkspaceHandoffError("Codex Cloud edit adds a disposable file")

    # Unrelated work and initial test outputs may exist in this private clone.
    # Reject a conflict even if a different hunk would still apply cleanly.
    status = git("status", "--no-renames", "--porcelain=v1", "-z", "--untracked-files=no")
    dirty = {record[3:] for record in status.split(b"\0") if record}
    if changed.intersection(dirty):
        raise WorkspaceHandoffError("Codex Cloud edit overlaps existing workspace changes")
    git(*apply, data=patch)
    # An edit can itself change .gitignore. Match the handoff's view of new
    # files before allowing the private clone to publish any of this result.
    if additions and not additions.issubset(git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")):
        raise WorkspaceHandoffError("Codex Cloud edit hides additions from workspace handoff")
    return summary
