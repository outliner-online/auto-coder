"""Cross-head PR finding reconciliation before idempotent GitHub publication.

Implements Stage S3 of convergent PR review tracking (#2134, GitHub Issue #2137):
reconciles repeated PR review observations with existing blockers and GitHub threads
before publication, preventing duplicate roots across heads while preserving distinct defects.
"""

from __future__ import annotations

import hashlib
import json
import re
import string
import uuid
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Optional, Sequence

if TYPE_CHECKING:
    from .github_app_reviewer import ReviewerAppIdentity
from .accepted_finding_bridge import SOURCE_ALIAS_TYPE
from .adversarial_validator import (
    AdversarialValidationFinding,
    AdversarialValidationResult,
    TestOracleGap,
    _observation_evidence_origin_identity,
    _observation_identity,
)
from .canonical_pr_blocker_ledger import (
    AssociationAmbiguityError,
    BlockerAdmissionPayload,
    BlockerAlias,
    BlockerLedgerSnapshot,
    BlockerSnapshot,
    CanonicalPRBlockerLedger,
    CorrectionScope,
    QualifiedRequirement,
    ReconciliationDecision,
)
from .execution_trace import EventKind, Outcome, get_trace_collector
from .logger_config import get_logger
from .ordinary_correction_references import (
    CANONICAL_CORRECTION_PREFIX,
    ORDINARY_LABEL_ALIAS,
    ORDINARY_OBSERVATION_ALIAS,
    correction_scope_fingerprint,
    qualified_requirements,
    reference_target_error,
    requirement_identities,
    validate_correction_reference,
)
from .reviewer_session_registry import RequirementObservation

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Domain Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoricalCorrection:
    """One independently actionable correction extracted from a GitHub review comment."""

    comment_id: int = 0
    category: str = "IMPLEMENTATION"
    blocker_id: Optional[str] = None
    blocker_identity_conflict: tuple[str, ...] = ()
    gap_id: Optional[str] = None
    requirement_ids: tuple[str, ...] = ()
    authoritative_boundary: str = ""
    incorrect_behavior_or_invariant: str = ""
    required_outcome: str = ""
    body_text: str = ""
    path: str = ""
    line: Optional[int] = None
    commit_id: str = ""


@dataclass(frozen=True)
class HistoricalRootParseResult:
    """Result of parsing and authenticating historical PR review comments."""

    corrections: tuple[HistoricalCorrection, ...] = ()
    unverified_comment_ids: tuple[int, ...] = ()
    reply_comment_ids: tuple[int, ...] = ()
    all_authenticated_root_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ObservationCandidate:
    """Normalized observation scope to reconcile against ledger blockers."""

    source_type: str = ""  # "FINDING" or "TEST_ORACLE_GAP"
    category: str = ""  # "IMPLEMENTATION", "TEST_ORACLE", "SPECIFICATION", "REGRESSION"
    requirement_ids: tuple[str, ...] = ()
    authoritative_boundary: str = ""
    incorrect_behavior_or_invariant: str = ""
    required_outcome: str = ""
    original_objective_anchor: Optional[str] = None
    observation_identity: str = ""
    evidence: str = ""
    finding_ref: Optional[AdversarialValidationFinding] = None
    gap_ref: Optional[TestOracleGap] = None


@dataclass(frozen=True)
class FindingReconciliationResult:
    """Outcome of reconciling an entire validation result against the ledger."""

    snapshot: Optional[BlockerLedgerSnapshot] = None
    already_rooted_blocker_ids: tuple[str, ...] = ()
    unrooted_blocker_ids: tuple[str, ...] = ()
    blocker_for_finding: tuple[tuple[int, str], ...] = ()  # (finding_index, blocker_id)
    blocker_for_gap: tuple[tuple[str, str], ...] = ()  # (gap_id, blocker_id)
    unrooted_findings: tuple[AdversarialValidationFinding, ...] = ()
    unrooted_finding_blockers: tuple[str, ...] = ()
    unrooted_gaps: tuple[TestOracleGap, ...] = ()
    is_ambiguous: bool = False
    ambiguity_reason: Optional[str] = None


# ---------------------------------------------------------------------------
# Historical Comment Parsing (REQ-004, REQ-006, AS-002)
# ---------------------------------------------------------------------------


_BLOCKER_ID_LINE_RE = re.compile(r"^\s*Blocker identity:\s*`?([A-Za-z0-9_-]+)`?\s*$", re.IGNORECASE)
_GAP_ID_RE = re.compile(r"(?:Gap identity:\s*`?([^`\s\n]+)`?|gap_id[=:]\s*`?([^`\s\n]+)`?|TEST_ORACLE_GAP\s+([a-zA-Z0-9_-]+))", re.IGNORECASE)
_REQ_ID_RE = re.compile(r"\b(REQ-[0-9A-Za-z_-]+)\b")


def parse_historical_pr_review_roots(
    comments: Sequence[dict[str, object]],
    reviewer_identity: Optional[ReviewerAppIdentity] = None,
    repo_name: str = "",
    pr_number: int = 0,
) -> HistoricalRootParseResult:
    """Parse historical review comments across all pages, filtering by authentic root status.

    Per REQ-004 and REQ-006:
    - Exclude comments with `in_reply_to_id` (replies are not roots).
    - Exclude comments from unverified authors (must match reviewer_identity).
    - Forged matching markers from unverified authors grant no authority and establish no aliases.
    - Parse compound roots owning multiple corrections, retaining all obligations.
    """
    corrections: list[HistoricalCorrection] = []
    unverified_ids: list[int] = []
    reply_ids: list[int] = []
    authenticated_root_ids: list[int] = []

    for comment in comments:
        cid = comment.get("id")
        if not isinstance(cid, int) or cid <= 0:
            continue

        in_reply_to = comment.get("in_reply_to_id")
        if in_reply_to is not None:
            reply_ids.append(cid)
            continue

        user = comment.get("user")
        user_login = user.get("login") if isinstance(user, dict) else None
        if reviewer_identity is not None and not reviewer_identity.matches_login(user_login):
            unverified_ids.append(cid)
            continue

        authenticated_root_ids.append(cid)
        body = str(comment.get("body", ""))
        path = str(comment.get("path", ""))
        raw_line = comment.get("line")
        line_val: Optional[int] = raw_line if isinstance(raw_line, int) else None
        commit_id = str(comment.get("commit_id", ""))

        sections = _split_historical_comment_sections(body)

        for section in sections:
            parsed = _parse_comment_section(section, cid, path, line_val, commit_id)
            if parsed is not None:
                corrections.append(parsed)

    return HistoricalRootParseResult(
        corrections=tuple(corrections),
        unverified_comment_ids=tuple(unverified_ids),
        reply_comment_ids=tuple(reply_ids),
        all_authenticated_root_ids=tuple(authenticated_root_ids),
    )


