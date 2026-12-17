"""Private producer evidence for future ordinary repairs; never send authority."""

import hashlib
import json
from dataclasses import asdict, dataclass, replace

from .bounded_repair_bundle import RepairHandoffBundle
from .canonical_pr_blocker_ledger import BlockerLedgerSnapshot, CanonicalPRBlockerLedger, PublicationIntentSnapshot, PublicationSourceProvenance
from .pr_blocker_closure import _BLOCKER_ID_RE
from .pr_repair import ExistingPrRepairTarget
from .util.gh_cache import ReviewThread, ReviewThreadComment


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def target_revision(metadata: dict) -> str:
    """Bind only native target identity, never mutable public descriptive prose."""
    if not isinstance(metadata, dict):
        metadata = {}
    sides: dict[str, dict[str, str]] = {}
    for side in ("head", "base"):
        data = metadata.get(side)
        data = data if isinstance(data, dict) else {}
        repository = data.get("repo")
        repository = repository if isinstance(repository, dict) else {}
        values = {"ref": data.get("ref"), "sha": data.get("sha"), "repository": repository.get("full_name")}
        sides[side] = {field: value if isinstance(value, str) else "" for field, value in values.items()}
    state = metadata.get("state")
    return json.dumps({"state": state if isinstance(state, str) else "", **sides}, sort_keys=True)


@dataclass(frozen=True)
class OrdinaryRepairMember:
    logical_identity: str = ""
    thread_id: str = ""
    root_id: int = 0
    source_id: int = 0
    author_id: int = 0
    created_at: str = ""
    updated_at: str = ""
    body_sha256: str = ""
    root_sha256: str = ""
    publication_id: str = ""
    publication_revision: str = ""
    blocker_id: str = ""
    obligation_revision: str = ""
    requirements: tuple[str, ...] = ()
    concern_ids: tuple[str, ...] = ()
    canonical_revision: int = 0
    publication_source: PublicationSourceProvenance | None = None

    def __post_init__(self):
        object.__setattr__(self, "requirements", tuple(self.requirements))
        object.__setattr__(self, "concern_ids", tuple(self.concern_ids))
        if isinstance(self.publication_source, dict):
            object.__setattr__(self, "publication_source", PublicationSourceProvenance(**self.publication_source))


@dataclass(frozen=True)
class OrdinaryRepairRequest:
    version: int = 1
    repository: str = ""
    pr_number: int = 0
    head_sha: str = ""
    head_ref: str = ""
    base_ref: str = ""
    target_revision: str = ""
    task_id: str = ""
    issue_number: int = 0
    owner_incarnation: str = ""
    launch_identity: str = ""
    request_sha256: str = ""
    members: tuple[OrdinaryRepairMember, ...] = ()
    bundle_id: str = ""
    ledger_revision: int = 0
    scope_disposition: str = "incomplete"
    reasons: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "members", tuple(OrdinaryRepairMember(**member) if isinstance(member, dict) else member for member in self.members))
        object.__setattr__(self, "reasons", tuple(self.reasons))

    def matches_envelope(self, target, message, identities, task_id) -> bool:
        """Mandatory local envelope integrity; no optional trust lookup here."""
        if target is None or type(self.version) is not int or self.version != 1 or (self.repository, self.pr_number, self.head_sha, self.head_ref, self.base_ref) != (target.repo_name, target.pr_number, target.head_sha, target.head_branch, target.base_branch):
            return False
        if self.task_id != task_id or self.request_sha256 != digest(message) or tuple(member.logical_identity for member in self.members) != tuple(sorted(identities)) or len(set(identities)) != len(identities):
            return False
        return True

    def downgrade(self, reason: str) -> "OrdinaryRepairRequest":
        return replace(self, scope_disposition="incomplete", reasons=tuple(sorted(set(self.reasons) | {reason})))

    def refresh_capture(self, github, work_identity) -> "OrdinaryRepairRequest":
        """Optional complete-source claim under the existing owner lock.

        Every failure downgrades evidence, never the existing send decision.
        Bare ordinary and unbounded requests perform no additional native read.
        """
        if self.scope_disposition != "complete":
            return self
        try:
            metadata = github.get_pull_request_metadata_strict(self.repository, self.pr_number)
            if target_revision(metadata) != self.target_revision or metadata.get("state") != "open":
                return self.downgrade("changed_native_target")
            from .strong_correction_scope import owner_binding

            _slots, owner, incarnation, run = owner_binding(self.repository, self.pr_number)
            target_binding = json.loads(self.target_revision)
            if (
                work_identity is None
                or (work_identity.issue_number, work_identity.incarnation, work_identity.task_id) != (self.issue_number, self.owner_incarnation, self.task_id)
                or (owner.number, incarnation, run.task_id, run.launch_identity) != (self.issue_number, self.owner_incarnation, self.task_id, self.launch_identity)
                or (run.publication_head_repository, run.publication_head_ref, run.base_branch or "main") != (target_binding["head"]["repository"], self.head_ref, self.base_ref)
            ):
                return self.downgrade("changed_owner_generation")
            ledger = CanonicalPRBlockerLedger()
            publications = ledger.get_confirmed_publication_sources("https://api.github.com", self.repository, self.pr_number, [member.source_id for member in self.members])
            snapshot = ledger.get_snapshot("https://api.github.com", self.repository, self.pr_number, require_retained_state=True)
            reviews = {}
            threads = github.get_pr_review_threads_strict(self.repository, self.pr_number)
            for member in self.members:
                expected_identity = f"{self.repository}#{self.pr_number}:codex-cloud:{self.task_id}:" + digest(f"comment:{member.source_id}")
                if member.logical_identity != expected_identity:
                    return self.downgrade("mismatched_native_membership")
                owners = snapshot.get_blockers_for_alias("github_root_comment", str(member.source_id))
                if len(owners) != 1 or (owners[0].blocker_id, owners[0].last_updated_revision) != (member.blocker_id, member.canonical_revision):
                    return self.downgrade("changed_canonical_owner")
                retained = [publication for publication in publications if publication.intent_id == member.publication_id and publication.payload_hash == member.publication_revision and publication.source_provenance == member.publication_source]
                source = member.publication_source
                if len(retained) != 1 or source is None:
                    return self.downgrade("changed_publication_source")
                if source.review_id not in reviews:
                    reviews[source.review_id] = github.get_pr_review_strict(self.repository, self.pr_number, source.review_id)
                if source.native_review_revision(reviews[source.review_id]) != source.review_revision:
                    return self.downgrade("changed_native_review")
                matches = [(thread, comment) for thread in threads for comment in thread.comments if thread.id == member.thread_id and comment.database_id == member.source_id]
                if (
                    len(matches) != 1
                    or any(flag is not False for flag in (matches[0][0].comments_truncated, matches[0][0].is_resolved, matches[0][0].is_outdated))
                    or (matches[0][1].author_login, matches[0][1].author_type) != (source.publisher_login, "Bot")
                    or _native_member(*matches[0], member.logical_identity) != _native_member_from_record(member)
                ):
                    return self.downgrade("changed_native_source")
        except Exception:
            return self.downgrade("fresh_provenance_unavailable")
        return self


