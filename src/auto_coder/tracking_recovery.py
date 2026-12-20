"""Explicit management recovery of an unstarted tracking-only submission."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import asdict

from .managed_family import FamilyBlocked, FamilyDeferred, FamilyPlan, _Issue
from .parent_issue_reconciliation import parse_parent_declaration
from .specification_artifact import canonical_specification_path
from .specification_candidate_family import remote_publication_pending
from .specification_candidate_publication import SpecificationCandidatePublisher, _missing_ref, specification_candidate_branch
from .specification_candidate_state import CandidateStore
from .specification_repository import workflow_repository_client
from .specification_work_state import _encoded
from .util.gh_cache import GitHubClient
from .workflow_pr_binding import WorkflowPrBindingRepository, WorkflowPrPurpose


def authorize_recovery(github: GitHubClient, repository: str) -> None:
    login = github.get_authenticated_user_login()
    api = github.api_for(repository, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"})
    result = api.repos.get_collaborator_permission_level(*repository.split("/"), login)
    if not login or result.get("permission") != "admin" or result["user"]["login"].casefold() != login.casefold():
        raise FamilyBlocked("Tracking recovery requires a repository administrator")


def _children(body: str) -> tuple[int, ...]:
    # Accept a deliberately narrow, positive coordination declaration. A
    # mention in a discussion, example or quoted Issue is insufficient.
    sections = re.split(r"(?m)^##[ \t]+", body)
    if any(marker in body for marker in ("~~~", "```", "<!--")) or len(sections) != 4 or [s.partition("\n")[0].strip().casefold() for s in sections[1:]] != ["objective", "coordination", "children"]:
        raise FamilyBlocked("Expected an explicit tracking-only Issue with a Children checklist")
    if not re.match(r"tracking[ -]only(?:[.;]|$)", sections[2].partition("\n")[2].strip(), re.I):
        raise FamilyBlocked("The original and live Issue must be explicitly tracking only")
    numbers: list[int] = []
    for line in sections[3].splitlines()[1:]:
        if not line.strip() or (numbers and line.startswith("Implementation order ") and "#" not in line):
            continue
        match = re.fullmatch(r"- \[ \] #([1-9][0-9]*) [^#]+", line.strip())
        if not match:
            raise FamilyBlocked("Ambiguous tracking child declaration")
        numbers.append(int(match[1]))
    return tuple(sorted(numbers))


def verify_recovery(github: GitHubClient, previous: FamilyPlan, issues: tuple[_Issue, ...]) -> None:
    original = previous.root.submission
    if previous.tracking or not original or not issues[1:] or issues[0].native_id != previous.root.native_id or any(member.state != "open" for member in issues):
        raise FamilyBlocked("Recovery requires the original root-only plan and an open tracking family")
    children = tuple(m.number for m in issues[1:])
    if any(parse_parent_declaration(m.body).parent_number != previous.root.issue for m in issues[1:]):
        raise FamilyBlocked("Recovery requires every child to declare its native parent")
    if _children(original.body) != children or _children(issues[0].body) != children:
        raise FamilyBlocked("Declared children differ from the complete native family")
    spec = previous.pair.specification.canonical_name
    publisher = SpecificationCandidatePublisher(workflow_repository_client(github, spec))
    attempt = previous.group_attempt((previous.root.issue,))
    if remote_publication_pending(publisher, spec, specification_candidate_branch(attempt)):
        raise FamilyBlocked("The old specification branch or PR already exists")
    api = publisher.github.api_for(spec, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"})
    try:
        api.repos.get_content(*spec.split("/"), canonical_specification_path(previous.root.issue), ref=previous.pair.specification.target_branch)
    except Exception as exc:
        if not _missing_ref(exc):
            raise
    else:
        raise FamilyBlocked("The tracking parent already has a specification artifact")
    with closing(sqlite3.connect(CandidateStore.default_path().as_uri() + "?mode=ro", uri=True)) as evidence:
        if evidence.execute("SELECT 1 FROM source_pins WHERE attempt=?", (attempt,)).fetchone():
            raise FamilyBlocked("The old specification source was already pinned")


def require_unstarted(db: sqlite3.Connection, previous: FamilyPlan | None, plan: FamilyPlan) -> None:
    """Run under the same BEGIN IMMEDIATE as registration, dispatch and role replacement."""
    if not previous or previous.tracking or not plan.tracking or previous.root.issue != plan.root.issue:
        raise FamilyBlocked("Only a root-only plan can be recovered into a tracking family")
    product = plan.pair.implementation.canonical_name
    repo, root = product.casefold(), plan.root.issue
    request = db.execute("SELECT scope FROM managed_family_management_requests WHERE request=?", (plan.request_id,)).fetchone()
    scope = json.loads(request[0]) if request else []
    if len(scope) != 5 or scope[:2] != [repo, root] or scope[3:] != [previous.plan_id, "recover-tracking-parent"]:
        raise FamilyBlocked("No matching management recovery request")
    identity = db.execute("SELECT native_id FROM work_issue_identities WHERE repo=? AND issue=?", (repo, root)).fetchone()
    roles = db.execute("SELECT issue,plan,active FROM managed_family_roles WHERE repo=? AND root=?", (repo, root)).fetchall()
    if not identity or identity[0] != previous.root.native_id or [tuple(r) for r in roles] != [(root, previous.plan_id, 1)]:
        raise FamilyBlocked("Missing or conflicting root ownership")
    group = db.execute("SELECT attempt,members FROM managed_family_groups WHERE plan=? AND repo=?", (previous.plan_id, repo)).fetchall()
    if len(group) != 1 or tuple(group[0]) != (previous.group_attempt((root,)), _encoded((root,))) or db.execute("SELECT 1 FROM managed_publication_closures WHERE plan=?", (previous.plan_id,)).fetchone():
        raise FamilyBlocked("The original publication authority is incomplete or closed")
    row = db.execute("SELECT generation,pair_json,adoption,hold,reservation,terminal FROM work WHERE repo=? AND issue=?", (repo, root)).fetchone()
    if not row or tuple(row) != (1, _encoded(asdict(plan.pair)), None, None, None, None):
        raise FamilyBlocked("The root has missing evidence or work has started")
    numbers = (root, *plan.member_numbers)
    for n in numbers:
        if n != root and (db.execute("SELECT 1 FROM work WHERE repo=? AND issue=?", (repo, n)).fetchone() or db.execute("SELECT 1 FROM managed_family_roles WHERE repo=? AND issue=?", (repo, n)).fetchone()):
            raise FamilyBlocked("A child already has ordered work or family ownership")
        for table in ("adoptions", "finalizations", "retired_verifications", "terminal", "work_successors", "implementation_contract_attempts", "implementation_contract_prs"):
            if db.execute(f"SELECT 1 FROM {table} WHERE repo=? AND issue=?", (repo, n)).fetchone():
                raise FamilyBlocked("Existing product or specification history prevents recovery")
        if db.execute("SELECT 1 FROM specifications, json_each(binding_json,'$.members') AS member WHERE lower(json_extract(binding_json,'$.implementation_repository'))=? AND member.value=?", (repo, n)).fetchone():
            raise FamilyBlocked("A specification intent already exists")
    for name in (product, plan.pair.specification.canonical_name):
        ledger = WorkflowPrBindingRepository(name)
        claims = ledger._read_member_claims()["claims"]
        bindings = ledger._read()["bindings"]
        if not isinstance(claims, dict) or not isinstance(bindings, dict):
            raise FamilyDeferred("Workflow ownership evidence unavailable")
        if any(ledger._member_claim_key(product, purpose, n) in claims for n in numbers for purpose in WorkflowPrPurpose):
            raise FamilyBlocked("Existing workflow claim prevents recovery")
        for raw in bindings.values():
            binding = ledger._binding(raw)
            if binding.implementation_repository.casefold() == repo and set(numbers).intersection(binding.members):
                raise FamilyBlocked("Existing workflow publication prevents recovery")