_SECTION_START_RE = re.compile(r"(?=(?:### Auto-Coder |### (?:Adversarial|Material)|Issue \d+:|\n\n---\n\n))")


def _split_historical_comment_sections(body: str) -> list[str]:
    """Split compound findings without treating fenced examples as sections."""
    masked = _mask_fenced_markdown(body)
    starts = [match.start() for match in _SECTION_START_RE.finditer(masked)]
    boundaries = sorted({0, *starts, len(body)})
    sections = [body[start:end].strip() for start, end in zip(boundaries, boundaries[1:]) if body[start:end].strip()]
    return sections or [body]


def _mask_fenced_markdown(text: str) -> str:
    """Mask fenced Markdown while retaining offsets and line structure."""
    masked_parts: list[str] = []
    in_fence = False
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        is_fence = stripped.startswith("```") or stripped.startswith("~~~")
        if in_fence or is_fence:
            masked_parts.append("".join("\n" if char == "\n" else " " for char in line))
        else:
            masked_parts.append(line)
        if is_fence:
            in_fence = not in_fence

    return "".join(masked_parts)


def _parse_comment_section(
    section_text: str,
    comment_id: int,
    path: str,
    line: Optional[int],
    commit_id: str,
) -> Optional[HistoricalCorrection]:
    """Parse a single finding or gap section within a review comment."""
    authoritative_text = re.sub(r"<!--.*?-->", "", _mask_fenced_markdown(section_text), flags=re.DOTALL)
    lower_text = authoritative_text.lower()
    is_gap = "test-oracle gap" in lower_text or "test oracle gap" in lower_text or "test_oracle" in lower_text or "gap identity" in lower_text
    # Strong regression-gap roots declare these fields without the ordinary
    # validator's gap heading. Both fields distinguish them from findings that
    # merely mention regression tests as supporting evidence.
    is_gap = is_gap or bool(_extract_section_field(authoritative_text, "Incorrect implementation admitted by tests") and _extract_section_field(authoritative_text, "Why tests admit it"))
    is_finding = "adversarial finding" in lower_text or "finding" in lower_text or "violated requirement" in lower_text or "requirement:" in lower_text or bool(_REQ_ID_RE.search(authoritative_text))
    if not (is_gap or is_finding or _standalone_blocker_identities(section_text) or _GAP_ID_RE.search(authoritative_text)):
        return None

    blocker_ids = _standalone_blocker_identities(section_text)
    blocker_id = blocker_ids[0] if len(blocker_ids) == 1 else None

    gap_id = None
    gap_match = _GAP_ID_RE.search(authoritative_text)
    if gap_match:
        gap_id = next((g.strip() for g in gap_match.groups() if g), None)

    req_ids = tuple(dict.fromkeys(_REQ_ID_RE.findall(authoritative_text)))
    category = "TEST_ORACLE" if is_gap else "IMPLEMENTATION"

    boundary = _extract_section_field(authoritative_text, "Authoritative boundary")
    if not boundary:
        boundary = _extract_section_field(authoritative_text, "Affected boundary")
    if not boundary:
        boundary = _extract_section_field(section_text, "Reachable path")
    if not boundary:
        bound_m = re.search(r"^\s*(?:Path|Boundary|File):\s*([^\s\n]+)", authoritative_text, re.IGNORECASE | re.MULTILINE)
        if bound_m:
            boundary = bound_m.group(1).strip()
        else:
            boundary = path or "repository"

    invariant = _extract_section_field(section_text, "Protected invariant")
    if not invariant:
        invariant = _extract_section_field(section_text, "Actual behavior")
    if not invariant:
        invariant = _extract_section_field(authoritative_text, "Actual")
    if not invariant:
        invariant = _extract_section_field(section_text, "Minimal plausible incorrect implementation")
    if not invariant:
        for line_entry in authoritative_text.splitlines():
            l_str = line_entry.strip()
            if l_str and not l_str.startswith("#") and not l_str.startswith("*") and not l_str.lower().startswith("requirement") and not l_str.lower().startswith("path"):
                invariant = l_str
                break
    if not invariant:
        invariant = authoritative_text[:200].strip()

    outcome = _extract_section_field(section_text, "Focused regression scenario requested")
    if not outcome:
        outcome = _extract_section_field(section_text, "Required behavior")
    if not outcome:
        outcome = _extract_section_field(authoritative_text, "Expected")
    if not outcome:
        outcome = _extract_section_field(section_text, "Suggested regression scenario")
    if not outcome:
        outcome = invariant

    return HistoricalCorrection(
        comment_id=comment_id,
        category=category,
        blocker_id=blocker_id,
        blocker_identity_conflict=blocker_ids if len(blocker_ids) > 1 else (),
        gap_id=gap_id,
        requirement_ids=req_ids,
        authoritative_boundary=boundary,
        incorrect_behavior_or_invariant=invariant,
        required_outcome=outcome,
        body_text=section_text,
        path=path,
        line=line,
        commit_id=commit_id,
    )


def _standalone_blocker_identities(text: str) -> tuple[str, ...]:
    """Return controller declarations, excluding quoted and fenced examples."""
    identities: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence or stripped.startswith(">"):
            continue
        match = _BLOCKER_ID_LINE_RE.fullmatch(line)
        if match and match.group(1) not in identities:
            identities.append(match.group(1))
    return tuple(identities)


def _extract_section_field(text: str, heading: str) -> str:
    """Read inline or multiline bold fields without consuming the next field."""
    pattern = rf"^\s*\*\*{re.escape(heading)}(?::\*\*|\*\*:?)\s*"
    text = _mask_fenced_markdown(text)
    match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
    if match:
        remainder = text[match.end() :]
        end = re.search(r"^\s*(?:\*\*[^\n]+?\*\*|#{1,6}\s|---\s*$|<!--)", remainder, re.MULTILINE)
        return remainder[: end.start() if end else len(remainder)].strip()
    return ""


# ---------------------------------------------------------------------------
# Scope Extraction & Normalization
# ---------------------------------------------------------------------------


def extract_observation_candidate_from_finding(
    finding: AdversarialValidationFinding,
    issue_number: int = 0,
) -> ObservationCandidate:
    """Extract normalized observation candidate from an ordinary finding."""
    req_ids = tuple(finding.all_requirement_ids)
    boundary = finding.anchor_path or finding.reachability or "repository"
    incorrect_behavior = finding.actual_behavior or finding.counterexample or finding.evidence or "Demonstrated specification violation"
    required_outcome = finding.required_behavior or finding.suggested_regression_scenario or "Corrective behavior according to specification"
    obs_id = finding.finding_identity or finding.correction_identity or "obs_" + hashlib.sha256(json.dumps([req_ids, boundary, incorrect_behavior, required_outcome]).encode()).hexdigest()[:16]

    return ObservationCandidate(
        source_type="FINDING",
        category="IMPLEMENTATION",
        requirement_ids=req_ids,
        authoritative_boundary=boundary,
        incorrect_behavior_or_invariant=incorrect_behavior,
        required_outcome=required_outcome,
        observation_identity=obs_id,
        evidence=finding.evidence,
        finding_ref=finding,
    )