def _native_member(thread, comment, identity):
    return OrdinaryRepairMember(identity, thread.id, thread.comments[0].database_id or 0, comment.database_id or 0, comment.author_id or 0, comment.created_at, comment.updated_at, digest(comment.body), digest(thread.comments[0].body))


def _native_member_from_record(member):
    return OrdinaryRepairMember(member.logical_identity, member.thread_id, member.root_id, member.source_id, member.author_id, member.created_at, member.updated_at, member.body_sha256, member.root_sha256)


def capture_ordinary_request(
    repository: str, target: ExistingPrRepairTarget, pending: list[tuple[ReviewThread, ReviewThreadComment, str]], message: str, bundle: RepairHandoffBundle | None, ledger: CanonicalPRBlockerLedger, metadata: dict, task_id: str, snapshot: BlockerLedgerSnapshot | None = None
) -> OrdinaryRepairRequest:
    """Retain exact canonical references only for fully covered rendered requests."""
    reasons: set[str] = set()
    issue_number, incarnation, launch = 0, "", ""
    owner_head_repository, owner_head_ref, owner_base_ref = "", "", ""
    try:
        from .strong_correction_scope import owner_binding

        _slots, owner, incarnation, run = owner_binding(repository, target.pr_number)
        if run.task_id != task_id:
            raise ValueError("Producer task does not match current owner")
        issue_number, launch = owner.number, run.launch_identity
        owner_head_repository, owner_head_ref, owner_base_ref = run.publication_head_repository, run.publication_head_ref, run.base_branch or "main"
    except Exception:
        incarnation = ""
        reasons.add("missing_owner_generation")
    members = []
    publications: tuple[PublicationIntentSnapshot, ...] = ()
    revision = target_revision(metadata)
    native_target = json.loads(revision)
    if any(not native_target[side][field] for side in ("head", "base") for field in ("ref", "sha", "repository")):
        reasons.add("incomplete_target")
    if native_target["state"] != "open" or (native_target["head"]["sha"], native_target["head"]["ref"], native_target["base"]["ref"]) != (target.head_sha, target.head_branch, target.base_branch):
        reasons.add("unverified_target")
    if native_target["base"]["repository"] != repository or (native_target["head"]["repository"], target.head_branch, target.base_branch) != (owner_head_repository, owner_head_ref, owner_base_ref):
        reasons.add("unverified_owner_subject")
    external = any(not comment.body.startswith(("### Auto-Coder adversarial finding", "### Auto-Coder material test-oracle gap")) for _thread, comment, _identity in pending)
    if external:
        reasons.add("unbounded_external_prose")
    try:
        # Existing ingress owns the canonical snapshot. Raw external prose and
        # deficient targets cannot acquire complete provenance, so do not poll.
        if bundle and snapshot and not reasons:
            publications = ledger.get_confirmed_publication_sources("https://api.github.com", repository, target.pr_number, [comment.database_id or 0 for _thread, comment, _identity in pending])
    except Exception:
        reasons.add("missing_canonical_provenance")
    covered = set()
    for thread, comment, identity in sorted(pending, key=lambda item: item[2]):
        member = _native_member(thread, comment, identity)
        if not member.source_id or not member.author_id or not member.created_at or not member.updated_at or any(flag is not False for flag in (thread.comments_truncated, thread.is_outdated, thread.is_resolved)) or comment.author_type != "Bot":
            reasons.add("incomplete_native_source")
        # This is the renderer's structural distinction, not text classification.
        if not comment.body.startswith(("### Auto-Coder adversarial finding", "### Auto-Coder material test-oracle gap")):
            reasons.add("unbounded_external_prose")
        owners = snapshot.get_blockers_for_alias("github_root_comment", str(member.source_id)) if snapshot else ()
        marker = _BLOCKER_ID_RE.search(comment.body)
        if len(owners) != 1 or marker is None or (marker.group(1) or marker.group(2)) != owners[0].blocker_id or member.root_id != member.source_id:
            reasons.add("mismatched_canonical_membership")
        supported = []
        for publication in publications:
            if publication.status != "CONFIRMED" or len(owners) != 1 or (owners[0].blocker_id, member.source_id) not in publication.confirmed_roots or (publication.destination_repo, publication.destination_pr) != (repository, target.pr_number):
                continue
            source = publication.source_provenance
            if (
                source is None
                or source.version != 1
                or not source.review_revision
                or not source.publisher_app_id
                or not source.roots
                or publication.accepted_review_id != source.review_id
                or (publication.reviewed_head_sha, publication.reviewed_base_sha) != (target.head_sha, native_target["base"]["sha"])
                or (source.head_sha, source.base_sha) != (publication.reviewed_head_sha, publication.reviewed_base_sha)
                or (member.author_id, comment.author_login) != (source.author_id, source.publisher_login)
            ):
                continue
            roots = [root for root in source.roots if root.comment_id == member.source_id and root.blocker_id == owners[0].blocker_id]
            if len(roots) == 1 and (roots[0].author_id, roots[0].created_at, roots[0].updated_at, roots[0].body_sha256) == (member.author_id, member.created_at, member.updated_at, member.body_sha256):
                supported.append(publication)
        blocker = next((item for item in bundle.blockers if len(owners) == 1 and item.blocker_id == owners[0].blocker_id), None) if bundle else None
        if len(supported) != 1 or blocker is None or not blocker.qualified_requirements or not blocker.requirement_texts or not blocker.required_corrective_outcome:
            reasons.add("missing_exact_canonical_member")
        else:
            publication = supported[0]
            member = replace(
                member,
                publication_id=publication.intent_id,
                publication_revision=publication.payload_hash,
                blocker_id=blocker.blocker_id,
                obligation_revision=digest(json.dumps(asdict(blocker), sort_keys=True)),
                requirements=tuple(f"#{item.issue_number}/{item.requirement_id}" for item in blocker.qualified_requirements),
                concern_ids=blocker.owned_concern_ids,
                canonical_revision=owners[0].last_updated_revision,
                publication_source=publication.source_provenance,
            )
            covered.add(blocker.blocker_id)
        members.append(member)
    if not bundle or covered != {item.blocker_id for item in bundle.blockers}:
        reasons.add("incomplete_bundle_membership")
    return OrdinaryRepairRequest(
        repository=repository,
        pr_number=target.pr_number,
        head_sha=target.head_sha,
        head_ref=target.head_branch,
        base_ref=target.base_branch,
        target_revision=revision,
        task_id=task_id,
        issue_number=issue_number,
        owner_incarnation=incarnation,
        launch_identity=launch,
        request_sha256=digest(message),
        members=tuple(members),
        bundle_id=bundle.bundle_id if bundle else "",
        ledger_revision=snapshot.ledger_revision if snapshot else 0,
        scope_disposition="complete" if not reasons else "unbounded" if "unbounded_external_prose" in reasons else "incomplete",
        reasons=tuple(sorted(reasons)),
    )


@dataclass(frozen=True)
class OrdinaryRepairEvidence:
    """Append captured producer data to the existing native physical reservation."""

    request: OrdinaryRepairRequest
    wire_sha256: str = ""
    owner_incarnation: str = ""
    operation_id: str = ""
    source_request_id: str = ""
    causal_baseline: str = ""

    def __post_init__(self):
        if isinstance(self.request, dict):
            object.__setattr__(self, "request", OrdinaryRepairRequest(**self.request))
