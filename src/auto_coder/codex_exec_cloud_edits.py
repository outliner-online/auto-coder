"""Import cumulative Cloud results into one private Auto-Coder Git workspace."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .cli_event_stream import is_action_summary
from .worktree_utils import DISPOSABLE_DIRECTORY_NAMES, WorkspaceHandoffError


@dataclass(frozen=True)
class CloudEditResult:
    """The accepted summary and cumulative Cloud tree for one session."""

    summary: str
    tree: str


def is_cloud_review_no_edit(base: str, response: str) -> bool:
    lines = response.removesuffix("\n").split("\n")
    return len(lines) == 4 and lines[0] == f"BASE_COMMIT: {base}" and lines[1].startswith("ACTION_SUMMARY: ") and "\x00" not in lines[1] and is_action_summary(lines[1]) and lines[2:] == ["<<<PATCH>>>", "<<<END_PATCH>>>"]


def apply_cloud_edit(workspace: Path, base: str, response: str, *, previous_tree: str | None = None, pushed: tuple[str, str] | None = None, allow_empty: bool = False) -> CloudEditResult:
    """Import a base-bound cumulative diff without changing the real index or HEAD."""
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
    base_tree = git("rev-parse", "--verify", f"{base}^{{tree}}").strip().decode()
    if previous_tree is not None and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", previous_tree) is None:
        raise WorkspaceHandoffError("Invalid previous Codex Cloud tree")
    accepted_tree = git("rev-parse", "--verify", f"{previous_tree}^{{tree}}").strip().decode() if previous_tree is not None else base_tree
    if response.strip() == "CANNOT_FIX":
        return CloudEditResult("CANNOT_FIX", accepted_tree)

    patch = b""
    if pushed:
        commit, summary = pushed
    else:
        parts = response.removesuffix("\n").split("\n", 3)
        if len(parts) != 4 or parts[0] != f"BASE_COMMIT: {base}" or parts[2] != "<<<PATCH>>>" or (parts[3] != "<<<END_PATCH>>>" and not parts[3].endswith("\n<<<END_PATCH>>>")):
            raise WorkspaceHandoffError("Missing or mismatched Codex Cloud edit envelope")
        summary = parts[1].rstrip()
        if not summary.startswith("ACTION_SUMMARY: ") or len(summary.splitlines()) != 1 or "\x00" in summary:
            raise WorkspaceHandoffError("Missing or invalid Codex Cloud action summary")
        patch = parts[3].removesuffix("<<<END_PATCH>>>").encode("utf-8")
        if (patch and not patch.startswith(b"diff --git ")) or (not patch and previous_tree is None and not allow_empty) or b"\x00" in patch or b"\n<<<END_PATCH>>>" in patch:
            raise WorkspaceHandoffError("Invalid Codex Cloud edit payload")

    def changes(before: str, after: str) -> dict[bytes, tuple[bytes, bytes, bytes, bytes]]:
        raw = git("diff", "--raw", "--no-abbrev", "--no-renames", "-z", before, after, "--").split(b"\0")
        entries = {}
        for metadata, path in zip(raw[0:-1:2], raw[1::2], strict=True):
            old_mode, new_mode, old_object, new_object, _status = metadata.split()
            entries[path] = (old_mode[1:], old_object, new_mode, new_object)
        return entries

    apply = ("apply", "--binary", "--whitespace=nowarn")
    with tempfile.TemporaryDirectory() as directory:
        index = str(Path(directory) / "index")
        git("read-tree", commit if pushed else base, index=index)
        if patch:
            # Git can silently skip malformed file headers. Validate every
            # supplied file before deriving the delta from the accepted tree.
            stats = git(*apply, "--cached", "--numstat", "-z", "--apply", index=index, data=patch)
            if stats.count(b"\0") != 1 + patch.count(b"\ndiff --git "):
                raise WorkspaceHandoffError("Codex Cloud edit contains skipped files")
        tree = git("write-tree", index=index).strip().decode()
        cumulative = changes(base_tree, tree)
        if not cumulative and previous_tree is None:
            if not allow_empty:
                raise WorkspaceHandoffError("Codex Cloud edit contains no changes")
            untracked = git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
            if git("status", "--porcelain", "--untracked-files=no") or any(path and not DISPOSABLE_DIRECTORY_NAMES.intersection(Path(os.fsdecode(path)).parts) for path in untracked):
                raise WorkspaceHandoffError("Codex Cloud no-change result does not match the checkout")
        additions = {path for path, (old_mode, _old_object, new_mode, _new_object) in cumulative.items() if old_mode == b"000000" and new_mode != b"000000"}
        if any(new_mode == b"160000" for _old_mode, _old_object, new_mode, _new_object in cumulative.values()):
            raise WorkspaceHandoffError("Codex Cloud edit adds an unsupported gitlink")
        if additions and additions.intersection(git("ls-files", "--cached", "--ignored", "--exclude-standard", "-z", index=index).split(b"\0")):
            raise WorkspaceHandoffError("Codex Cloud edit adds an ignored file")
        if any(DISPOSABLE_DIRECTORY_NAMES.intersection(Path(os.fsdecode(path)).parts) for path in additions):
            raise WorkspaceHandoffError("Codex Cloud edit adds a disposable file")

    delta_changes = changes(accepted_tree, tree)
    # Also verify previously accepted paths on an unchanged cumulative result.
    # A no-op must not silently adopt local drift as the Cloud session's state.
    expected = {path: (new_mode, new_object) for path, (_old_mode, _old_object, new_mode, new_object) in changes(base_tree, accepted_tree).items()}
    expected.update({path: (old_mode, old_object) for path, (old_mode, old_object, _new_mode, _new_object) in delta_changes.items()})
    staged = set(git("diff", "--cached", "--name-only", "--no-renames", "-z", base, "--").split(b"\0"))
    if staged.intersection(expected):
        raise WorkspaceHandoffError("Codex Cloud edit overlaps existing staged workspace changes")

    def matches_expected(path: bytes, mode: bytes, object_id: bytes) -> bool:
        relative = Path(os.fsdecode(path))
        # A path must never be read through a symlink. File-to-directory
        # transitions are allowed only when this same delta deletes the parent.
        for parent in reversed(relative.parents):
            if parent == Path("."):
                continue
            candidate = workspace / parent
            try:
                parent_stat = candidate.lstat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if not stat.S_ISDIR(parent_stat.st_mode):
                parent_change = delta_changes.get(os.fsencode(parent))
                return bool(mode == b"000000" and parent_change is not None and parent_change[2] == b"000000")
        target = workspace / relative
        try:
            actual = target.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return mode == b"000000"
        if mode == b"000000":
            # Git's dry run verifies directory-to-file replacement, including
            # refusing a directory that still contains unrelated local files.
            return stat.S_ISDIR(actual.st_mode)
        if mode in {b"100644", b"100755"} and stat.S_ISREG(actual.st_mode):
            if bool(actual.st_mode & stat.S_IXUSR) != (mode == b"100755"):
                return False
            content = target.read_bytes()
        elif mode == b"120000" and stat.S_ISLNK(actual.st_mode):
            content = os.readlink(os.fsencode(target))
        else:
            return False
        return git("hash-object", "--no-filters", "--stdin", data=content).strip() == object_id

    for path, (mode, object_id) in expected.items():
        if not matches_expected(path, mode, object_id):
            raise WorkspaceHandoffError("Codex Cloud edit overlaps existing workspace changes")

    delta = git("diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", accepted_tree, tree, "--")
    if delta:
        git(*apply, "--check", data=delta)
        git(*apply, data=delta)
    # Cumulative additions include files accepted on earlier turns. A new
    # ignore rule must not hide any of them from the ordinary caller handoff.
    if additions and not additions.issubset(git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")):
        if delta:
            git(*apply, "--reverse", data=delta)
        raise WorkspaceHandoffError("Codex Cloud edit hides additions from workspace handoff")
    return CloudEditResult(summary, tree)