def extract_observation_candidate_from_gap(
    gap: TestOracleGap,
    issue_number: int = 0,
) -> ObservationCandidate:
    """Extract normalized observation candidate from a material test-oracle gap."""
    req_ids = (gap.requirement_id,) if gap.requirement_id else ()
    boundary = gap.authoritative_boundary or gap.anchor_path or "repository"
    incorrect_behavior = gap.invariant or gap.plausible_incorrect_implementation or "Missing regression test protection"
    required_outcome = gap.focused_regression_scenario or gap.material_consequence or "Add focused regression test"
    obs_id = gap.gap_id or "gap_" + hashlib.sha256(json.dumps([req_ids, boundary, incorrect_behavior, required_outcome]).encode()).hexdigest()[:16]

    return ObservationCandidate(
        source_type="TEST_ORACLE_GAP",
        category="TEST_ORACLE",
        requirement_ids=req_ids,
        authoritative_boundary=boundary,
        incorrect_behavior_or_invariant=incorrect_behavior,
        required_outcome=required_outcome,
        observation_identity=obs_id,
        gap_ref=gap,
    )


# ---------------------------------------------------------------------------
# Equivalence & Semantic Matching (REQ-002, REQ-011)
# ---------------------------------------------------------------------------


_FILL_WORDS = {
    "and",
    "or",
    "the",
    "a",
    "an",
    "is",
    "are",
    "was",
    "were",
    "to",
    "in",
    "on",
    "at",
    "by",
    "for",
    "with",
    "about",
    "against",
    "between",
    "into",
    "through",
    "during",
    "before",
    "after",
    "above",
    "below",
    "from",
    "up",
    "down",
    "of",
    "off",
    "over",
    "under",
    "again",
    "further",
    "then",
    "once",
    "here",
    "there",
    "when",
    "where",
    "why",
    "how",
    "all",
    "any",
    "both",
    "each",
    "few",
    "more",
    "most",
    "other",
    "some",
    "such",
    "no",
    "nor",
    "not",
    "only",
    "own",
    "same",
    "so",
    "than",
    "too",
    "very",
    "can",
    "will",
    "just",
    "should",
    "now",
    "must",
    "be",
    "does",
    "do",
    "did",
    "issue",
    "defect",
    "finding",
    "problem",
    "note",
}


def _normalize_tokens(text: str) -> set[str]:
    """Tokenize and filter text for robust semantic comparison across paraphrases."""
    clean = text.lower().translate(str.maketrans(string.punctuation, " " * len(string.punctuation)))
    tokens = clean.split()
    return {t for t in tokens if len(t) > 2 and t not in _FILL_WORDS}


def _normalize_boundary(boundary: str) -> str:
    """Normalize boundary path/component string."""
    return boundary.strip().lower().replace("\\", "/").rstrip("/")


def _scope_texts_match(left: str, right: str) -> bool:
    """Require substantial shared content, rather than an incidental shared word."""
    left_tokens = _normalize_tokens(left)
    right_tokens = _normalize_tokens(right)
    if not left_tokens or not right_tokens:
        return False
    shared = left_tokens & right_tokens
    if left_tokens == right_tokens:
        return True
    return len(shared) >= 2 and len(shared) * 2 >= max(len(left_tokens), len(right_tokens))


def scopes_describe_same_blocker(
    cand: ObservationCandidate,
    blocker: BlockerSnapshot,
    advisory_mode: bool = False,
) -> bool:
    """Determine whether an observation candidate describes the same blocker as an existing one.

    Per REQ-002:
    - Same independently actionable correction on the same authoritative boundary
      with the same incorrect behavior / protected invariant and corrective outcome.
    - Wording, head, requirement-order, evidence-location, thread-anchor, backend,
      or category presentation changes ALONE must preserve that ID.
    - Independently actionable corrections with materially different boundaries or
      outcomes remain separate even if they share a requirement or source file.
    """
    if cand.category and blocker.category and cand.category != blocker.category:
        if not advisory_mode:
            return False

    cand_b = _normalize_boundary(cand.authoritative_boundary)
    blk_b = _normalize_boundary(blocker.authoritative_boundary)

    if not cand_b or not blk_b:
        return False

    boundaries_match = cand_b == blk_b or cand_b in blk_b or blk_b in cand_b
    if not boundaries_match and cand_b and blk_b:
        return False

    cand_reqs = set(cand.requirement_ids)
    blk_reqs = {r.requirement_id for r in blocker.qualified_requirements} | set(requirement_identities(blocker.qualified_requirements))
    if cand_reqs and blk_reqs:
        if not cand_reqs.intersection(blk_reqs):
            return False

    # Both parts of the correction scope must agree. A common requirement,
    # anchor file, or broad remedy must not merge independent obligations.
    return boundaries_match and _scope_texts_match(cand.required_outcome, blocker.required_correction_outcome) and _scope_texts_match(cand.incorrect_behavior_or_invariant, blocker.incorrect_behavior_or_missing_invariant)


def advisory_semantic_match(
    cand: ObservationCandidate,
    candidate_blockers: Sequence[BlockerSnapshot],
) -> tuple[ReconciliationDecision, Optional[str], Optional[str]]:
    """Advisory semantic matching routine per REQ-003 and REQ-011.

    Returns:
        (decision, matched_blocker_id, justification_or_reason)
    """
    matches: list[BlockerSnapshot] = []
    for b in candidate_blockers:
        if scopes_describe_same_blocker(cand, b, advisory_mode=True):
            matches.append(b)

    if len(matches) == 1:
        matched = matches[0]
        category_transition = cand.category != matched.category
        reason = f"Paraphrased correction on boundary {matched.authoritative_boundary!r} " f"with category transition {matched.category} -> {cand.category}" if category_transition else f"Paraphrased observation for existing blocker {matched.blocker_id}"
        return ReconciliationDecision.ASSOCIATE, matched.blocker_id, reason

    if len(matches) > 1:
        reason = f"Observation {cand.observation_identity!r} ambiguously matches {len(matches)} blockers: {[b.blocker_id for b in matches]}"
        return ReconciliationDecision.AMBIGUOUS, None, reason

    return ReconciliationDecision.DISTINCT_DEFECT, None, "Materially distinct correction scope"


def _split_scope_alias(cand: ObservationCandidate) -> BlockerAlias:
    """Retain a split's exact scope independently of attempts and diff anchors."""
    scope = (
        cand.category,
        tuple(sorted(set(cand.requirement_ids))),
        cand.authoritative_boundary,
        cand.incorrect_behavior_or_invariant,
        cand.required_outcome,
    )
    digest = hashlib.sha256(json.dumps(scope, ensure_ascii=True).encode("utf-8")).hexdigest()
    return BlockerAlias(alias_type="reconciliation_split_scope", alias_value=digest)


