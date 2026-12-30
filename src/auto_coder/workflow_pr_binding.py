"""Durable controller authority for workflow pull-request roles.

The visible contents of a pull request are deliberately not an authority for
its workflow role.  This ledger reserves every participating Issue before a
publication effect and retains replaced records for reconciliation/audit.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Iterator, Optional

from .runtime_locks import ensure_lock_directory, lock_path


class WorkflowPrPurpose(str, Enum):
    SPECIFICATION = "specification"
    IMPLEMENTATION = "implementation"
    CANCELLATION_CLEANUP = "cancellation_cleanup"


class WorkflowBindingDisposition(str, Enum):
    RESERVED = "reserved"
    CONFIRMED = "confirmed"
    CONFLICT = "conflict"
    UNAVAILABLE = "unavailable"
    NOT_FOUND = "not_found"


@dataclass(frozen=True)
class WorkflowPrMemberIdentity:
    """Authoritative implementation work identity selected for a grouped PR."""

    implementation_repository: str
    issue_number: int
    family_issue: Optional[int]


@dataclass(frozen=True)
class WorkflowPrBinding:
    binding_id: str
    repository: str
    target_branch: str
    head_repository: str
    head_ref: str
    purpose: str
    members: tuple[int, ...]
    publication_attempt: str
    state: str
    pr_number: Optional[int]
    successor_of: Optional[str]
    revision: int
    implementation_repository: str = ""
    specification_repository: str = ""
    specification_branch: str = ""
    family_issue: Optional[int] = None
    member_family_issues: tuple[tuple[int, int], ...] = ()
    explicit_destination: bool = False
    implementation_adoption: str = ""

    @property
    def closing_members(self) -> tuple[int, ...]:
        """Only an implementation PR may request closure, for its sole owner."""
        return self.members if self.purpose == WorkflowPrPurpose.IMPLEMENTATION.value else ()


@dataclass(frozen=True)
class WorkflowBindingResult:
    disposition: WorkflowBindingDisposition
    binding: Optional[WorkflowPrBinding] = None
    diagnostic: str = ""
    # Invocation-local evidence, never persisted or inferred from a reserved state.
    newly_reserved: bool = field(default=False, compare=False)


class WorkflowPrBindingRepository:
    """Atomic repository-scoped role ledger and publication reservation store."""

    def __init__(
        self,
        repository: str,
        storage_path: Optional[Path] = None,
        member_claims_path: Optional[Path] = None,
    ):
        if not repository:
            raise ValueError("repository is required")
        self.repository = repository
        self.path = storage_path or Path.home() / ".auto-coder" / repository / "workflow_pr_bindings.json"
        self.lock_path = lock_path(repository, self.path, "workflow-pr-bindings")
        self.member_claims_path = member_claims_path or (self.path.parent / "workflow_pr_member_claims.json" if storage_path is not None else Path.home() / ".auto-coder" / "workflow_pr_member_claims.json")
        self.member_claims_lock_path = lock_path(
            "workflow-pr-member-claims",
            self.member_claims_path,
            "workflow-pr-member-claims",
        )
        self._lock = threading.Lock()

    def _read(self) -> dict[str, object]:
        if not self.path.exists():
            return {"revision": 0, "bindings": {}}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("revision"), int) or not isinstance(value.get("bindings"), dict):
            raise ValueError("invalid workflow PR binding ledger")
        return value

    @staticmethod
    def _binding(raw: object) -> WorkflowPrBinding:
        if not isinstance(raw, dict):
            raise ValueError("invalid workflow PR binding")
        return WorkflowPrBinding(
            **{
                **raw,
                "members": tuple(raw.get("members", ())),
                "member_family_issues": tuple(tuple(pair) for pair in raw.get("member_family_issues", ())),
            }
        )

    def _write(self, value: dict[str, object]) -> None:
        temporary = self.path.with_suffix(f".json.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(temporary, "x", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)
        directory_fd = os.open(str(self.path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def _mutate(self, operation):  # type annotation would obscure the small transactional boundary
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            ensure_lock_directory(self.lock_path)
            with open(self.lock_path, "a+", encoding="utf-8") as locked:
                fcntl.flock(locked.fileno(), fcntl.LOCK_EX)
                value = self._read()
                result, changed = operation(value)
                if changed:
                    self._write(value)
                return result

    def _read_member_claims(self) -> dict[str, object]:
        if not self.member_claims_path.exists():
            return {"claims": {}}
        value = json.loads(self.member_claims_path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("claims"), dict):
            raise ValueError("invalid workflow PR member claim ledger")
        return value

    def _write_member_claims(self, value: dict[str, object]) -> None:
        self.member_claims_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.member_claims_path.with_suffix(f".json.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(temporary, "x", encoding="utf-8") as stream:
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.member_claims_path)
        directory_fd = os.open(str(self.member_claims_path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _member_claim_key(
        implementation_repository: str,
        purpose: WorkflowPrPurpose,
        member: int,
    ) -> str:
        return json.dumps(
            [implementation_repository, purpose.value, member],
            separators=(",", ":"),
        )

    @contextmanager
    def _member_claim_lock(self) -> Iterator[None]:
        """Serialize work ownership across every PR-repository ledger."""
        self.member_claims_path.parent.mkdir(parents=True, exist_ok=True)
        ensure_lock_directory(self.member_claims_lock_path)
        with open(self.member_claims_lock_path, "a+", encoding="utf-8") as locked:
            fcntl.flock(locked.fileno(), fcntl.LOCK_EX)
            yield

    def _with_member_claim_lock(self, operation):
        with self._member_claim_lock():
            return operation(self._read_member_claims())

    def reserve_grouped_specification(
        self,
        *,
        target_branch: str,
        head_repository: str,
        head_ref: str,
        selected_members: tuple[WorkflowPrMemberIdentity, ...],
        publication_attempt: str,
        specification_repository: str,
        specification_branch: str,
        successor_of: Optional[str] = None,
        preview: bool = False,
        binding_id: Optional[str] = None,
    ) -> WorkflowBindingResult:
        """Register a group from authoritative, qualified work identities.

        Selection code must retain each Issue's tracking-family attribution.
        Deriving the flattened member set here prevents a caller from pairing an
        arbitrary Issue list with unrelated family evidence before publication.
        """
        if len(selected_members) < 2:
            return WorkflowBindingResult(
                WorkflowBindingDisposition.CONFLICT,
                diagnostic="grouped specification publication requires at least two selected work identities",
            )
        repositories = {member.implementation_repository for member in selected_members}
        issues = [member.issue_number for member in selected_members]
        families = {member.family_issue for member in selected_members}
        invalid_identity = any(not member.implementation_repository or isinstance(member.issue_number, bool) or member.issue_number <= 0 or member.family_issue is None or isinstance(member.family_issue, bool) or member.family_issue <= 0 for member in selected_members)
        if invalid_identity or len(repositories) != 1 or len(set(issues)) != len(issues) or len(families) != 1:
            return WorkflowBindingResult(
                WorkflowBindingDisposition.CONFLICT,
                diagnostic="every selected work identity must belong to one attributable implementation repository and tracking family",
            )
        implementation_repository = next(iter(repositories))
        family_issue = next(iter(families))
        assert family_issue is not None
        return self.reserve(
            target_branch=target_branch,
            head_repository=head_repository,
            head_ref=head_ref,
            purpose=WorkflowPrPurpose.SPECIFICATION,
            members=tuple(issues),
            publication_attempt=publication_attempt,
            successor_of=successor_of,
            implementation_repository=implementation_repository,
            specification_repository=specification_repository,
            specification_branch=specification_branch,
            family_issue=family_issue,
            member_family_issues=tuple((member.issue_number, family_issue) for member in selected_members),
            preview=preview,
            binding_id=binding_id,
        )

    def reserve(
        self,
        *,
        target_branch: str,
        head_repository: str,
        head_ref: str,
        purpose: WorkflowPrPurpose,
        members: tuple[int, ...],
        publication_attempt: str,
        successor_of: Optional[str] = None,
        implementation_repository: Optional[str] = None,
        specification_repository: Optional[str] = None,
        specification_branch: Optional[str] = None,
        family_issue: Optional[int] = None,
        member_family_issues: tuple[tuple[int, int], ...] = (),
        preview: bool = False,
        binding_id: Optional[str] = None,
    ) -> WorkflowBindingResult:
        """Reserve all member/purpose keys before attempting GitHub publication."""
        normalized = tuple(sorted(set(members)))
        implementation_repository = implementation_repository or (self.repository if purpose is WorkflowPrPurpose.IMPLEMENTATION else "")
        if not target_branch or not head_repository or not head_ref or not publication_attempt or not normalized or any(isinstance(member, bool) or member <= 0 for member in normalized):
            raise ValueError("complete publication identity and positive members are required")
        if purpose in {WorkflowPrPurpose.IMPLEMENTATION, WorkflowPrPurpose.CANCELLATION_CLEANUP} and len(normalized) != 1:
            raise ValueError("an implementation or cleanup PR must have exactly one owning Issue")
        if not implementation_repository:
            raise ValueError("implementation repository is required")
        if not specification_repository or not specification_branch:
            raise ValueError("specification repository pair is required")
        if specification_repository == implementation_repository:
            raise ValueError("specification repository must be distinct")
        explicit_destination = False
        if purpose is WorkflowPrPurpose.IMPLEMENTATION:
            from .issue_destination import retained_destination

            destination = retained_destination(self.repository, normalized[0])
            if destination and destination.explicit:
                if destination.branch != target_branch:
                    raise ValueError("The product role contradicts the bound Issue destination")
                explicit_destination = True
            if self.repository != implementation_repository:
                raise ValueError("implementation PR must target the implementation repository")
        else:
            if (self.repository, target_branch) != (specification_repository, specification_branch):
                raise ValueError("specification and cleanup PRs must target the specification pair")
        normalized_family_evidence = tuple(sorted(set(member_family_issues)))
        if purpose is WorkflowPrPurpose.SPECIFICATION and len(normalized) > 1:
            if family_issue is None or isinstance(family_issue, bool) or family_issue <= 0:
                raise ValueError("grouped specification members require one tracking family")
            if len(normalized_family_evidence) != len(normalized) or tuple(member for member, _family in normalized_family_evidence) != normalized or any(family != family_issue for _member, family in normalized_family_evidence):
                raise ValueError("every grouped specification member must have authoritative evidence for the tracking family")
        elif family_issue is not None:
            raise ValueError("a tracking family is valid only for grouped specification members")
        elif normalized_family_evidence:
            raise ValueError("member family evidence is valid only for grouped specification members")

        def reserve_with_claims(claim_ledger):
            claims = claim_ledger["claims"]
            assert isinstance(claims, dict)

            def operation(value):
                records = value["bindings"]
                assert isinstance(records, dict)
                existing_attempt = [self._binding(raw) for raw in records.values() if self._binding(raw).publication_attempt == publication_attempt]
                pair = (implementation_repository, specification_repository or "", specification_branch or "", family_issue, normalized_family_evidence)
                identity = (self.repository, target_branch, head_repository, head_ref, purpose.value, normalized, pair)
                if existing_attempt:
                    current = existing_attempt[0]
                    current_pair = (
                        current.implementation_repository,
                        current.specification_repository,
                        current.specification_branch,
                        current.family_issue,
                        current.member_family_issues,
                    )
                    current_identity = (current.repository, current.target_branch, current.head_repository, current.head_ref, current.purpose, current.members, current_pair)
                    if current.explicit_destination and not explicit_destination:
                        return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, current, "Missing bound Issue destination"), False
                    if current_identity == identity and current.state in {"reserved", "confirmed"} and binding_id in (None, current.binding_id):
                        return WorkflowBindingResult(WorkflowBindingDisposition(current.state), current), False
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "publication attempt already identifies a different workflow PR"), False
                bindings = [self._binding(raw) for raw in records.values()]
                predecessor = next((item for item in bindings if item.binding_id == successor_of), None) if successor_of else None
                if successor_of and (predecessor is None or predecessor.state not in {"withdrawn", "superseded"}):
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, predecessor, "successor requires an authoritatively retired binding"), False
                for current in bindings:
                    if current.state in {"reserved", "confirmed"} and current.purpose == purpose.value and current.implementation_repository == implementation_repository and set(current.members).intersection(normalized):
                        return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "an active binding already owns a selected Issue and purpose"), False
                member_claims = tuple(
                    claim
                    for member in normalized
                    if (
                        claim := claims.get(
                            self._member_claim_key(
                                implementation_repository,
                                purpose,
                                member,
                            )
                        )
                    )
                )
                conflicting_claim = next(
                    (claim for claim in member_claims if not (isinstance(claim, dict) and claim.get("repository") == self.repository and claim.get("publication_attempt") == publication_attempt and claim.get("binding_id") not in records)),
                    None,
                )
                if conflicting_claim is not None:
                    return (
                        WorkflowBindingResult(
                            WorkflowBindingDisposition.CONFLICT,
                            diagnostic=("an active binding in another PR repository already " "owns a selected Issue and purpose"),
                        ),
                        False,
                    )
                # Resume a crash between writing member claims and writing the role.
                # Only this exact repository and publication attempt can own these claims.
                orphan_ids = {claim["binding_id"] for claim in member_claims}
                if len(orphan_ids) > 1 or (binding_id and orphan_ids and binding_id not in orphan_ids):
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="member claims contradict the prepared binding"), False
                prepared_claim = any(claim.get("prepared") for claim in member_claims)
                if preview or binding_id or prepared_claim:
                    existing_keys = {key for key, claim in claims.items() if isinstance(claim, dict) and (claim.get("repository"), claim.get("publication_attempt")) == (self.repository, publication_attempt)}
                    requested_keys = {self._member_claim_key(implementation_repository, purpose, n) for n in normalized}
                    if existing_keys and existing_keys != requested_keys:
                        return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="publication attempt has claims for different work"), False
                retained_id = next(iter(orphan_ids), None) if preview or prepared_claim else None
                allocated_id = binding_id or retained_id or uuid.uuid4().hex
                if allocated_id in records:
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="binding ID already belongs to another publication"), False
                revision = int(value["revision"]) + 1
                binding = WorkflowPrBinding(
                    allocated_id,
                    self.repository,
                    target_branch,
                    head_repository,
                    head_ref,
                    purpose.value,
                    normalized,
                    publication_attempt,
                    "reserved",
                    None,
                    successor_of,
                    revision,
                    implementation_repository,
                    specification_repository or "",
                    specification_branch or "",
                    family_issue,
                    normalized_family_evidence,
                    explicit_destination,
                )
                if preview:
                    return WorkflowBindingResult(WorkflowBindingDisposition.RESERVED, binding), False
                for member in normalized:
                    claims[
                        self._member_claim_key(
                            implementation_repository,
                            purpose,
                            member,
                        )
                    ] = {
                        "binding_id": binding.binding_id,
                        "repository": self.repository,
                        "publication_attempt": publication_attempt,
                        **({"prepared": True} if binding_id or prepared_claim else {}),
                    }
                # Persist the authority first: a crash may conservatively retain
                # a claim, but can never expose duplicate active ownership.
                self._write_member_claims(claim_ledger)
                records[binding.binding_id] = asdict(binding)
                value["revision"] = revision
                return WorkflowBindingResult(WorkflowBindingDisposition.RESERVED, binding, newly_reserved=not member_claims), True

            return self._mutate(operation)

        try:
            return self._with_member_claim_lock(reserve_with_claims)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic=f"binding reservation failed: {type(exc).__name__}")

    def confirm(self, binding_id: str, pr_number: int, *, repository: str, target_branch: str, head_repository: str, head_ref: str, implementation_adoption: str = "") -> WorkflowBindingResult:
        """Attach a reservation to a positively identified GitHub PR."""
        if isinstance(pr_number, bool) or pr_number <= 0:
            raise ValueError("positive PR number is required")

        def operation(value):
            records = value["bindings"]
            assert isinstance(records, dict)
            raw = records.get(binding_id)
            if raw is None:
                return WorkflowBindingResult(WorkflowBindingDisposition.NOT_FOUND, diagnostic="binding reservation does not exist"), False
            current = self._binding(raw)
            if current.explicit_destination:
                from .issue_destination import retained_destination

                retained_destination(repository, current.members[0], role=current)
            evidence = (repository, target_branch, head_repository, head_ref)
            expected = (current.repository, current.target_branch, current.head_repository, current.head_ref)
            if evidence != expected:
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "GitHub PR identity contradicts the publication reservation"), False
            for other_raw in records.values():
                other = self._binding(other_raw)
                if other.binding_id != binding_id and other.state == "confirmed" and other.pr_number == pr_number:
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "PR already has a different managed binding"), False
            if implementation_adoption and (current.purpose != WorkflowPrPurpose.IMPLEMENTATION.value or current.implementation_adoption not in ("", implementation_adoption)):
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "Conflicting implementation adoption"), False
            # Never backfill a historical role from a later observation.
            if current.state == "confirmed":
                disposition = WorkflowBindingDisposition.CONFIRMED if current.pr_number == pr_number else WorkflowBindingDisposition.CONFLICT
                return WorkflowBindingResult(disposition, current, "" if disposition is WorkflowBindingDisposition.CONFIRMED else "binding already names a different PR"), False
            if current.state != "reserved":
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "retired binding cannot be reactivated"), False
            revision = int(value["revision"]) + 1
            confirmed = WorkflowPrBinding(**{**asdict(current), "members": current.members, "state": "confirmed", "pr_number": pr_number, "revision": revision, "implementation_adoption": implementation_adoption})
            records[binding_id] = asdict(confirmed)
            value["revision"] = revision
            return WorkflowBindingResult(WorkflowBindingDisposition.CONFIRMED, confirmed), True

        try:
            return self._mutate(operation)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic=f"binding confirmation failed: {type(exc).__name__}")

    def get_by_pr(self, pr_number: int) -> WorkflowBindingResult:
        try:
            raw_bindings = self._read()["bindings"]
            if not isinstance(raw_bindings, dict):
                raise ValueError("invalid workflow PR bindings")
            matches = [self._binding(raw) for raw in raw_bindings.values() if self._binding(raw).pr_number == pr_number]
            if len(matches) > 1:
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="PR has conflicting managed bindings")
            if not matches:
                return WorkflowBindingResult(WorkflowBindingDisposition.NOT_FOUND)
            binding = matches[0]
            return WorkflowBindingResult(WorkflowBindingDisposition.CONFIRMED if binding.state == "confirmed" else WorkflowBindingDisposition.CONFLICT, binding)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic=f"binding lookup failed: {type(exc).__name__}")

    def active_registered_planning_prs(self, implementation_repository: str) -> tuple[WorkflowPrBinding, ...]:
        """Enumerate only confirmed planning/cleanup PRs owned by a controller."""
        raw_bindings = self._read()["bindings"]
        if not isinstance(raw_bindings, dict):
            raise ValueError("invalid workflow PR bindings")
        bindings = (self._binding(raw) for raw in raw_bindings.values())
        return tuple(
            sorted(
                (
                    binding
                    for binding in bindings
                    if binding.state == "confirmed"
                    and binding.pr_number is not None
                    and binding.implementation_repository.casefold() == implementation_repository.casefold()
                    and binding.purpose
                    in {
                        WorkflowPrPurpose.SPECIFICATION.value,
                        WorkflowPrPurpose.CANCELLATION_CLEANUP.value,
                    }
                ),
                key=lambda binding: (binding.repository.casefold(), binding.pr_number or 0, binding.binding_id),
            )
        )

    def implementation_history(self, issue: int) -> tuple[WorkflowPrBinding, ...]:
        """Return published product roles for this work, including historical retired PRs."""
        rows = self._read()["bindings"]
        if not isinstance(rows, dict):
            raise ValueError("Invalid workflow PR bindings")
        return tuple(
            sorted(
                (binding for raw in rows.values() if (binding := self._binding(raw)).pr_number is not None and binding.purpose == WorkflowPrPurpose.IMPLEMENTATION.value and binding.members == (issue,)),
                key=lambda role: (role.pr_number or 0, role.binding_id),
            )
        )

    def registered_product_prs(self) -> tuple[WorkflowPrBinding, ...]:
        """Include managed product PRs which closed while their controller was offline."""
        rows = self._read()["bindings"]
        if not isinstance(rows, dict):
            raise ValueError("Invalid workflow PR bindings")
        return tuple(b for raw in rows.values() if (b := self._binding(raw)).state == "confirmed" and b.pr_number is not None and b.purpose == WorkflowPrPurpose.IMPLEMENTATION.value)

    def pending_implementation_bindings(self) -> tuple[WorkflowPrBinding, ...]:
        return tuple(b for b in self.pending_publication_bindings() if b.purpose == WorkflowPrPurpose.IMPLEMENTATION.value)

    def pending_publication_bindings(self) -> tuple[WorkflowPrBinding, ...]:
        """Return prepublication roles which may already have a native PR after a crash."""
        raw = self._read()["bindings"]
        if not isinstance(raw, dict):
            raise ValueError("invalid workflow PR bindings")
        return tuple(b for row in raw.values() if (b := self._binding(row)).state == "reserved")

    def get_active(
        self,
        issue_number: int,
        purpose: WorkflowPrPurpose,
        *,
        implementation_repository: Optional[str] = None,
    ) -> WorkflowBindingResult:
        """Read active ownership without collapsing repository-qualified Issues.

        An omitted implementation repository remains useful for ledgers where
        the Issue number is unambiguous. If equal numbers from multiple
        implementation repositories are present, that unqualified read fails
        closed while a qualified read selects only the requested work identity.
        """
        try:
            raw_bindings = self._read()["bindings"]
            if not isinstance(raw_bindings, dict):
                raise ValueError("invalid workflow PR bindings")
            matches = [
                binding
                for raw in raw_bindings.values()
                if (binding := self._binding(raw)).state in {"reserved", "confirmed"} and binding.purpose == purpose.value and issue_number in binding.members and (implementation_repository is None or binding.implementation_repository == implementation_repository)
            ]
            if len(matches) > 1:
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="repository-qualified Issue has conflicting active bindings")
            if not matches:
                return WorkflowBindingResult(WorkflowBindingDisposition.NOT_FOUND)
            return WorkflowBindingResult(WorkflowBindingDisposition(matches[0].state), matches[0])
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic=f"binding lookup failed: {type(exc).__name__}")

    def require_published_claim(self, binding: WorkflowPrBinding) -> None:
        """Verify the PR role and its repository-qualified member claim before terminal withdrawal."""
        if binding.repository != self.repository or binding.state != "confirmed" or not binding.pr_number or len(binding.members) != 1:
            raise ValueError("Expected one confirmed publication")
        purpose = WorkflowPrPurpose(binding.purpose)
        member = binding.members[0]
        active = self.get_active(member, purpose, implementation_repository=binding.implementation_repository)
        published = self.get_by_pr(binding.pr_number)
        if any(result.disposition != WorkflowBindingDisposition.CONFIRMED or result.binding != binding for result in (active, published)):
            raise ValueError("Specification publication ownership changed")
        claims = self._read_member_claims()["claims"]
        key = self._member_claim_key(binding.implementation_repository, purpose, member)
        if not isinstance(claims, dict):
            raise ValueError("Unreadable specification claims")
        claim = claims.get(key)
        if not isinstance(claim, dict) or (claim.get("repository"), claim.get("binding_id"), claim.get("publication_attempt")) != (self.repository, binding.binding_id, binding.publication_attempt):
            raise ValueError("Specification member claim is missing or conflicting")
        if any(self._member_claim_key(binding.implementation_repository, other, member) in claims for other in WorkflowPrPurpose if other != purpose):
            raise ValueError("A different workflow role also claims the Issue")

    @contextmanager
    def guard_published_claim(self, binding: WorkflowPrBinding) -> Iterator[None]:
        """Exclude competing reservation and retirement until the work transaction commits."""
        with self._member_claim_lock():
            self.require_published_claim(binding)
            yield

    def published_withdrawal_complete(self, binding: WorkflowPrBinding) -> bool:
        """Retirement persists the role before releasing the cross-repository claim."""
        if not binding.pr_number or binding.repository != self.repository or len(binding.members) != 1:
            return False
        role = self.get_by_pr(binding.pr_number).binding
        if not role or role.state != "withdrawn" or replace(role, revision=binding.revision, state=binding.state) != binding:
            return False
        claims = self._read_member_claims()["claims"]
        key = self._member_claim_key(binding.implementation_repository, WorkflowPrPurpose(binding.purpose), binding.members[0])
        return isinstance(claims, dict) and key not in claims

    def retire(self, binding_id: str, *, superseded: bool = False, prepared_binding: Optional[WorkflowPrBinding] = None, require_unpublished: bool = False, resume_withdrawal: bool = False, current_reservation: Optional[WorkflowPrBinding] = None) -> WorkflowBindingResult:
        """Authoritatively withdraw a binding while retaining its immutable identity."""

        def operation(value):
            records = value["bindings"]
            assert isinstance(records, dict)
            raw = records.get(binding_id)
            if current_reservation is not None and (raw is None or self._binding(raw) != current_reservation):
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="Publication reservation changed before withdrawal"), False
            if resume_withdrawal and (raw is None or self._binding(raw).state != "withdrawn"):
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="No existing withdrawal to resume"), False
            if raw is None:
                if prepared_binding is None or prepared_binding.binding_id != binding_id or prepared_binding.repository != self.repository or prepared_binding.state != "reserved" or superseded:
                    return WorkflowBindingResult(WorkflowBindingDisposition.NOT_FOUND), False
                if any(self._binding(other).publication_attempt == prepared_binding.publication_attempt for other in records.values()):
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="publication attempt already belongs to another binding"), False
                # The ordered work store committed the exact intent before role creation.
                # Preserve a tombstone even if only its cross-repository claims reached disk.
                current = prepared_binding
            else:
                current = self._binding(raw)
                if prepared_binding and prepared_binding.pr_number is not None and current.pr_number != prepared_binding.pr_number:
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="Published PR identity changed before retirement"), False
                if prepared_binding and replace(current, revision=prepared_binding.revision, state=prepared_binding.state, pr_number=prepared_binding.pr_number) != prepared_binding:
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="role does not match the ordered specification registration"), False
            if require_unpublished and current.pr_number is not None:
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, current, "the publication already identifies a native PR"), False
            if current.state in {"withdrawn", "superseded"}:
                # Retirement is a two-ledger transition: the binding record is
                # persisted before its cross-repository member claim is
                # released.  If claim persistence failed after that first
                # write, a replay must finish the release rather than strand
                # the retired binding's claim forever.
                return WorkflowBindingResult(WorkflowBindingDisposition.CONFIRMED, current), False
            revision = int(value["revision"]) + 1
            retired = WorkflowPrBinding(**{**asdict(current), "members": current.members, "state": "superseded" if superseded else "withdrawn", "revision": revision})
            records[binding_id] = asdict(retired)
            value["revision"] = revision
            return WorkflowBindingResult(WorkflowBindingDisposition.CONFIRMED, retired), True

        def retire_with_claims(claim_ledger):
            if current_reservation is not None:
                role = current_reservation
                if role.state != "reserved" or role.pr_number is not None or role.repository != self.repository or role.binding_id != binding_id:
                    return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="Expected an unpublished reservation")
                for member in role.members:
                    key = self._member_claim_key(role.implementation_repository, WorkflowPrPurpose(role.purpose), member)
                    claim = claim_ledger["claims"].get(key)
                    if not isinstance(claim, dict) or (claim.get("repository"), claim.get("binding_id"), claim.get("publication_attempt")) != (self.repository, binding_id, role.publication_attempt):
                        return WorkflowBindingResult(WorkflowBindingDisposition.CONFLICT, diagnostic="Publication member claim changed before withdrawal")
            result = self._mutate(operation)
            if result.disposition is WorkflowBindingDisposition.CONFIRMED and result.binding is not None:
                claims = claim_ledger["claims"]
                assert isinstance(claims, dict)
                for member in result.binding.members:
                    key = self._member_claim_key(
                        result.binding.implementation_repository,
                        WorkflowPrPurpose(result.binding.purpose),
                        member,
                    )
                    claim = claims.get(key)
                    if isinstance(claim, dict) and claim.get("binding_id") == result.binding.binding_id:
                        del claims[key]
                self._write_member_claims(claim_ledger)
            return result

        try:
            return self._with_member_claim_lock(retire_with_claims)
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return WorkflowBindingResult(WorkflowBindingDisposition.UNAVAILABLE, diagnostic=f"binding retirement failed: {type(exc).__name__}")
