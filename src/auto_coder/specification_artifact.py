"""Read an Issue requirement contract from an exact Git object."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from markdown_it import MarkdownIt

from .git_info import parse_github_repo_from_url
from .requirement_contract import NormativeIssueManifest, build_normative_issue_manifest

_FULL_COMMIT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


@dataclass(frozen=True)
class SpecificationArtifactReference:
    """Immutable identity of one Issue contract artifact."""

    implementation_repository: str
    specification_repository: str
    issue_number: int
    commit: str
    path: str


@dataclass(frozen=True)
class SpecificationArtifactSuccess:
    """A verified artifact and its all-or-nothing normative manifest."""

    reference: SpecificationArtifactReference
    text: str
    manifest: NormativeIssueManifest


SpecificationArtifactFailureCause = Literal[
    "invalid_reference",
    "repository_mismatch",
    "repository_unavailable",
    "commit_unavailable",
    "artifact_missing",
    "artifact_not_document",
    "read_failed",
    "invalid_contract",
]


@dataclass(frozen=True)
class SpecificationArtifactFailure:
    """An explicit unsuccessful lookup that never carries a partial contract."""

    reference: SpecificationArtifactReference
    cause: SpecificationArtifactFailureCause
    detail: str


SpecificationArtifactResult = SpecificationArtifactSuccess | SpecificationArtifactFailure


def canonical_specification_path(issue_number: int) -> str:
    """Return the only artifact path admitted for a positive Issue number."""
    if isinstance(issue_number, bool) or not isinstance(issue_number, int) or issue_number <= 0:
        raise ValueError("issue number must be a positive integer")
    return f"changes/{issue_number}.md"


def _failure(reference: SpecificationArtifactReference, cause: SpecificationArtifactFailureCause, detail: str) -> SpecificationArtifactFailure:
    return SpecificationArtifactFailure(reference=reference, cause=cause, detail=detail)


def _git(repository_path: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    command = ["git", "--no-replace-objects", *arguments]
    try:
        return subprocess.run(command, cwd=repository_path, capture_output=True, check=False)
    except OSError as exc:
        return subprocess.CompletedProcess(command, 1, b"", str(exc).encode("utf-8", errors="replace"))


def _artifact_contract_body(text: str) -> str | None:
    """Isolate one real Requirements section using Markdown boundaries."""
    tokens = MarkdownIt("commonmark").parse(text)
    headings: list[tuple[int, int, str, str]] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.map is None or token.level != 0:
            continue
        content = tokens[index + 1].content if index + 1 < len(tokens) and tokens[index + 1].type == "inline" else ""
        headings.append((token.map[0], token.map[1], token.markup, content))

    requirements = [heading for heading in headings if heading[3] == "Requirements"]
    if len(requirements) != 1:
        return None
    requirement_heading = requirements[0]
    end = next((heading[0] for heading in headings if heading[0] > requirement_heading[0]), len(text.splitlines()))
    # Nested headings are section content, not boundaries for the line parser.
    # They are not requirement entries, so the entire contract is invalid.
    if any(token.type == "heading_open" and token.level != 0 and token.map and requirement_heading[1] <= token.map[0] < end for token in tokens):
        return None
    lines = text.splitlines(keepends=True)
    for token in tokens:
        if token.type in {"code_block", "fence"} and token.map:
            for line in range(token.map[0], token.map[1]):
                lines[line] = "\n"
    section = "".join(lines[requirement_heading[1] : end])
    # Comments cannot supply normative entries.
    inline_or_comment = r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)|<!--.*?(?:-->|\Z)"
    # A code span crossing lines cannot be part of single-line entries.
    if any(match.group(1) and "\n" in match.group() for match in re.finditer(inline_or_comment, section, re.DOTALL)):
        return None
    section = re.sub(
        inline_or_comment,
        lambda match: match.group() if match.group(1) else "\n" * match.group().count("\n"),
        section,
        flags=re.DOTALL,
    )
    return "## Requirements\n" + section


def validate_artifact_reference(target_repository: str, reference: SpecificationArtifactReference) -> SpecificationArtifactFailure | None:
    try:
        expected_path = canonical_specification_path(reference.issue_number)
    except (TypeError, ValueError):
        return _failure(reference, "invalid_reference", "issue number must be a positive integer")
    if not reference.implementation_repository or not reference.specification_repository or reference.implementation_repository.lower() == reference.specification_repository.lower():
        return _failure(reference, "invalid_reference", "distinct implementation and specification repositories are required")
    if reference.specification_repository != target_repository:
        return _failure(reference, "repository_mismatch", "artifact repository does not match the target repository")
    if reference.path != expected_path:
        return _failure(reference, "invalid_reference", f"artifact path must be {expected_path}")
    if not _FULL_COMMIT_ID.fullmatch(reference.commit):
        return _failure(reference, "invalid_reference", "commit must be a lowercase full object identity")
    return None


def read_specification_artifact(repository_path: Path, target_repository: str, reference: SpecificationArtifactReference) -> SpecificationArtifactResult:
    """Read and validate ``reference`` without consulting the checkout or another revision."""
    invalid = validate_artifact_reference(target_repository, reference)
    if invalid:
        return invalid

    try:
        available = _git(repository_path, "rev-parse", "--is-inside-work-tree")
    except OSError as exc:
        return _failure(reference, "repository_unavailable", str(exc))
    if available.returncode != 0 or available.stdout.strip() != b"true":
        detail = available.stderr.decode(errors="replace").strip() or "path is not an available Git repository"
        return _failure(reference, "repository_unavailable", detail)

    origin = _git(repository_path, "remote", "get-url", "origin")
    origin_name = parse_github_repo_from_url(origin.stdout.decode("utf-8", errors="replace").strip()) if origin.returncode == 0 else None
    if origin_name is None or origin_name.lower() != target_repository.lower():
        return _failure(reference, "repository_mismatch", "checkout origin does not match the target repository")

    commit = _git(repository_path, "rev-parse", "--verify", f"{reference.commit}^{{commit}}")
    if commit.returncode != 0 or commit.stdout.decode("ascii", errors="replace").strip() != reference.commit:
        return _failure(reference, "commit_unavailable", commit.stderr.decode(errors="replace").strip() or "commit is unavailable")

    entry = _git(repository_path, "ls-tree", "--full-tree", "-z", reference.commit, "--", reference.path)
    if entry.returncode != 0:
        return _failure(reference, "read_failed", entry.stderr.decode(errors="replace").strip() or "Git tree read failed")
    if not entry.stdout:
        return _failure(reference, "artifact_missing", "artifact does not exist at the requested commit")
    try:
        metadata, observed_path = entry.stdout.rstrip(b"\0").split(b"\t", 1)
        mode, object_type, object_id = metadata.decode("ascii").split()
    except (UnicodeDecodeError, ValueError):
        return _failure(reference, "read_failed", "Git returned an invalid tree entry")
    if observed_path.decode("utf-8", errors="surrogateescape") != reference.path or object_type != "blob" or mode not in {"100644", "100755"}:
        return _failure(reference, "artifact_not_document", "artifact is not a regular file blob")

    contents = _git(repository_path, "cat-file", "blob", object_id)
    if contents.returncode != 0:
        return _failure(reference, "read_failed", contents.stderr.decode(errors="replace").strip() or "artifact blob read failed")
    return parse_specification_artifact(reference, contents.stdout)


def parse_specification_artifact(reference: SpecificationArtifactReference, contents: bytes) -> SpecificationArtifactResult:
    """Parse the complete bytes of a verified regular Git blob at the supplied reference."""
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError:
        return _failure(reference, "artifact_not_document", "artifact is not UTF-8 text")
    if "\0" in text:
        return _failure(reference, "artifact_not_document", "artifact contains non-text bytes")

    contract_body = _artifact_contract_body(text)
    if contract_body is None:
        return _failure(reference, "invalid_contract", "artifact must contain exactly one explicit Requirements section")
    manifest = build_normative_issue_manifest(reference.issue_number, "", contract_body)
    if not manifest.explicit_contract_valid:
        return _failure(reference, "invalid_contract", manifest.error or "artifact has no usable requirements")
    return SpecificationArtifactSuccess(reference=reference, text=text, manifest=manifest)