def _retained_split(cand: ObservationCandidate, blockers: Sequence[BlockerSnapshot]) -> Optional[BlockerSnapshot]:
    """Reuse only a controller-created exact-scope split, never an arbitrary owner."""
    alias = _split_scope_alias(cand)
    return next((blocker for blocker in blockers if any(a.alias_type == alias.alias_type and a.alias_value == alias.alias_value for a in blocker.aliases)), None)


def _record_split(pr_number: int, reason: str) -> None:
    """Observe a durably admitted split without claiming publication success."""
    try:
        get_trace_collector().record_event(
            EventKind.STAGE_RESULT,
            stage_id="pr.adversarial-validation",
            origin="pr.adversarial-validation",
            label=f"pr#{pr_number} review finding split",
            outcome=Outcome.COMPLETED,
            facts={"pr_number": pr_number, "phase": "reconciliation-split", "reason": reason},
        )
    except Exception:
        logger.debug(f"Diagnostic trace recording failed for pr#{pr_number} finding split")


def _observation_alias(cand: ObservationCandidate, api_origin: str, repo_name: str, pr_number: int, head_sha: str, base_sha: str, attempt_id: str) -> BlockerAlias:
    """Bind an accepted observation to its causal input, independent of CAS counters."""
    payload = asdict(cand)
    if cand.finding_ref is not None and cand.finding_ref.original_native_finding_id is None:
        payload["finding_ref"].pop("original_native_finding_id")
    if cand.gap_ref is not None and cand.gap_ref.original_native_finding_id is None:
        payload["gap_ref"].pop("original_native_finding_id")
    identity = [api_origin, repo_name, pr_number, head_sha, base_sha, attempt_id, payload]
    return BlockerAlias(alias_type=ORDINARY_OBSERVATION_ALIAS, alias_value=hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest())


def _label_alias(cand: ObservationCandidate) -> BlockerAlias:
    observation = cand.finding_ref or cand.gap_ref
    label = json.dumps([cand.source_type, cand.observation_identity, observation.correction_identity if observation else ""], separators=(",", ":"))
    return BlockerAlias(alias_type=ORDINARY_LABEL_ALIAS, alias_value=label)


def _canonical_reference_error(
    cand: ObservationCandidate,
    result: AdversarialValidationResult,
    snapshot: BlockerLedgerSnapshot,
    head_sha: str,
    base_sha: str,
    *,
    include_closed: bool = False,
) -> tuple[Optional[str], str]:
    observation = cand.finding_ref or cand.gap_ref
    if observation is None:
        return None, ""
    reference, error = validate_correction_reference(
        result.correction_reference_context,
        observation.correction_identity,
        observation.correction_scope_fingerprint,
        observation.correction_context_fingerprint,
        cand.requirement_ids,
        cand.authoritative_boundary,
        cand.category,
    )
    if error or reference is None:
        return None, error
    context = result.correction_reference_context
    assert context is not None
    error = reference_target_error(context, snapshot.api_origin, snapshot.repository, snapshot.pr_number, head_sha, base_sha)
    if error:
        return None, error
    blocker = snapshot.get_blocker(reference.blocker_id)
    if blocker is None or (not include_closed and blocker not in snapshot.get_open_blockers()) or correction_scope_fingerprint(blocker) != reference.scope_fingerprint:
        return None, "Canonical correction reference no longer identifies the supplied open accepted scope"
    if blocker.category != reference.category and {blocker.category, reference.category} != {"IMPLEMENTATION", "TEST_ORACLE"}:
        return None, "Canonical correction reference category no longer matches the supplied scope"
    if cand.gap_ref and cand.gap_ref.gap_id:
        owners = snapshot.get_blockers_for_alias("test_oracle_gap", cand.gap_ref.gap_id)
        if any(owner.blocker_id != blocker.blocker_id for owner in owners):
            return None, "Canonical correction reference contradicts retained test-gap ownership"
    if cand.finding_ref and cand.finding_ref.finding_identity:
        for alias_type in (SOURCE_ALIAS_TYPE, "test_oracle_gap"):
            owners = snapshot.get_blockers_for_alias(alias_type, cand.finding_ref.finding_identity)
            if any(owner.blocker_id != blocker.blocker_id for owner in owners):
                return None, "Canonical correction reference contradicts retained source ownership"
    return blocker.blocker_id, ""


def _ordinary_observation_candidates(result: AdversarialValidationResult, issue_number: int = 0) -> tuple[ObservationCandidate, ...]:
    return tuple(extract_observation_candidate_from_finding(finding, issue_number) for finding in result.findings) + tuple(extract_observation_candidate_from_gap(gap, issue_number) for gap in result.open_test_oracle_gaps)


class UnrecordedOrdinaryObservationError(AssociationAmbiguityError):
    """An ordinary observation has no accepted causal alias in this namespace."""


def ordinary_observation_owners(
    snapshot: BlockerLedgerSnapshot,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    base_sha: str,
    result: AdversarialValidationResult,
    *,
    include_closed: bool = False,
) -> tuple[str, ...]:
    """Return unique causal owners in publication order."""
    bindings = ordinary_observation_bindings(snapshot, repo_name, pr_number, head_sha, base_sha, result, include_closed=include_closed)
    return tuple(dict.fromkeys(owner.blocker_id for _, owner in bindings))


def ordinary_observation_bindings(
    snapshot: BlockerLedgerSnapshot,
    repo_name: str,
    pr_number: int,
    head_sha: str,
    base_sha: str,
    result: AdversarialValidationResult,
    *,
    include_closed: bool = False,
) -> tuple[tuple[ObservationCandidate, BlockerSnapshot], ...]:
    """Read accepted ordinary ownership without reconciliation or ledger writes.

    The head, base and result attempt must be those used by the publisher. Missing
    causal aliases have a distinct error so an authenticated legacy root can be
    resolved separately; ambiguous, closed or contradictory owners never acquire
    authority from a fallback. Root availability is checked by the handoff caller.
    Input-only recovery may include closed owners to leave their lifecycle
    recovery reachable; corrective handoff always requires open owners.
    """
    if snapshot.repository != repo_name or snapshot.pr_number != pr_number:
        raise AssociationAmbiguityError("Ordinary observation ownership belongs to another PR namespace")
    bindings = []
    missing = False
    open_ids = {blocker.blocker_id for blocker in snapshot.get_open_blockers()}
    for candidate in _ordinary_observation_candidates(result):
        canonical_owner, error = _canonical_reference_error(candidate, result, snapshot, head_sha, base_sha, include_closed=include_closed)
        if error:
            raise AssociationAmbiguityError(error)
        alias = _observation_alias(candidate, snapshot.api_origin, repo_name, pr_number, head_sha, base_sha, result.attempt_id)
        matches = snapshot.get_blockers_for_alias(alias.alias_type, alias.alias_value)
        if not matches:
            missing = True
            continue
        if len(matches) != 1:
            raise AssociationAmbiguityError("Ordinary observation has ambiguous retained ownership")
        owner = matches[0].blocker_id
        if owner not in open_ids and not include_closed:
            raise AssociationAmbiguityError("Ordinary observation owner is no longer open")
        if canonical_owner is not None and canonical_owner != owner:
            raise AssociationAmbiguityError("Ordinary observation contradicts its retained canonical owner")
        bindings.append((candidate, matches[0]))
    if missing:
        raise UnrecordedOrdinaryObservationError("Ordinary observation has no accepted causal ownership mapping")
    return tuple(bindings)


