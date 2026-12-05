"""Integration tests for revision-bound specification artifacts."""

import subprocess
from pathlib import Path

import pytest

from auto_coder.specification_artifact import SpecificationArtifactFailure, SpecificationArtifactReference, SpecificationArtifactSuccess, read_specification_artifact

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True, text=True)
    return result.stdout.strip()


def commit_spec(repository: Path, text: str, message: str) -> str:
    artifact = repository / "changes" / "17.md"
    artifact.parent.mkdir(exist_ok=True)
    artifact.write_text(text)
    git(repository, "add", "changes/17.md")
    git(repository, "commit", "-m", message)
    return git(repository, "rev-parse", "HEAD")


def make_repository(path: Path) -> Path:
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "tests@example.com")
    git(path, "config", "user.name", "Tests")
    git(path, "remote", "add", "origin", "https://github.com/owner/project.git")
    return path


def reference(commit: str, *, repository: str = "owner/project", issue_number: int = 17, path: str = "changes/17.md") -> SpecificationArtifactReference:
    return SpecificationArtifactReference("owner/implementation", repository, issue_number, commit, path)


def test_reads_exact_old_revision_after_dirty_change_and_deletion(tmp_path: Path):
    repository = make_repository(tmp_path / "one")
    first = commit_spec(repository, "## Requirements\nREQ-001: Value is 3.\n\n## Context\nREQ-999: Not normative.\n", "first")
    commit_spec(repository, "## Requirements\nREQ-001: Value is 5.\n", "second")
    (repository / "changes" / "17.md").write_text("dirty working copy")

    old = read_specification_artifact(repository, "owner/project", reference(first))
    assert isinstance(old, SpecificationArtifactSuccess)
    assert old.reference == reference(first)
    assert old.text == "## Requirements\nREQ-001: Value is 3.\n\n## Context\nREQ-999: Not normative.\n"
    assert [(item.requirement_id, item.text) for item in old.manifest.requirements] == [("REQ-001", "Value is 3.")]

    git(repository, "restore", "changes/17.md")
    git(repository, "rm", "changes/17.md")
    git(repository, "commit", "-m", "delete")
    deleted = read_specification_artifact(repository, "owner/project", reference(git(repository, "rev-parse", "HEAD")))
    assert isinstance(deleted, SpecificationArtifactFailure)
    assert deleted.cause == "artifact_missing"


