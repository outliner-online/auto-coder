"""Read-only semantic authoring and review for revision-bound specification candidates."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from markdown_it import MarkdownIt

from .git_info import parse_github_repo_from_url
from .objective_evidence import SubmittedIssueText, extract_objective
from .prompt_loader import render_prompt
from .requirement_contract import NormativeRequirement, build_normative_issue_manifest
from .specification_artifact import _artifact_contract_body, canonical_specification_path
from .specification_candidate_family import CandidateFamilyEvidence
from .specification_candidate_publication import AmendmentEvidence
from .specification_product_source import ProductSourceUnavailable, prepare_product_source
from .util.gh_cache import GitHubClient
from .utils import bind_command_execution_cwd, reset_command_execution_cwd

# Conservative argv bound for authoring and unproven injected runners.
# Registered review applies it after selecting the effective client transport.
_CANDIDATE_PROMPT_MAX_BYTES = 96 * 1024


def submitted_text_exceeds_prompt_budget(texts: tuple[tuple[str, str], ...]) -> bool:
    """A lower bound for the inline evidence, independent of the checkout and future drafts."""
    return sum(len(title.encode("utf-8")) + len(body.encode("utf-8")) for title, body in texts) > _CANDIDATE_PROMPT_MAX_BYTES


class CandidateTransportUnavailable(ValueError):
    """The configured reviewer could not receive the complete candidate input."""


class CandidateInputTooLarge(ValueError):
    """The complete evidence cannot fit the candidate prompt transport budget."""


@dataclass(frozen=True)
class CandidateIntent:
    issue_number: int
    objective: str
    source_identity: str


@dataclass(frozen=True)
class CandidateChoice:
    label: str
    consequence: str


@dataclass(frozen=True)
class CandidateAssessment:
    status: Literal["written", "ready", "repair", "decision", "blocked"]
    documents: dict[int, str] = field(default_factory=dict)
    findings: tuple[str, ...] = ()
    choices: tuple[CandidateChoice, ...] = ()
    family_review: FamilyReview | None = None


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Review response has duplicate fields")
    return value


def _git(directory: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "--no-replace-objects", *args], cwd=directory, capture_output=True, timeout=120)
    if result.returncode:
        raise ValueError(f"Product source operation failed ({args[0]})")
    return result.stdout


def _sections(document: str) -> dict[str, str]:
    """Extract real section bodies, excluding fenced examples and nested headings as boundaries."""
    lines = document.splitlines()
    tokens = MarkdownIt("commonmark").parse(document)
    headings = [(token.map[0], token.map[1], tokens[index + 1].content.casefold()) for index, token in enumerate(tokens) if token.type == "heading_open" and token.tag == "h2" and token.level == 0 and token.map]
    result: dict[str, str] = {}
    for index, (_, start, name) in enumerate(headings):
        if name in result:
            raise ValueError(f"Duplicate candidate section: {name}")
        end = headings[index + 1][0] if index + 1 < len(headings) else len(lines)
        result[name] = "\n".join(lines[start:end]).strip()
    return result


def _author_text(value: object, *, single_line: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Authoring text must be a nonempty string")
    text = value.strip()
    if single_line and len(text.splitlines()) != 1:
        raise ValueError("Requirement and scenario text must be single-line content")
    if any(token.type == "heading_open" for token in MarkdownIt("commonmark").parse(text)):
        raise ValueError("Authoring text must contain body content without headings")
    return text


def _author_document(intent: CandidateIntent, content: object) -> str:
    """Render typed authoring content, retaining exact contract-parser semantics."""
    titles = {
        "requirements": "Requirements",
        "acceptance_scenarios": "Acceptance Scenarios",
        "non_goals": "Non-goals",
        "implementation_guidance": "Initial Implementation Prompt",
    }
    if not isinstance(content, dict) or set(content) != set(titles):
        raise ValueError("Authoring requires exactly four named content fields")
    requirements = content["requirements"]
    scenarios = content["acceptance_scenarios"]
    if not isinstance(requirements, list) or not requirements or not isinstance(scenarios, list) or not scenarios:
        raise ValueError("Requirements and acceptance scenarios must be nonempty typed lists")
    entries: list[NormativeRequirement] = []
    ids: set[str] = set()
    for entry in requirements:
        if not isinstance(entry, dict) or set(entry) != {"id", "text"} or not isinstance(entry["id"], str) or not re.fullmatch(r"REQ-[0-9]{3}", entry["id"]):
            raise ValueError("Each requirement needs an explicit REQ-NNN id and obligation text")
        if entry["id"] in ids:
            raise ValueError("Requirements contain duplicate IDs")
        ids.add(entry["id"])
        entries.append(NormativeRequirement(entry["id"], _author_text(entry["text"], single_line=True)))
    acceptance = []
    covered: set[str] = set()
    for scenario in scenarios:
        if not isinstance(scenario, dict) or set(scenario) != {"requirement_ids", "text"}:
            raise ValueError("Each scenario needs requirement_ids and scenario text")
        references = scenario["requirement_ids"]
        if not isinstance(references, list) or not references or not all(isinstance(value, str) and value in ids for value in references):
            raise ValueError("Scenario associations must name declared REQ IDs")
        if len(set(references)) != len(references):
            raise ValueError("Scenario associations contain duplicate IDs")
        covered.update(references)
        line = ", ".join(references) + ": " + _author_text(scenario["text"], single_line=True)
        if line in acceptance:
            raise ValueError("Duplicate acceptance scenario")
        acceptance.append(line)
    if covered != ids:
        raise ValueError("Acceptance scenarios must cover every declared REQ ID")
    bodies = {
        "requirements": "\n".join(f"{entry.requirement_id}: {entry.text}" for entry in entries),
        "acceptance_scenarios": "\n".join(acceptance),
        "non_goals": _author_text(content["non_goals"]),
        "implementation_guidance": _author_text(content["implementation_guidance"]),
    }
    document = "\n\n".join(["## Objective\n" + intent.objective, *("## " + title + "\n" + bodies[key] for key, title in titles.items())]) + "\n"
    manifest = build_normative_issue_manifest(intent.issue_number, "", _artifact_contract_body(document) or "")
    if not manifest.explicit_contract_valid or manifest.requirements != tuple(entries):
        raise ValueError("Rendered contract does not exactly preserve the typed obligations")
    return document


def _obligations(document: str, issue: int) -> dict[str, str]:
    manifest = build_normative_issue_manifest(issue, "", _artifact_contract_body(document) or "")
    return {item.requirement_id: item.text for item in manifest.requirements}


def review_amendment_delta(amendment: AmendmentEvidence, submitted: SubmittedIssueText, parent: str, proposed: str, head: str, digest: str, runner: Callable[[str], str] | None, owner_constraints: tuple[str, ...], decision: dict[str, str | int] | None = None) -> str | None:
    """Check unpublished bytes in a fresh read-only review, isolated from the repair conversation."""
    issue = amendment.issue
    if decision and (decision.get("candidate_head") != head or decision.get("document_sha256") != hashlib.sha256(parent.encode()).hexdigest() or decision.get("issue") != issue or decision.get("binding_id") != amendment.binding_id):
        return None
    approved = parent if decision else amendment.approved_document
    baseline = _obligations(approved, issue)
    revised = _obligations(proposed, issue)
    previous = _obligations(amendment.adopted_document, issue)
    if submitted.issue_number != issue or not baseline or not previous or not baseline.keys() <= revised.keys():
        return None
    try:
        source = _sections(submitted.body)
        parent_sections = _sections(parent)
        before = _sections(approved)
        after = _sections(proposed)
    except ValueError:
        return None
    intent = CandidateIntent(issue, extract_objective(submitted.body).text or "", submitted.source_identity)
    if not intent.objective or not all(_matches_objective(intent, doc) for doc in (approved, proposed)):
        return None
    # The branch identifies the edit, never its authority. Check inherited drift
    # against the registered baseline too, even when the author left it intact.
    original = _obligations(submitted.body, issue)
    current = _obligations(parent, issue)
    removed = current.keys() - revised.keys()
    # A current branch can contain unapproved drift. Only a separate audit
    # may classify it, and never over a known ID or explicit source passage.
    if not current or removed.intersection(previous) or removed.intersection(original):
        return None
    # A prior owner choice can constrain prose or scenarios without naming
    # IDs. Do not let the reviewer declare such a deletion unauthorized.
    if removed and owner_constraints:
        return None
    changed_ids = sorted(key for key in current.keys() | revised.keys() if current.get(key) != revised.get(key))
    # No semantic call for a direct restoration of complete typed entries
    # and their linked scenarios. A partial match always needs review.
    additions = revised.keys() - baseline.keys()
    intact = not removed and not owner_constraints and baseline.items() <= revised.items()
    if intact and additions and not additions.intersection(previous) and all(original.get(key) == revised[key] and revised[key] not in previous.values() for key in additions):
        scenarios = source.get("acceptance scenarios", "").splitlines()
        if all(re.fullmatch(r"REQ-[0-9]{3}: .+", line) for line in scenarios):
            expected = before.get("acceptance scenarios", "").splitlines() + [line for line in scenarios if line.partition(":")[0] in additions]
            other = (before.keys() | after.keys()) - {"requirements", "acceptance scenarios", "objective"}
            if sorted(after.get("acceptance scenarios", "").splitlines()) == sorted(expected) and all(before.get(key) == after.get(key) for key in other):
                return "Restored submitted requirements and scenarios: " + ", ".join(sorted(additions))
    changes: dict[str, str] = {}
    citations: dict[str, set[str]] = {}
    # Keep provenance distinct even when two passages have identical text.
    sources = {f"approved:{key}": text for key, text in baseline.items()}
    sources.update({f"submitted:{key}": text for key, text in original.items()})
    instructions: set[str] = set()
    for section in ("objective", "guidance", "implementation guidance", "initial implementation prompt"):
        tokens = MarkdownIt("commonmark").parse(source.get(section, ""))
        ordinal = 0
        for index, token in enumerate(tokens):
            if token.type == "inline" and tokens[index - 1].type == "paragraph_open" and not any(child.type == "html_inline" for child in token.children or []):
                for line in token.content.splitlines():
                    if line.strip() and line in source[section]:
                        ordinal += 1
                        handle = f"submitted:{section.replace(' ', '-')}:{ordinal}"
                        sources[handle] = line
                        instructions.add(handle)
    if removed:
        boundary = set(sources)
        protected = set(sources.values()) | set(previous.values())
        for key in sorted(removed):
            if current[key] in protected or any(sources[handle] in current[key] for handle in instructions):
                return None
            changes[key] = "remove_unsupported"
            citations[key] = boundary
    for key, text in revised.items():
        if baseline.get(key) == text and not (owner_constraints and current.get(key) != text):
            continue
        if key in baseline:
            changes[key] = "equivalent"
            citations[key] = {f"approved:{key}"}
        else:
            if key in previous or text in previous.values():
                return None
            changes[key] = "restore"
            citations[key] = {f"submitted:{key}"} if key in original else instructions
    for section_index, section in enumerate(sorted((before.keys() | after.keys()) - {"requirements", "objective", "acceptance scenarios"}), 1):
        if before.get(section) != after.get(section) or (owner_constraints and parent_sections.get(section) != after.get(section)):
            changes[section] = "preserve"
            passages = {f"approved:section:{section_index}:{n}": line for n, line in enumerate(before.get(section, "").splitlines(), 1) if line.strip()}
            sources.update(passages)
            citations[section] = set(passages)

    # Group acceptance edits by their actual associations. An unrelated
    # obligation cannot be cited to justify an extra scenario constraint.
    def scenarios_by_id(sections: dict[str, str]) -> dict[str, set[str]]:
        result: dict[str, set[str]] = {}
        for line in sections.get("acceptance scenarios", "").splitlines():
            for key in re.findall(r"\bREQ-\d{3}\b", line):
                result.setdefault(key, set()).add(line)
        return result

    # A continuation without an ID cannot be assigned to a specific obligation.
    def unlinked(sections: dict[str, str]) -> list[str]:
        return [line for line in sections.get("acceptance scenarios", "").splitlines() if line.strip() and not re.search(r"\bREQ-\d{3}\b", line)]

    if unlinked(before) != unlinked(after) or unlinked(parent_sections) != unlinked(after):
        return None
    old_cases = scenarios_by_id(before)
    parent_cases = scenarios_by_id(parent_sections)
    new_cases = scenarios_by_id(after)
    case_sources = {f"approved:scenario:{n}": line for n, line in enumerate(before.get("acceptance scenarios", "").splitlines(), 1) if line.strip()}
    sources.update(case_sources)
    for key in revised:
        if old_cases.get(key) != new_cases.get(key) or (parent_cases.get(key) and parent_cases[key] != new_cases.get(key)):
            label = "acceptance " + key
            changes[label] = "verify"
            linked = {handle for handle, line in case_sources.items() if line in old_cases.get(key, set())}
            citations[label] = linked | citations.get(key, {f"approved:{key}"})
    if not all(citations.values()):
        return None
    if not changes:
        return "Registered obligations restored"

    # Reuse the protected review backend. This call has no repair findings,
    # advisory comments, model assertions, product tools or writable checkout.
    data = {
        "operation": "scope_review",
        "candidate_head": head,
        "repair_digest": digest,
        "registered_amendment": asdict(amendment),
        "original_submitted_issues": [asdict(submitted)],
        "parent": parent,
        "changed_requirement_ids": changed_ids,
        "owner_constraints": owner_constraints,
        "proposed": proposed,
        "changes": changes,
        "sources": sources,
        "allowed_sources": {key: sorted(handles) for key, handles in citations.items()},
    }
    if decision:
        data["authenticated_amendment_decision"] = decision
    # The response binds both the repair occurrence and this exact source map.
    review_digest = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    data["digest"] = review_digest
    prompt = render_prompt("specification_candidate.amendment_delta", evidence=json.dumps(data, ensure_ascii=False, sort_keys=True).replace("@", r"\u0040"))
    if runner and len(prompt.encode()) > _CANDIDATE_PROMPT_MAX_BYTES:
        return None
    try:
        with TemporaryDirectory(prefix="auto-coder-amendment-review-") as directory:
            token = bind_command_execution_cwd(directory)
            try:
                response = runner(prompt) if runner else _model_response(prompt, prompt_argv_max_bytes=_CANDIDATE_PROMPT_MAX_BYTES)
            finally:
                reset_command_execution_cwd(token)
        raw = json.loads(response, object_pairs_hook=_object)
    except (ValueError, OSError, RuntimeError):
        return None
    if not isinstance(raw, dict) or set(raw) != {"digest", "evidence"} or raw["digest"] != review_digest:
        return None
    evidence = raw["evidence"]
    if not isinstance(evidence, dict) or evidence.keys() != changes.keys():
        return None
    for key, kind in changes.items():
        item = evidence[key]
        if not isinstance(item, dict) or set(item) != {"kind", "citation", "reason"} or item["kind"] != kind:
            return None
        if not isinstance(item["citation"], str) or item["citation"] not in sources or item["citation"] not in citations[key] or not isinstance(item["reason"], str) or not item["reason"].strip():
            return None
    return response


def _matches_objective(intent: CandidateIntent, document: str) -> bool:
    objective = extract_objective(document)
    if objective.status != "PRESENT":
        return False
    if objective.text in (intent.objective, intent.source_identity):
        return True
    reference = re.fullmatch(r"\[[^\[\]\n]+\]\(([^()\n]+)\)", objective.text or "")
    return bool(reference and reference[1] == intent.source_identity)


def _document_findings(intent: CandidateIntent, document: str, previous: str | None) -> list[str]:
    issues = []
    try:
        sections = _sections(document)
    except ValueError as exc:
        return [str(exc)]
    if not _matches_objective(intent, document):
        issues.append("Restore the confirmed Objective verbatim or explicitly reference its immutable source.")
    manifest = build_normative_issue_manifest(intent.issue_number, "", _artifact_contract_body(document) or "")
    if not manifest.explicit_contract_valid:
        issues.append(manifest.error or "An explicit, valid Requirements section is required.")
    requirements = {item.requirement_id for item in manifest.requirements}
    acceptance = sections.get("acceptance scenarios", "")
    acceptance_ids = set(re.findall(r"\bREQ-\d{3}\b", acceptance))
    if not acceptance or acceptance_ids != requirements:
        issues.append("Acceptance scenarios must reference the declared REQ IDs and cover every Requirement.")
    if not any(sections.get(key) for key in ("non-goals", "scope exclusions", "out of scope")):
        issues.append("State the scope exclusions.")
    if not any(sections.get(key) for key in ("initial implementation prompt", "implementation guidance", "implementation plan", "initial implementation plan", "implementation notes")):
        issues.append("Include non-normative implementation guidance with an initial plan.")
    if previous:
        old = build_normative_issue_manifest(intent.issue_number, "", previous)
        by_text = {item.text: item.requirement_id for item in old.requirements}
        for item in manifest.requirements:
            if item.text in by_text and item.requirement_id != by_text[item.text]:
                issues.append(f"Retain {by_text[item.text]} for its continuing Requirement.")
    return issues


def _source_preview(checkout: Path, revision: str) -> dict[str, str]:
    """Embed a small complete tree when practical. Larger trees are inspected in the checkout."""
    entries = _git(checkout, "ls-tree", "-rlz", revision).rstrip(b"\0").split(b"\0")
    if len(entries) > 8 or entries == [b""]:
        return {}
    files = {}
    for entry in entries:
        header, path = entry.split(b"\t", 1)
        mode, kind, oid, size = header.split()
        if mode not in {b"100644", b"100755"} or kind != b"blob" or int(size) > 2048:
            return {}
        try:
            content = _git(checkout, "cat-file", "blob", oid.decode("ascii")).decode("utf-8")
            if "\0" in content:
                return {}
            files[path.decode("utf-8")] = content
        except UnicodeDecodeError:
            return {}
    return files


def verified_source(checkout: Path, revision: str, entry: object, *, candidate: bool = False) -> str:
    """Resolve evidence only in the commit pinned by the caller."""
    if not isinstance(entry, dict):
        raise ValueError("Invalid product source citation")
    if candidate and entry == {"path": "", "excerpt": "EMPTY TREE"} and not _git(checkout, "ls-tree", revision):
        return "EMPTY TREE"
    path = entry.get("path")
    if not isinstance(path, str) or any(part in {"", ".", ".."} for part in path.split("/")) or any(ord(c) < 32 for c in path):
        raise ValueError("Invalid product source path")
    tree = _git(checkout, "ls-tree", "-z", "--full-tree", revision, "--", f":(literal){path}")
    if tree.count(b"\0") != 1:
        raise ValueError("Expected exactly one tracked product path")
    metadata, filename = tree[:-1].split(b"\t", 1)
    mode, kind, oid = metadata.split()
    if kind != b"blob" or mode not in (b"100644", b"100755") or filename != path.encode():
        raise ValueError("Cited product source is not a regular tracked file")
    blob = oid.decode("ascii")
    data = _git(checkout, "cat-file", "blob", blob)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = ""
    if not text or "\0" in text:
        if candidate and entry == {"path": path, "excerpt": "git-blob:" + blob}:
            return f"{path} ({blob})"
        raise ValueError("Binary or empty product files have no text anchors")
    start, end = entry.get("start_line"), entry.get("end_line")
    if set(entry) != {"path", "start_line", "end_line"} or type(start) is not int or type(end) is not int or not 1 <= start <= end:
        raise ValueError("Invalid product source range")
    lines = text.split("\n")
    if end > len(lines) - int(text.endswith("\n")) or not any(lines[n].strip() for n in range(start - 1, end)):
        raise ValueError("Product range must identify existing nonblank source")
    return f"{path}:{start}-{end} ({blob})"


def _source_citations(raw: object, checkout: Path, source_revision: str) -> None:
    if not isinstance(raw, list) or not raw:
        raise ValueError("Candidate response requires checked product source evidence")
    for entry in raw:
        verified_source(checkout, source_revision, entry, candidate=True)


@dataclass(frozen=True)
class FamilyReview:
    ownership: Literal["validated", "blocked", "unresolved"]
    contradictions: Literal["validated", "blocked", "unresolved"]
    dependencies: Literal["validated", "blocked", "unresolved"]


def _family_review(raw: object, family: CandidateFamilyEvidence, head: str | None) -> FamilyReview:
    if not isinstance(raw, dict) or set(raw) != {"plan_id", "repository", "candidate_head", "children", "selected", "ownership", "contradictions", "dependencies"}:
        raise ValueError("Family review must assess ownership, contradictions and missing dependencies")
    if (raw["plan_id"], raw["repository"], raw["candidate_head"]) != (family.plan_id, family.specification_repository, head):
        raise ValueError("Family review belongs to a different submission or S revision")
    for name, numbers in (("children", [member.issue for member in family.children]), ("selected", list(family.selected))):
        value = raw[name]
        if not isinstance(value, list) or not all(type(item) is int for item in value) or value != numbers:
            raise ValueError("Family review must cover the exact child set and selected group")
    verdict = FamilyReview(raw["ownership"], raw["contradictions"], raw["dependencies"])
    if any(value not in ("validated", "blocked", "unresolved") for value in asdict(verdict).values()):
        raise ValueError("Invalid family review verdict")
    return verdict


def _parse_assessment(
    response: str, operation: str, intents: tuple[CandidateIntent, ...], documents: Mapping[int, str], previous: Mapping[int, str], checkout: Path, source_revision: str, family: CandidateFamilyEvidence | None, candidate_head: str | None, amendment: AmendmentEvidence | None
) -> CandidateAssessment:
    raw = json.loads(response, object_pairs_hook=_object)
    fields = {"status", "documents", "findings", "choices", "source_evidence"}
    family_review = None
    if family and family.children and operation == "review":
        fields.add("family_review")
        family_review = _family_review(raw.get("family_review") if isinstance(raw, dict) else None, family, candidate_head)
    if amendment and isinstance(raw, dict):
        revised = documents != {amendment.issue: amendment.approved_document}
        needs_scope = operation == "review" and (raw.get("status") == "repair" or (raw.get("status") == "ready" and revised))
        if needs_scope or (operation == "repair" and raw.get("status") == "written"):
            # A generic pass or author response cannot establish preserved intent.
            # Publication also requires independent scope evidence. The resulting head
            # must independently qualify in a separate review occurrence.
            expected = {"binding_id": amendment.binding_id, "initial_commit": amendment.initial_commit, "candidate_head": candidate_head, "intent": "preserved"}
            if raw.get("amendment_scope") != expected:
                return CandidateAssessment("blocked", findings=("Missing or conflicting amendment scope confirmation",), family_review=family_review)
            fields.add("amendment_scope")
    if not isinstance(raw, dict) or set(raw) != fields:
        raise ValueError("Invalid candidate response fields")
    _source_citations(raw["source_evidence"], checkout, source_revision)
    findings = raw["findings"]
    choices = raw["choices"]
    updates = raw["documents"]
    if not isinstance(findings, list) or not all(isinstance(x, str) and x.strip() for x in findings) or not isinstance(choices, list) or not isinstance(updates, dict):
        raise ValueError("Invalid candidate response content")
    status = raw["status"]
    if not isinstance(status, str):
        raise ValueError("Invalid candidate status")
    if family_review:
        adverse = any(value != "validated" for value in asdict(family_review).values())
        if status == "ready" and adverse:
            raise ValueError("Unresolved or invalid family decomposition cannot authorize a candidate")
        if status == "blocked" and adverse and findings and not updates and not choices:
            return CandidateAssessment("blocked", findings=tuple(findings), family_review=family_review)
    if status == "decision" and not updates and findings and len(choices) >= 2:
        options = []
        for choice in choices:
            if not isinstance(choice, dict) or set(choice) != {"label", "consequence"} or not all(isinstance(v, str) and v.strip() for v in choice.values()):
                raise ValueError("Each candidate choice needs a label and concrete consequence")
            options.append(CandidateChoice(choice["label"].strip(), choice["consequence"].strip()))
        if len({c.label.casefold() for c in options}) != len(options) or len({c.consequence.casefold() for c in options}) != len(options):
            raise ValueError("The proposed decision alternatives must be distinct")
        return CandidateAssessment("decision", findings=tuple(findings), choices=tuple(options), family_review=family_review)
    if choices:
        raise ValueError("Only a pending decision may offer choices")
    if operation == "review":
        if updates or status not in {"ready", "repair"} or (status == "ready") == bool(findings):
            raise ValueError("Review requires an unambiguous current-revision verdict")
        structural = [f"#{item.issue_number}: {message}" for item in intents for message in _document_findings(item, documents[item.issue_number], previous.get(item.issue_number))]
        combined = tuple(dict.fromkeys([*findings, *structural]))
        return CandidateAssessment("repair", findings=combined, family_review=family_review) if combined else CandidateAssessment("ready", family_review=family_review)
    if status != "written" or findings or set(updates) != {str(item.issue_number) for item in intents}:
        raise ValueError("Authoring must return exactly the declared members' complete documents")
    written = {intent.issue_number: _author_document(intent, updates[str(intent.issue_number)]) for intent in intents}
    for intent in intents:
        errors = _document_findings(intent, written[intent.issue_number], documents.get(intent.issue_number) or previous.get(intent.issue_number))
        if errors:
            raise ValueError(f"Invalid candidate document for #{intent.issue_number}: {' '.join(errors)}")
    if operation == "repair" and written == documents:
        raise ValueError("A repair must change the affected specification")
    return CandidateAssessment("written", documents=written)


def _model_response(prompt: str, *, prompt_argv_max_bytes: int | None = None) -> str:
    from .backend_manager import run_llm_prompt
    from .cli_helpers import create_adversarial_validation_backend_manager

    manager = create_adversarial_validation_backend_manager(validation_kind="issue")
    if manager is None:
        if prompt_argv_max_bytes is not None:
            raise CandidateTransportUnavailable("No read-only specification backend is available")
        raise RuntimeError("No read-only specification backend is available")
    if prompt_argv_max_bytes is None:
        return run_llm_prompt(prompt, backend_manager=manager, is_noedit=True)
    try:
        return run_llm_prompt(prompt, backend_manager=manager, is_noedit=True, prompt_argv_max_bytes=prompt_argv_max_bytes)
    except (ValueError, RuntimeError, OSError) as exc:
        raise CandidateTransportUnavailable(f"Complete specification candidate review transport unavailable: {exc}") from exc


def evaluate_candidate(
    *,
    operation: Literal["draft", "review", "repair"],
    source_checkout: Path,
    implementation_repository: str,
    source_revision: str,
    specification_repository: str,
    candidate_head: str | None,
    intents: tuple[CandidateIntent, ...],
    documents: Mapping[int, str],
    submitted_issues: tuple[SubmittedIssueText, ...],
    findings: tuple[str, ...] = (),
    selection: str | None = None,
    previous_documents: Mapping[int, str] | None = None,
    amendment: AmendmentEvidence | None = None,
    authenticated_decision: dict[str, str | int] | None = None,
    family: CandidateFamilyEvidence | None = None,
    product_client: GitHubClient | None = None,
    prompt_runner: Callable[[str], str] | None = None,
) -> CandidateAssessment:
    """Inspect an immutable product tree; return candidate data without writing either repository."""
    members = {item.issue_number for item in intents}
    if not members or len(members) != len(intents) or any(not item.objective.strip() or not item.source_identity.strip() for item in intents):
        raise ValueError("Every distinct candidate member needs confirmed intent")
    if tuple(item.issue_number for item in submitted_issues) != tuple(item.issue_number for item in intents) or any(
        not source.matches(implementation_repository, intent.issue_number, source.native_issue_id, intent.source_identity, intent.objective) for source, intent in zip(submitted_issues, intents)
    ):
        raise ValueError("Every candidate member needs its complete original submitted Issue text")
    for number in members:
        canonical_specification_path(number)
    full_sha = r"(?:[0-9a-f]{40}|[0-9a-f]{64})"
    if operation not in {"draft", "review", "repair"} or not re.fullmatch(full_sha, source_revision):
        raise ValueError("Invalid operation or immutable product revision")
    if candidate_head is not None and not re.fullmatch(full_sha, candidate_head):
        raise ValueError("Invalid candidate specification HEAD")
    if (operation != "draft" and (not candidate_head or set(documents) != members)) or not set(documents) <= members or not set(previous_documents or {}) <= members:
        raise ValueError("Candidate HEAD and member documents must match the declared set")
    remote = _git(source_checkout, "remote", "get-url", "origin").decode().strip()
    origin = parse_github_repo_from_url(remote)
    if not origin or origin.casefold() != implementation_repository.casefold() or not specification_repository or implementation_repository.casefold() == specification_repository.casefold():
        raise ValueError("Candidate preflight requires the recorded distinct product and specification repositories")

    data: dict[str, object] = {
        "operation": operation,
        "implementation_repository": implementation_repository,
        "source_revision": source_revision,
        "specification_repository": specification_repository,
        "candidate_head": candidate_head,
        "members": [asdict(item) for item in intents],
        "original_submitted_issues": [asdict(item) for item in submitted_issues],
        "documents": dict(documents),
        "previous_documents": dict(previous_documents or {}),
        "findings": findings,
        "owner_selection": selection,
    }
    if amendment:
        data["registered_amendment"] = asdict(amendment)
        if authenticated_decision:
            data["authenticated_amendment_decision"] = authenticated_decision
    if family:
        if family.implementation_repository != implementation_repository or family.specification_repository != specification_repository or set(family.selected) != members:
            raise ValueError("Candidate family input differs from its selected repository and Issue group")
        data["family"] = family.review_scope()
    prepare_product_source(source_checkout, implementation_repository, source_revision, github=product_client)
    with TemporaryDirectory(prefix="auto-coder-spec-preflight-") as directory:
        checkout = Path(directory) / "product"
        try:
            # A runtime object cache can have an unborn HEAD and no refs. Local
            # clone may treat it as empty and omit the alternates relationship.
            object_format = _git(source_checkout, "rev-parse", "--show-object-format").decode().strip()
            objects = _git(source_checkout, "rev-parse", "--path-format=absolute", "--git-path", "objects").rstrip(b"\n")
            _git(Path(directory), "init", "--quiet", "--template=", "--object-format=" + object_format, "--", str(checkout))
            # Native local clone copies line-delimited absolute alternates;
            # quoted entries cannot survive that downstream private clone.
            if b"\n" in objects:
                raise ValueError("Product object directory cannot be represented in native clone alternates")
            (checkout / ".git" / "objects" / "info" / "alternates").write_bytes(objects + b"\n")
            commit = _git(checkout, "rev-parse", "--verify", source_revision + "^{commit}")
            if commit.decode().strip() != source_revision:
                raise ValueError("Identified product revision is not a commit")
            _git(checkout, "checkout", "--detach", source_revision)
            # Checkout can return zero after reporting an unreadable tracked blob.
            _git(checkout, "diff", "--quiet", "--no-ext-diff", "--no-textconv", source_revision, "--")
            data["product_files"] = _source_preview(checkout, source_revision)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise ProductSourceUnavailable(f"Product source unavailable at {source_revision}: {exc}") from None
        # Backends escape literal @ mentions. Encoding them as JSON escapes
        # preserves the decoded Issue bytes across those transports.
        evidence = json.dumps(data, ensure_ascii=False, sort_keys=True).replace("@", r"\u0040")
        prompt = render_prompt("specification_candidate.assess", evidence=evidence)
        if len(prompt.encode("utf-8")) > _CANDIDATE_PROMPT_MAX_BYTES and (operation != "review" or prompt_runner is not None):
            raise CandidateInputTooLarge(f"Complete specification candidate {operation} prompt exceeds the {_CANDIDATE_PROMPT_MAX_BYTES}-byte transport budget for Issues {sorted(members)}")
        token = bind_command_execution_cwd(str(checkout))
        try:
            if operation == "review" and prompt_runner is None:
                response = _model_response(prompt, prompt_argv_max_bytes=_CANDIDATE_PROMPT_MAX_BYTES)
            else:
                response = (prompt_runner or _model_response)(prompt)
        finally:
            reset_command_execution_cwd(token)
        return _parse_assessment(response, operation, intents, documents, previous_documents or {}, checkout, source_revision, family, candidate_head, amendment)