def _candidate_labels(candidate: ObservationCandidate) -> set[str]:
    source = candidate.finding_ref or candidate.gap_ref
    return {candidate.observation_identity, source.correction_identity} - {""} if source else set()


def _implementation_scope_binding(
    candidate: ObservationCandidate,
    result: AdversarialValidationResult,
    causal_alias: BlockerAlias,
) -> Optional[tuple[RequirementObservation, BlockerAlias]]:
    """Derive the boundary from the accepted finding independently of owner claims."""
    finding = candidate.finding_ref
    context = result.correction_reference_context
    if (
        not result.needs_fix
        or not result.attempt_id
        or context is None
        or finding is None
        or finding.evidence_classification != "DEMONSTRATED"
        or not finding.counterexample.strip()
        or not finding.finding_identity
        or not finding.correction_identity
        or finding.correction_identity == finding.finding_identity
        or finding.correction_identity.startswith(CANONICAL_CORRECTION_PREFIX)
    ):
        return None

    # Only the controller's expansion of a structured reference carries
    # source provenance. Free-form observations never acquire it by similarity.
    matches = [
        item
        for item in result.requirement_observations
        if item.requirement_id in candidate.requirement_ids
        and item.observation_id == _observation_identity(item.requirement_id, finding.finding_identity)
        and item.scope_anchor == finding.finding_identity
        and item.source_finding_digest == finding.observation_source_digest
        and not item.remaining_question
        and item.owner_concern_id == finding.correction_identity
        and item.outcome == item.evidence_outcome == "VIOLATED"
        and not item.reuses_prior_evidence
        and item.observed_head_sha == item.assessment_head_sha == context.head_sha
        and item.observed_base_sha == item.assessment_base_sha == context.base_sha
        and item.validation_snapshot == item.assessment_validation_snapshot == context.validation_snapshot
        and item.requirement_manifest_identity == item.assessment_requirement_manifest_identity == context.requirement_manifest_identity
        and item.evidence_origin_id == _observation_evidence_origin_identity(item)
    ]
    if len(matches) != 1:
        return None
    (item,) = matches
    if sum(other.observation_id == item.observation_id for other in result.requirement_observations) != 1:
        return None
    # Commit the complete accepted execution alongside the attempt-bound
    # finding. Replaying an existing finding never backfills this evidence.
    payload = json.dumps([causal_alias.alias_value, asdict(item)], sort_keys=True)
    return item, BlockerAlias(alias_type="ordinary_implementation_scope_v1", alias_value=hashlib.sha256(payload.encode()).hexdigest())


def ordinary_repair_observations(
    snapshot: BlockerLedgerSnapshot,
    result: AdversarialValidationResult,
    bindings: Sequence[tuple[ObservationCandidate, BlockerSnapshot]],
    head_sha: str,
) -> list[RequirementObservation]:
    """Project accepted correction labels only through their exact publication bindings."""
    if not result.needs_fix or not result.attempt_id or not result.requirement_observations:
        return result.requirement_observations

    direct_owners: dict[str, set[str]] = {}
    for blocker in snapshot.get_open_blockers():
        for concern in blocker.concern_ids:
            direct_owners.setdefault(concern, set()).add(blocker.blocker_id)

    claims: dict[str, list[tuple[ObservationCandidate, BlockerSnapshot]]] = {}
    for candidate, owner in bindings:
        for label in _candidate_labels(candidate):
            claims.setdefault(label, []).append((candidate, owner))

    context = result.correction_reference_context
    scoped_owners: dict[str, str] = {}
    ambiguous: set[str] = set()
    for label, matches in claims.items():
        if label.startswith(CANONICAL_CORRECTION_PREFIX):
            continue
        direct = direct_owners.get(label, set())
        candidate, owner = matches[0]
        if len(matches) != 1 or direct - {owner.blocker_id}:
            ambiguous.add(label)
            continue
        if direct or context is None or label == candidate.observation_identity:
            continue
        if owner.category != "IMPLEMENTATION" or not owner.get_root_comment_ids() or candidate.observation_identity not in owner.concern_ids:
            continue
        if snapshot.get_blockers_for_alias(ORDINARY_LABEL_ALIAS, _label_alias(candidate).alias_value) != (owner,):
            continue
        causal = _observation_alias(candidate, snapshot.api_origin, snapshot.repository, snapshot.pr_number, head_sha, context.base_sha, result.attempt_id)
        binding = _implementation_scope_binding(candidate, result, causal)
        if binding is not None:
            item, alias = binding
            if snapshot.get_blockers_for_alias(alias.alias_type, alias.alias_value) == (owner,):
                scoped_owners[item.observation_id] = owner.blocker_id

    projected = []
    for item in result.requirement_observations:
        # Keep ambiguous progress visible to suppress whole-blocker fallback.
        if item.owner_concern_id in ambiguous:
            projected.append(replace(item, owner_concern_id=""))
        elif item.observation_id in scoped_owners:
            projected.append(replace(item, owner_concern_id=f"{CANONICAL_CORRECTION_PREFIX}{scoped_owners[item.observation_id]}"))
        else:
            projected.append(item)
    return projected


# ---------------------------------------------------------------------------
# High-Level Reconciliation Coordinator (REQ-001, REQ-004, REQ-005, REQ-010)
# ---------------------------------------------------------------------------