def test_reads_original_commit_despite_git_replacement(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    original_text = "## Requirements\nREQ-001: Original.\n"
    original = commit_spec(repository, original_text, "original")
    replacement = commit_spec(repository, "## Requirements\nREQ-001: Replacement.\n", "replacement")
    git(repository, "replace", original, replacement)

    result = read_specification_artifact(repository, "owner/project", reference(original))
    assert isinstance(result, SpecificationArtifactSuccess)
    assert result.reference == reference(original)
    assert result.text == original_text
    assert [(item.requirement_id, item.text) for item in result.manifest.requirements] == [("REQ-001", "Original.")]


def test_subdirectory_lookup_uses_repository_root_path(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    root_text = "## Requirements\nREQ-001: Root contract.\n"
    commit_spec(repository, root_text, "root contract")
    nested = repository / "nested" / "changes"
    nested.mkdir(parents=True)
    (nested / "17.md").write_text("## Requirements\nREQ-001: Wrong contract.\n")
    git(repository, "add", "nested/changes/17.md")
    git(repository, "commit", "-m", "nested contract")
    commit = git(repository, "rev-parse", "HEAD")

    result = read_specification_artifact(repository / "nested", "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactSuccess)
    assert result.text == root_text
    assert [(item.requirement_id, item.text) for item in result.manifest.requirements] == [("REQ-001", "Root contract.")]


def test_rejects_cross_repository_path_floating_and_unknown_references(tmp_path: Path):
    repository = make_repository(tmp_path / "one")
    commit = commit_spec(repository, "## Requirements\nREQ-001: Exact.\n", "contract")
    other = make_repository(tmp_path / "two")
    other_commit = commit_spec(other, "## Requirements\nREQ-001: Other.\n", "other")

    cases = [
        (repository, reference(commit, repository="someone/else"), "repository_mismatch"),
        (repository, reference(commit, issue_number=18), "invalid_reference"),
        (repository, reference("main"), "invalid_reference"),
        (repository, reference("0" * 40), "commit_unavailable"),
        (other, reference(other_commit, repository="someone/else"), "repository_mismatch"),
    ]
    for local, artifact_reference, cause in cases:
        result = read_specification_artifact(local, "owner/project", artifact_reference)
        assert isinstance(result, SpecificationArtifactFailure)
        assert result.cause == cause


def test_requires_distinct_repository_pair_and_canonical_changes_path(tmp_path: Path):
    repository = make_repository(tmp_path / "planning")
    text = "## Requirements\nREQ-001: Exact.\n"
    commit = commit_spec(repository, text, "contract")
    artifact = reference(commit)
    result = read_specification_artifact(repository, "owner/project", artifact)
    assert isinstance(result, SpecificationArtifactSuccess)
    assert result.reference == artifact
    assert result.text == text
    for implementation, specification, path in [
        ("", "owner/project", "changes/17.md"),
        ("owner/project", "owner/project", "changes/17.md"),
        ("owner/implementation", "", "changes/17.md"),
        ("owner/implementation", "owner/project", "specs/17.md"),
    ]:
        invalid = SpecificationArtifactReference(implementation, specification, 17, commit, path)
        assert isinstance(read_specification_artifact(repository, "owner/project", invalid), SpecificationArtifactFailure)


def test_invalid_contracts_expose_no_success_or_partial_manifest(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    bodies = [
        "## Context\nREQ-001: Prose only.\n",
        "## Requirements\nREQ-001: One.\nREQ-001: Duplicate.\n",
        "## Requirements\n\n## Context\nNothing.\n",
        "## Requirements\nREQ-001: One.\n## Requirements\nREQ-002: Two.\n",
    ]
    for index, body in enumerate(bodies):
        commit = commit_spec(repository, body, f"invalid {index}")
        result = read_specification_artifact(repository, "owner/project", reference(commit))
        assert isinstance(result, SpecificationArtifactFailure)
        assert result.cause == "invalid_contract"


def test_fenced_example_never_supplies_or_terminates_requirements(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    example_only_text = """## Examples
```markdown
## Requirements
REQ-001: Example only.
## Implementation notes
```
"""
    example_only_commit = commit_spec(repository, example_only_text, "example only")

    example_only = read_specification_artifact(repository, "owner/project", reference(example_only_commit))
    assert isinstance(example_only, SpecificationArtifactFailure)
    assert example_only.cause == "invalid_contract"

    real_contract_text = """## Requirements
REQ-001: Real first.
REQ-002: Real second.

## Examples
```markdown
## Requirements
REQ-999: Example only.
## Implementation notes
```
"""
    real_contract_commit = commit_spec(repository, real_contract_text, "real contract and example")

    real_contract = read_specification_artifact(repository, "owner/project", reference(real_contract_commit))
    assert isinstance(real_contract, SpecificationArtifactSuccess)
    assert real_contract.text == real_contract_text
    assert [(entry.requirement_id, entry.text) for entry in real_contract.manifest.requirements] == [
        ("REQ-001", "Real first."),
        ("REQ-002", "Real second."),
    ]


def test_quoted_heading_never_supplies_or_terminates_requirements(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    quoted_only_text = """> ## Requirements

REQ-001: Context only.
"""
    quoted_only_commit = commit_spec(repository, quoted_only_text, "quoted only")

    quoted_only = read_specification_artifact(repository, "owner/project", reference(quoted_only_commit))
    assert isinstance(quoted_only, SpecificationArtifactFailure)
    assert quoted_only.cause == "invalid_contract"

    real_contract_text = """## Requirements
REQ-001: Real first.
REQ-002: Real second.

## Examples
> ## Requirements
>
> REQ-999: Quoted example only.
"""
    real_contract_commit = commit_spec(repository, real_contract_text, "real contract and quoted example")

    real_contract = read_specification_artifact(repository, "owner/project", reference(real_contract_commit))
    assert isinstance(real_contract, SpecificationArtifactSuccess)
    assert real_contract.text == real_contract_text
    assert [(entry.requirement_id, entry.text) for entry in real_contract.manifest.requirements] == [
        ("REQ-001", "Real first."),
        ("REQ-002", "Real second."),
    ]


def test_nested_heading_cannot_hide_invalid_requirements(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    text = "## Requirements\n- REQ-001: First.\n  ## Example\n  REQ-001: Duplicate.\n"
    commit = commit_spec(repository, text, "nested heading")

    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_contract"


def test_non_document_tree_entry_is_rejected(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    (repository / "changes").mkdir()
    (repository / "target").write_text("## Requirements\nREQ-001: Elsewhere.\n")
    (repository / "changes" / "17.md").symlink_to("../target")
    git(repository, "add", "changes/17.md", "target")
    git(repository, "commit", "-m", "symlink")

    result = read_specification_artifact(repository, "owner/project", reference(git(repository, "rev-parse", "HEAD")))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "artifact_not_document"


def test_html_comment_cannot_supply_a_requirement(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    text = "## Requirements\n<!--\nREQ-001: Hidden example.\n-->\n"
    commit = commit_spec(repository, text, "comment only")

    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_contract"


def test_multiline_comment_cannot_join_a_requirement(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    text = "## Requirements\nREQ-001: <!--\nhidden\n--> fabricated\n"
    commit = commit_spec(repository, text, "split requirement")

    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_contract"


def test_inline_code_comment_marker_preserves_requirements(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    text = "## Requirements\nREQ-001: Render `<!--` literally.\nREQ-002: Preserve this.\n"
    commit = commit_spec(repository, text, "inline code marker")

    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactSuccess)
    assert result.text == text
    assert [(item.requirement_id, item.text) for item in result.manifest.requirements] == [
        ("REQ-001", "Render `<!--` literally."),
        ("REQ-002", "Preserve this."),
    ]


def test_multiline_code_span_cannot_create_requirements(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    text = "## Requirements\nREQ-001: Real `open\nREQ-002: hidden\nREQ-003: close`\n"
    commit = commit_spec(repository, text, "multiline code span")

    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_contract"


def test_tree_read_oserror_is_an_explicit_failure(tmp_path: Path, monkeypatch):
    repository = make_repository(tmp_path / "repository")
    commit = commit_spec(repository, "## Requirements\nREQ-001: Real.\n", "contract")
    original_run = subprocess.run

    def run_with_read_failure(command, **kwargs):
        if "ls-tree" in command:
            raise OSError("tree read unavailable")
        return original_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", run_with_read_failure)
    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "read_failed"
    assert "tree read unavailable" in result.detail


def test_unresolvable_repository_path_is_an_explicit_failure(tmp_path: Path):
    repository = tmp_path / "loop"
    repository.symlink_to(repository)

    result = read_specification_artifact(repository, "owner/project", reference("0" * 40))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "repository_unavailable"
    assert result.detail


def test_rejects_local_repository_with_different_origin(tmp_path: Path):
    repository = make_repository(tmp_path / "other")
    git(repository, "remote", "set-url", "origin", "https://github.com/someone/else.git")
    commit = commit_spec(repository, "## Requirements\nREQ-001: Other repository.\n", "contract")
    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "repository_mismatch"


def test_indented_code_cannot_supply_requirement(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    commit = commit_spec(repository, "## Requirements\n\n    REQ-001: Example only.\n", "code example")
    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_contract"


def test_nested_code_cannot_supply_requirement(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    text = "## Requirements\n- REQ-001: Real.\n\n      REQ-002: Code example.\n"
    commit = commit_spec(repository, text, "nested code example")

    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactSuccess)
    assert result.text == text
    assert [(item.requirement_id, item.text) for item in result.manifest.requirements] == [("REQ-001", "Real.")]


def test_rejects_noninteger_issue_number(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    (repository / "changes").mkdir()
    (repository / "changes" / "17.5.md").write_text("## Requirements\nREQ-001: Real.\n")
    git(repository, "add", "changes/17.5.md")
    git(repository, "commit", "-m", "noninteger path")
    commit = git(repository, "rev-parse", "HEAD")
    result = read_specification_artifact(repository, "owner/project", reference(commit, issue_number=17.5, path="changes/17.5.md"))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_reference"


def test_setext_requirements_heading_is_a_section(tmp_path: Path):
    repository = make_repository(tmp_path / "repository")
    commit = commit_spec(repository, "Requirements\n------------\nREQ-001: Real.\n", "setext heading")
    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactSuccess)
    assert [(item.requirement_id, item.text) for item in result.manifest.requirements] == [("REQ-001", "Real.")]
    commit = commit_spec(repository, "## Requirements\nREQ-001: First.\n\nRequirements\n------------\nREQ-002: Second.\n", "ambiguous")
    result = read_specification_artifact(repository, "owner/project", reference(commit))
    assert isinstance(result, SpecificationArtifactFailure)
    assert result.cause == "invalid_contract"