def reconcile_pr_findings_before_publication(
    ledger: CanonicalPRBlockerLedger,
    api_origin: str,
    repo_name: str,
    pr_number: int,
    issue_number: int,
    head_sha: str,
    base_sha: str,
    val_result: AdversarialValidationResult,
    historical_parse: HistoricalRootParseResult,
    attempt_id: str = "",
    expected_ledger_revision: Optional[int] = None,
) -> FindingReconciliationResult:
    """Coordinate reconciliation of validation observations against the ledger and GitHub roots.

    Performs:
    1. Namespace initialization if necessary.
    2. Historical root import: groups authenticated root comments, picks earliest numeric ID
       as canonical publication target, records aliases, and preserves compound root obligations (REQ-004).
    3. Rereview observation reconciliation: matches each finding and gap against candidate scopes.
    4. Categorizes items into already-rooted (reuse canonical root) vs unrooted (require publication).
    5. Splits ambiguous scopes while retaining all existing obligations.
    """
    try:
        snapshot = ledger.get_snapshot(api_origin, repo_name, pr_number, require_retained_state=True)
    except Exception:
        snapshot = ledger.initialize_namespace(api_origin, repo_name, pr_number)

    rev = snapshot.ledger_revision if expected_ledger_revision is None else expected_ledger_revision

    try:
        rev = _bootstrap_historical_roots(
            ledger,
            api_origin,
            repo_name,
            pr_number,
            issue_number,
            head_sha,
            base_sha,
            historical_parse.corrections,
            rev,
        )
    except AssociationAmbiguityError as exc:
        return FindingReconciliationResult(
            snapshot=ledger.get_snapshot(api_origin, repo_name, pr_number, require_retained_state=True),
            is_ambiguous=True,
            ambiguity_reason=str(exc),
        )
    snapshot = ledger.get_snapshot(api_origin, repo_name, pr_number, require_retained_state=True)

    candidates = _ordinary_observation_candidates(val_result, issue_number)
    label_counts = Counter(label for candidate in candidates for label in _candidate_labels(candidate))

    # Validate every explicit reference before admitting any new observation.
    # A contradictory reference must not quietly become another correction.
    canonical_owners: dict[int, str] = {}
    for index, cand in enumerate(candidates):
        owner, reference_error = _canonical_reference_error(cand, val_result, snapshot, head_sha, base_sha)
        if reference_error:
            return FindingReconciliationResult(snapshot=snapshot, is_ambiguous=True, ambiguity_reason=reference_error)
        if owner:
            canonical_owners[index] = owner

    already_rooted: list[str] = []
    unrooted: list[str] = []
    blocker_for_finding: list[tuple[int, str]] = []
    blocker_for_gap: list[tuple[str, str]] = []
    unrooted_findings: list[AdversarialValidationFinding] = []
    unrooted_finding_blockers: list[str] = []
    unrooted_gaps: list[TestOracleGap] = []

    finding_idx = 0
    for candidate_index, cand in enumerate(candidates):
        open_blockers = snapshot.get_open_blockers()
        all_blockers = snapshot.blockers

        matched_blocker_id: Optional[str] = canonical_owners.get(candidate_index)
        canonical_reference = matched_blocker_id is not None
        observation_alias = _observation_alias(cand, snapshot.api_origin, repo_name, pr_number, head_sha, base_sha, attempt_id)
        publication_aliases = [observation_alias, _label_alias(cand)]
        if cand.finding_ref and attempt_id == val_result.attempt_id and label_counts[cand.finding_ref.correction_identity] == 1:
            scope_binding = _implementation_scope_binding(cand, val_result, observation_alias)
            if scope_binding is not None:
                publication_aliases.append(scope_binding[1])
        replay_owners = snapshot.get_blockers_for_alias(observation_alias.alias_type, observation_alias.alias_value)
        if len(replay_owners) > 1 or replay_owners and matched_blocker_id and replay_owners[0].blocker_id != matched_blocker_id:
            return FindingReconciliationResult(snapshot=snapshot, is_ambiguous=True, ambiguity_reason="Ordinary observation has contradictory retained ownership")
        if replay_owners:
            matched_blocker_id = replay_owners[0].blocker_id
        retained_split = _retained_split(cand, open_blockers)
        if not matched_blocker_id and retained_split is not None:
            matched_blocker_id = retained_split.blocker_id
        if not matched_blocker_id and cand.gap_ref and cand.gap_ref.gap_id:
            for b in all_blockers:
                for alias in b.aliases:
                    if alias.alias_type == "test_oracle_gap" and alias.alias_value == cand.gap_ref.gap_id:
                        matched_blocker_id = b.blocker_id
                        break
                if matched_blocker_id:
                    break

        if not matched_blocker_id and cand.finding_ref is not None and cand.finding_ref.finding_identity:
            # An accepted Strong finding is identified by its exact source alias,
            # so a restatement references the existing root instead of a new one.
            # A regression gap promoted to a finding (an explicit test deliverable) keeps the gap
            # identity, so its original blocker and root are referenced under that alias too.
            finding_identities = {cand.finding_ref.finding_identity, cand.finding_ref.correction_identity} - {""}
            for b in all_blockers:
                if any(alias.alias_value in finding_identities and alias.alias_type in {SOURCE_ALIAS_TYPE, "test_oracle_gap"} for alias in b.aliases):
                    matched_blocker_id = b.blocker_id
                    break

        if not matched_blocker_id:
            decision, associated_id, reason = advisory_semantic_match(cand, open_blockers)
        else:
            decision, associated_id, reason = ReconciliationDecision.ASSOCIATE, matched_blocker_id, "Matched retained controller scope or explicit TOG ID alias"

        split_aliases: list[BlockerAlias] = []
        if decision == ReconciliationDecision.AMBIGUOUS:
            # Similarity does not authorize merging or closing existing owners.
            # Admit the observation independently and retain its exact identity
            # so later attempts do not create another split.
            logger.bind(repository=repo_name, target=str(pr_number), phase="reconciliation-split").warning(f"Splitting ambiguous review observation: {reason}")
            split_aliases.append(_split_scope_alias(cand))
            decision = ReconciliationDecision.DISTINCT_DEFECT

        if replay_owners:
            # The exact causal observation has already been committed, including
            # its aliases. Publication receipts or unrelated writes cannot renew it.
            effective_id = replay_owners[0].blocker_id
        elif decision == ReconciliationDecision.ASSOCIATE and associated_id:
            effective_id = associated_id
            justified_transition = False
            transition_reason = ""
            target_blocker = snapshot.get_blocker(effective_id)
            effective_category = target_blocker.category if canonical_reference and target_blocker is not None and target_blocker.category == "IMPLEMENTATION" else cand.category
            if target_blocker and target_blocker.category != effective_category:
                justified_transition = True
                transition_reason = f"Justified category transition from {target_blocker.category} to {effective_category}"

            # An exact identity match preserves the blocker's original authoritative boundary; the
            # observation may name it differently (a finding anchors to a file, a gap to a boundary).
            boundary = target_blocker.authoritative_boundary if matched_blocker_id and target_blocker is not None and target_blocker.authoritative_boundary else cand.authoritative_boundary
            aliases = publication_aliases
            if cand.gap_ref and cand.gap_ref.gap_id:
                aliases.append(BlockerAlias(alias_type="test_oracle_gap", alias_value=cand.gap_ref.gap_id))
            if target_blocker is not None:
                aliases = [alias for alias in aliases if not any(existing.alias_type == alias.alias_type and existing.alias_value == alias.alias_value for existing in target_blocker.aliases)]
            observation_evidence = json.dumps({"actual_behavior": cand.incorrect_behavior_or_invariant, "required_outcome": cand.required_outcome, "evidence": cand.evidence}, sort_keys=True) if canonical_reference else cand.evidence
            payload = BlockerAdmissionPayload(
                category=effective_category,
                qualified_requirements=qualified_requirements(cand.requirement_ids, issue_number),
                authoritative_boundary=boundary,
                incorrect_behavior_or_missing_invariant=cand.incorrect_behavior_or_invariant,
                required_correction_outcome=cand.required_outcome,
                evidence_needed=cand.required_outcome,
                original_objective_anchor=cand.original_objective_anchor,
                accepted_scope=(
                    target_blocker.accepted_scope
                    if canonical_reference and target_blocker is not None
                    else CorrectionScope(
                        description=cand.incorrect_behavior_or_invariant,
                        concern_ids=(cand.observation_identity,),
                    )
                ),
                aliases=tuple(aliases),
                evidence=observation_evidence,
                reviewed_head_sha=head_sha,
                reviewed_base_sha=base_sha,
                review_attempt_id=attempt_id,
                observation_identity=cand.observation_identity,
            )
            op_id = f"ordinary_reconcile_{observation_alias.alias_value}"
            try:
                effective_id, snapshot = ledger.reconcile_observation(
                    api_origin,
                    repo_name,
                    pr_number,
                    operation_id=op_id,
                    expected_ledger_revision=snapshot.ledger_revision,
                    candidate_payload=payload,
                    blocker_ids_considered=(effective_id,),
                    decision=ReconciliationDecision.ASSOCIATE,
                    associated_blocker_id=effective_id,
                    evidence=observation_evidence,
                    review_observation_identity=cand.observation_identity,
                    justified_category_transition=justified_transition,
                    category_transition_reason=transition_reason,
                )
            except AssociationAmbiguityError as exc:
                return FindingReconciliationResult(
                    snapshot=snapshot,
                    is_ambiguous=True,
                    ambiguity_reason=str(exc),
                )
        else:
            aliases_to_add: list[BlockerAlias] = [*split_aliases, *publication_aliases]
            if cand.gap_ref and cand.gap_ref.gap_id:
                aliases_to_add.append(BlockerAlias(alias_type="test_oracle_gap", alias_value=cand.gap_ref.gap_id))

            payload = BlockerAdmissionPayload(
                category=cand.category,
                qualified_requirements=qualified_requirements(cand.requirement_ids, issue_number),
                authoritative_boundary=cand.authoritative_boundary,
                incorrect_behavior_or_missing_invariant=cand.incorrect_behavior_or_invariant,
                required_correction_outcome=cand.required_outcome,
                evidence_needed=cand.required_outcome,
                original_objective_anchor=cand.original_objective_anchor,
                accepted_scope=CorrectionScope(
                    description=cand.incorrect_behavior_or_invariant,
                    concern_ids=(cand.observation_identity,),
                ),
                aliases=tuple(aliases_to_add),
                evidence=cand.evidence,
                reviewed_head_sha=head_sha,
                reviewed_base_sha=base_sha,
                review_attempt_id=attempt_id,
                observation_identity=cand.observation_identity,
            )
            op_id = f"ordinary_admit_{observation_alias.alias_value}"
            effective_id, snapshot = ledger.admit_blocker(
                api_origin,
                repo_name,
                pr_number,
                operation_id=op_id,
                expected_ledger_revision=snapshot.ledger_revision,
                payload=payload,
                review_observation_identity=cand.observation_identity,
            )
            if split_aliases:
                _record_split(pr_number, f"Retained ambiguous observation separately as {effective_id}; {reason}")

        blk = snapshot.get_blocker(effective_id)
        canonical_root = blk.get_canonical_root_comment_id() if blk else None

        if canonical_root is not None:
            already_rooted.append(effective_id)
        else:
            unrooted.append(effective_id)
            if cand.finding_ref:
                unrooted_findings.append(cand.finding_ref)
                unrooted_finding_blockers.append(effective_id)
            if cand.gap_ref:
                unrooted_gaps.append(cand.gap_ref)

        if cand.finding_ref:
            blocker_for_finding.append((finding_idx, effective_id))
            finding_idx += 1
        if cand.gap_ref:
            blocker_for_gap.append((cand.gap_ref.gap_id, effective_id))

    return FindingReconciliationResult(
        snapshot=snapshot,
        already_rooted_blocker_ids=tuple(dict.fromkeys(already_rooted)),
        unrooted_blocker_ids=tuple(dict.fromkeys(unrooted)),
        blocker_for_finding=tuple(blocker_for_finding),
        blocker_for_gap=tuple(blocker_for_gap),
        unrooted_findings=tuple(unrooted_findings),
        unrooted_finding_blockers=tuple(unrooted_finding_blockers),
        unrooted_gaps=tuple(unrooted_gaps),
        is_ambiguous=False,
    )


def _bootstrap_historical_roots(
    ledger: CanonicalPRBlockerLedger,
    api_origin: str,
    repo_name: str,
    pr_number: int,
    issue_number: int,
    head_sha: str,
    base_sha: str,
    corrections: Sequence[HistoricalCorrection],
    current_rev: int,
) -> int:
    """Bootstrap historical review roots into the canonical ledger.

    Per REQ-004:
    - Retain every imported root's complete concern ownership and provenance.
    - Select earliest authenticated equivalent root by numeric comment ID as canonical target.
    - Retain other equivalent roots as aliases without automatically claiming them fixed.
    - A compound root owning several corrections retains all of them.
    """
    if not corrections:
        return current_rev

    initial_snapshot = ledger.get_snapshot(api_origin, repo_name, pr_number, require_retained_state=True)
    initial_root_owners: dict[int, set[str]] = {}
    declared_root_owners: dict[int, set[str]] = {}
    for correction in corrections:
        initial_root_owners.setdefault(correction.comment_id, set()).update(blocker.blocker_id for blocker in initial_snapshot.get_blockers_for_alias("github_root_comment", str(correction.comment_id)))
        if correction.blocker_id:
            declared_root_owners.setdefault(correction.comment_id, set()).add(correction.blocker_id)

    groups: list[list[HistoricalCorrection]] = []
    for corr in corrections:
        placed = False
        for g in groups:
            rep = g[0]
            if rep.category != corr.category:
                continue
            cand_rep = ObservationCandidate(
                source_type="FINDING" if rep.category != "TEST_ORACLE" else "TEST_ORACLE_GAP",
                category=rep.category,
                requirement_ids=rep.requirement_ids,
                authoritative_boundary=rep.authoritative_boundary,
                incorrect_behavior_or_invariant=rep.incorrect_behavior_or_invariant,
                required_outcome=rep.required_outcome,
            )
            target = BlockerSnapshot(
                category=corr.category,
                qualified_requirements=tuple(QualifiedRequirement(issue_number=issue_number, requirement_id=r) for r in corr.requirement_ids),
                authoritative_boundary=corr.authoritative_boundary,
                incorrect_behavior_or_missing_invariant=corr.incorrect_behavior_or_invariant,
                required_correction_outcome=corr.required_outcome,
            )
            if scopes_describe_same_blocker(cand_rep, target):
                g.append(corr)
                placed = True
                break
        if not placed:
            groups.append([corr])

    for g in groups:
        sorted_by_id = sorted(g, key=lambda c: c.comment_id)
        earliest = sorted_by_id[0]

        snapshot = ledger.get_snapshot(api_origin, repo_name, pr_number, require_retained_state=True)
        cand_earliest = ObservationCandidate(
            source_type="FINDING" if earliest.category != "TEST_ORACLE" else "TEST_ORACLE_GAP",
            category=earliest.category,
            requirement_ids=earliest.requirement_ids,
            authoritative_boundary=earliest.authoritative_boundary,
            incorrect_behavior_or_invariant=earliest.incorrect_behavior_or_invariant,
            required_outcome=earliest.required_outcome,
        )
        split_aliases: list[BlockerAlias] = []
        conflicting = [c for c in sorted_by_id if c.blocker_identity_conflict]
        if conflicting:
            details = ", ".join(f"root {c.comment_id}: {list(c.blocker_identity_conflict)}" for c in conflicting)
            raise AssociationAmbiguityError(f"Conflicting blocker declarations in one historical finding section ({details})")

        # A retained root binding is authoritative on reobservation.  Explicit
        # identities are authoritative when recovering a producer's missing alias.
        root_matches: dict[str, BlockerSnapshot] = {}
        for corr in sorted_by_id:
            for blocker in snapshot.get_blockers_for_alias("github_root_comment", str(corr.comment_id)):
                root_matches[blocker.blocker_id] = blocker
        declared_ids = {c.blocker_id for c in sorted_by_id if c.blocker_id}
        if len(declared_ids) > 1:
            raise AssociationAmbiguityError(f"Equivalent historical roots declare conflicting blockers: {sorted(declared_ids)}")
        declared_id = next(iter(declared_ids), None)
        declared_blocker = snapshot.get_blocker(declared_id) if declared_id else None
        if declared_id and declared_blocker is None:
            raise AssociationAmbiguityError(f"Historical root declares unknown blocker {declared_id!r} in this PR namespace")
        if root_matches and declared_id and declared_id not in root_matches:
            original_owners = set().union(*(initial_root_owners.get(corr.comment_id, set()) for corr in sorted_by_id))
            complete_declarations = set().union(*(declared_root_owners.get(corr.comment_id, set()) for corr in sorted_by_id))
            if original_owners and not original_owners.issubset(complete_declarations):
                raise AssociationAmbiguityError(f"Historical root is already associated with {sorted(root_matches)} " f"and conflicts with {declared_id!r}")
        matching_blocker: Optional[BlockerSnapshot]
        if declared_blocker is not None:
            matching_blocker = declared_blocker
        elif len(root_matches) == 1:
            sole_root_match = next(iter(root_matches.values()))
            # A compound root may own independent implementation and oracle
            # corrections.  Root identity reuses an existing owner only within
            # the same category unless an explicit blocker declaration selects it.
            matching_blocker = sole_root_match if sole_root_match.category == earliest.category else None
        elif root_matches:
            retained_split = _retained_split(cand_earliest, tuple(root_matches.values()))
            scope_matches = [blocker for blocker in root_matches.values() if scopes_describe_same_blocker(cand_earliest, blocker)]
            if retained_split is not None:
                matching_blocker = retained_split
            elif len(scope_matches) == 1:
                matching_blocker = scope_matches[0]
            else:
                logger.bind(repository=repo_name, target=str(pr_number), phase="reconciliation-split").warning(f"Splitting historical root {earliest.comment_id} scope from retained owners {sorted(root_matches)}")
                matching_blocker = None
                split_aliases.append(_split_scope_alias(cand_earliest))
        else:
            matching_blocker = None

        if matching_blocker is None:
            aliases: list[BlockerAlias] = [BlockerAlias(alias_type="github_root_comment", alias_value=str(corr.comment_id)) for corr in sorted_by_id]
            aliases.extend(split_aliases)
            if earliest.gap_id:
                aliases.append(BlockerAlias(alias_type="test_oracle_gap", alias_value=earliest.gap_id))

            payload = BlockerAdmissionPayload(
                category=earliest.category,
                qualified_requirements=tuple(QualifiedRequirement(issue_number=issue_number, requirement_id=r) for r in earliest.requirement_ids),
                authoritative_boundary=earliest.authoritative_boundary,
                incorrect_behavior_or_missing_invariant=earliest.incorrect_behavior_or_invariant,
                required_correction_outcome=earliest.required_outcome,
                evidence_needed=earliest.required_outcome,
                accepted_scope=CorrectionScope(
                    description=earliest.incorrect_behavior_or_invariant,
                    concern_ids=(f"hist_{earliest.comment_id}_{earliest.category.lower()}",),
                ),
                aliases=tuple(aliases),
                reviewed_head_sha=earliest.commit_id or head_sha,
                reviewed_base_sha=base_sha,
                observation_identity=f"import_{earliest.comment_id}_{earliest.category.lower()}",
            )
            op_id = f"import_{earliest.comment_id}_{earliest.category.lower()}_{uuid.uuid4().hex[:6]}"
            imported_id, snapshot = ledger.admit_blocker(
                api_origin,
                repo_name,
                pr_number,
                operation_id=op_id,
                expected_ledger_revision=snapshot.ledger_revision,
                payload=payload,
                review_observation_identity=f"import_{earliest.comment_id}",
            )
            if split_aliases:
                _record_split(pr_number, f"Retained historical root {earliest.comment_id} scope separately as {imported_id}; existing owners: {sorted(root_matches)}")
            current_rev = snapshot.ledger_revision
        else:
            for corr in sorted_by_id:
                has_alias = any(a.alias_type == "github_root_comment" and a.alias_value == str(corr.comment_id) for a in matching_blocker.aliases)
                if not has_alias:
                    op_id = f"alias_{matching_blocker.blocker_id}_{corr.comment_id}"
                    snapshot = ledger.add_alias(
                        api_origin,
                        repo_name,
                        pr_number,
                        operation_id=op_id,
                        expected_ledger_revision=snapshot.ledger_revision,
                        blocker_id=matching_blocker.blocker_id,
                        alias_type="github_root_comment",
                        alias_value=str(corr.comment_id),
                    )
                    current_rev = snapshot.ledger_revision

    return current_rev
