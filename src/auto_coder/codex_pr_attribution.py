"""Durable, evidence-based Codex Cloud pull-request attribution."""

from __future__ import annotations

import fcntl
import json
import os
import re
import threading
from dataclasses import asdict, dataclass, replace
from enum import Enum
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx

from .cloud_run import CloudRun, CloudRunRepository
from .runtime_locks import ensure_lock_directory, lock_path
from .security_utils import redact_string
from .util.github_request_outcome import GitHubApiOutcome, GitHubRequestError, classify_response, is_issue_resource_read, response_metadata
from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose


class AttributionDisposition(str, Enum):
    VERIFIED = "VERIFIED"
    UNRESOLVED = "UNRESOLVED"
    UNAVAILABLE = "UNAVAILABLE"
    CONFLICT = "CONFLICT"


@dataclass(frozen=True)
class CodexPrOrigin:
    repository: str
    pr_number: int
    issue_number: int
    provider: str
    task_id: str
    backend_name: str
    attempt: int
    launch_identity: str
    evidence: str
    revision: int


@dataclass(frozen=True)
class AttributionResult:
    disposition: AttributionDisposition
    origin: Optional[CodexPrOrigin] = None
    boundary: str = ""
    consistency_token: str = ""
    managed_revalidation: bool = False
    source_read_retry: Optional[ManagedSourceReadRetry] = None


@dataclass(frozen=True)
class ManagedSourceReadRetry:
    status: int
    retry_after_seconds: float
    rate_limit_reset: float = 0.0


_TASK_PATH = re.compile(r"^/(?:remote|codex(?:/cloud)?/tasks)/(task_e_[A-Za-z0-9]+)/?$")
_URL_CANDIDATE = re.compile(r"https://[^\s<>()]+", re.IGNORECASE)


def task_ids_from_text(text: object) -> set[str]:
    """Extract only provider-supported, structurally exact task URLs."""
    if not isinstance(text, str):
        return set()
    result: set[str] = set()
    for raw in _URL_CANDIDATE.findall(text):
        try:
            parsed = urlparse(raw.rstrip(".,;"))
            if parsed.scheme != "https" or parsed.hostname not in {"chatgpt.com", "chat.openai.com"}:
                continue
            if parsed.username or parsed.password or parsed.port is not None:
                continue
            match = _TASK_PATH.fullmatch(parsed.path)
            if match:
                result.add(match.group(1))
        except ValueError:
            continue
    return result


def closes_issue(pr: dict[str, object], repository: str, issue_number: int) -> bool:
    """Return whether authoritative PR metadata explicitly closes the Issue."""
    relations = pr.get("closingIssuesReferences")
    if isinstance(relations, list):
        for relation in relations:
            if isinstance(relation, dict) and relation.get("number") == issue_number:
                owner, _, name = repository.partition("/")
                relation_repo = relation.get("repository")
                relation_owner = relation_repo.get("owner") if isinstance(relation_repo, dict) else None
                if not isinstance(relation_repo, dict) or (relation_repo.get("name") == name and isinstance(relation_owner, dict) and relation_owner.get("login") == owner):
                    return True
    raw_body = pr.get("body")
    body: str = raw_body if isinstance(raw_body, str) else ""
    verb = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"
    local = rf"(?i)\b{verb}\s+#%d(?!\d)" % issue_number
    full = rf"(?i)\b{verb}\s+https://github\.com/{re.escape(repository)}/issues/{issue_number}(?!\d)"
    return bool(re.search(local, body) or re.search(full, body))


class CodexPrAttributionRepository:
    """Atomic repository-wide PR binding registry with conflict detection."""

    def __init__(self, repository: str, storage_path: Optional[Path] = None):
        self.repository = repository
        self.path = storage_path or Path.home() / ".auto-coder" / repository / "codex_pr_attributions.json"
        self.lock_path = lock_path(repository, self.path, "codex-pr-attribution")
        self._lock = threading.Lock()

    def _read(self) -> dict[str, object]:
        if not self.path.exists():
            return {"revision": 0, "bindings": {}}
        value = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not isinstance(value.get("bindings"), dict) or not isinstance(value.get("revision"), int):
            raise ValueError("invalid Codex PR attribution registry")
        return value

    def get(self, pr_number: int) -> AttributionResult:
        try:
            value = self._read()
            bindings = value["bindings"]
            if not isinstance(bindings, dict):
                raise ValueError("invalid bindings")
            raw = bindings.get(str(pr_number))
            token = str(value["revision"])
            if raw is None:
                return AttributionResult(AttributionDisposition.UNRESOLVED, boundary="no verified PR binding", consistency_token=token)
            if not isinstance(raw, dict):
                raise ValueError("invalid binding")
            return AttributionResult(AttributionDisposition.VERIFIED, CodexPrOrigin(**raw), consistency_token=token)
        except OSError as exc:
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=f"attribution read failed: {type(exc).__name__}")
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return AttributionResult(AttributionDisposition.CONFLICT, boundary=f"attribution record is corrupt: {type(exc).__name__}")

    def snapshot(self) -> tuple[tuple[CodexPrOrigin, ...], str]:
        """Return every verified binding and its repository consistency token.

        This is intentionally a pure read for retirement/discovery callers;
        unlike ``establish`` it never creates or repairs attribution state.
        """
        value = self._read()
        bindings = value.get("bindings")
        revision = value.get("revision")
        if not isinstance(bindings, dict) or isinstance(revision, bool) or not isinstance(revision, int):
            raise ValueError("invalid Codex PR attribution registry")
        origins: list[CodexPrOrigin] = []
        for raw in bindings.values():
            if not isinstance(raw, dict):
                raise ValueError("invalid Codex PR attribution binding")
            origins.append(CodexPrOrigin(**raw))
        origins.sort(key=lambda origin: (origin.repository, origin.pr_number))
        return tuple(origins), str(revision)

    def establish(self, candidate: CodexPrOrigin) -> AttributionResult:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                ensure_lock_directory(self.lock_path)
                with open(self.lock_path, "a+", encoding="utf-8") as locked:
                    fcntl.flock(locked.fileno(), fcntl.LOCK_EX)
                    value = self._read()
                    bindings = value["bindings"]
                    assert isinstance(bindings, dict)
                    raw = bindings.get(str(candidate.pr_number))
                    if raw is not None:
                        if not isinstance(raw, dict):
                            raise ValueError("invalid binding")
                        current = CodexPrOrigin(**raw)
                        current_identity = (current.repository, current.pr_number, current.issue_number, current.provider, current.task_id, current.backend_name, current.attempt, current.launch_identity)
                        candidate_identity = (candidate.repository, candidate.pr_number, candidate.issue_number, candidate.provider, candidate.task_id, candidate.backend_name, candidate.attempt, candidate.launch_identity)
                        if current_identity != candidate_identity:
                            return AttributionResult(AttributionDisposition.CONFLICT, current, "PR already has an incompatible verified origin", str(value["revision"]))
                        return AttributionResult(AttributionDisposition.VERIFIED, current, consistency_token=str(value["revision"]))
                    stored_revision = value["revision"]
                    if not isinstance(stored_revision, int):
                        raise ValueError("invalid revision")
                    revision = stored_revision + 1
                    committed = CodexPrOrigin(**{**asdict(candidate), "revision": revision})
                    bindings[str(candidate.pr_number)] = asdict(committed)
                    value["revision"] = revision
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
                    return AttributionResult(AttributionDisposition.VERIFIED, committed, consistency_token=str(revision))
        except OSError as exc:
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=f"attribution write failed: {type(exc).__name__}")
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            return AttributionResult(AttributionDisposition.CONFLICT, boundary=f"attribution record is corrupt: {type(exc).__name__}")


def _managed_source_read_retry(error: Exception, repository: str, issue: int) -> ManagedSourceReadRetry | None:
    from .managed_family import FamilyDeferred
    from .managed_implementation_contract import ManagedContractUnavailable

    cause: BaseException | None = error
    while isinstance(cause, (ManagedContractUnavailable, FamilyDeferred)):
        cause = cause.__cause__
    status: int | None
    if isinstance(cause, httpx.HTTPStatusError):
        request = cause.request
        if request.method != "GET" or request.url.scheme != "https" or request.url.host != "api.github.com" or request.url.port not in (None, 443) or request.url.path != f"/repos/{repository}/issues/{issue}":
            return None
        status = cause.response.status_code
        metadata = response_metadata(cause.response.headers)
        try:
            body = cause.response.json()
        except ValueError:
            body = None
        errors = body.get("errors") if isinstance(body, dict) else None
        message = str(body.get("message", "")) if isinstance(body, dict) else ""
        classification = classify_response(status, metadata, errors, message)
    elif isinstance(cause, GitHubRequestError) and is_issue_resource_read(cause.outcome.context, repository, issue):
        status = cause.outcome.status
        metadata = cause.outcome.metadata
        classification = cause.outcome.classification
    else:
        return None
    if status in {403, 429} and classification in {GitHubApiOutcome.PRIMARY_THROTTLED, GitHubApiOutcome.SECONDARY_THROTTLED, GitHubApiOutcome.THROTTLED}:
        reset = metadata.rate_limit_reset if metadata.rate_limit_remaining == 0 else None
        return ManagedSourceReadRetry(status, metadata.retry_after_seconds or 0.0, reset or 0.0)
    if status in {500, 502, 503, 504}:
        return ManagedSourceReadRetry(status, metadata.retry_after_seconds or 0.0)
    return None


def resolve_codex_pr_origin(repository: str, pr: dict[str, object], runs: CloudRunRepository, bindings: CodexPrAttributionRepository, *, github_client=None) -> AttributionResult:
    """Resolve and persist a PR origin from accepted launch/publication proof."""
    number = pr.get("number")
    if not isinstance(number, int):
        return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary="authoritative PR number is unavailable")
    existing = bindings.get(number)
    if existing.disposition in {AttributionDisposition.UNAVAILABLE, AttributionDisposition.CONFLICT}:
        return existing
    try:
        accepted = [run for run in runs.list_codex_attribution_runs() if run.submission_outcome == "accepted" and run.task_id]
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=f"accepted launch read failed: {type(exc).__name__}")
    url_ids = task_ids_from_text(pr.get("body"))
    candidates: list[tuple[CloudRun, str]] = []
    head = pr.get("head")
    head_ref = head.get("ref") if isinstance(head, dict) else pr.get("headRefName")
    raw_head_repo = head.get("repo") if isinstance(head, dict) else None
    graph_head_repo = pr.get("headRepository")
    if isinstance(raw_head_repo, dict):
        head_repo = raw_head_repo.get("full_name")
    elif isinstance(graph_head_repo, dict):
        head_repo = graph_head_repo.get("nameWithOwner")
    else:
        head_repo = ""
    for run in accepted:
        if not closes_issue(pr, repository, run.issue_number):
            continue
        if run.task_id in url_ids:
            candidates.append((run, "authoritative-pr-task-url+closing-reference"))
        elif run.publication_head_repository == head_repo and run.publication_head_ref == head_ref and head_repo == repository:
            candidates.append((run, "retained-publication-intent+closing-reference"))
    unique = {(run.task_id, run.issue_number, run.backend_name, run.attempt, run.launch_identity): (run, evidence) for run, evidence in candidates}
    established = existing.origin
    ledger = WorkflowPrBindingRepository(repository)
    retained_role = ledger.get_by_pr(number) if established is not None else None
    retained_managed = retained_role is not None and retained_role.binding is not None and retained_role.binding.publication_attempt.startswith("codex-cloud:")
    if len(url_ids) > 1 or len(unique) > 1:
        return AttributionResult(AttributionDisposition.CONFLICT, boundary="incompatible qualifying accepted-task origins", managed_revalidation=retained_managed)
    if not unique:
        if existing.disposition is AttributionDisposition.VERIFIED:
            if retained_managed:
                return AttributionResult(AttributionDisposition.UNRESOLVED, boundary="Current PR evidence does not match the retained Codex publication", managed_revalidation=True)
            return existing
        return AttributionResult(AttributionDisposition.UNRESOLVED, boundary="no coherent accepted task and qualifying PR publication proof")
    run, evidence = next(iter(unique.values()))
    origin = CodexPrOrigin(repository, number, run.issue_number, run.provider, run.task_id, run.backend_name, run.attempt, run.launch_identity, evidence, 0)
    if established is not None and replace(origin, evidence=established.evidence, revision=established.revision) != established:
        return AttributionResult(AttributionDisposition.CONFLICT, established, "fresh qualifying proof conflicts with the verified PR origin", existing.consistency_token, managed_revalidation=retained_managed)
    # Runs created by the role-aware publisher carry all four immutable
    # publication coordinates and must reconcile their pre-send reservation.
    # Historical runs lacking those coordinates retain legacy attribution but
    # cannot thereby acquire a workflow role.
    managed_publication = all((run.adoption_id, run.base_branch, run.publication_head_repository, run.publication_head_ref, run.specification_repository, run.specification_branch))
    if retained_managed and not managed_publication:
        return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary="The retained Codex publication lacks current managed launch coordinates", managed_revalidation=True)
    if managed_publication:
        from .managed_implementation_handoff import require_cloud_issue_receipt

        workflow_binding = ledger.get_active(run.issue_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=repository)
        role = workflow_binding.binding
        if workflow_binding.disposition in {WorkflowBindingDisposition.UNAVAILABLE, WorkflowBindingDisposition.NOT_FOUND}:
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=workflow_binding.diagnostic or "The recorded product publication role is missing", managed_revalidation=established is not None)
        if role is None or (role.publication_attempt, role.members, role.target_branch, role.head_repository, role.head_ref, role.specification_repository, role.specification_branch) != (
            run.product_publication_attempt,
            (run.issue_number,),
            run.base_branch,
            run.publication_head_repository,
            run.publication_head_ref,
            run.specification_repository,
            run.specification_branch,
        ):
            return AttributionResult(AttributionDisposition.CONFLICT, boundary="The accepted cloud task does not own this product publication role", managed_revalidation=retained_managed)
        base = pr.get("base")
        raw_base_repo = base.get("repo") if isinstance(base, dict) else None
        graph_base_repo = pr.get("baseRepository")
        if isinstance(raw_base_repo, dict):
            observed_base_repository = raw_base_repo.get("full_name")
        elif isinstance(graph_base_repo, dict):
            observed_base_repository = graph_base_repo.get("nameWithOwner")
        else:
            observed_base_repository = None
        observed_base_ref = base.get("ref") if isinstance(base, dict) else pr.get("baseRefName")
        if not isinstance(observed_base_repository, str) or not observed_base_repository or not isinstance(observed_base_ref, str) or not observed_base_ref or not isinstance(head_repo, str) or not head_repo or not isinstance(head_ref, str) or not head_ref:
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary="authoritative PR base/head coordinates are unavailable", managed_revalidation=established is not None)
        if (observed_base_repository, observed_base_ref, head_repo, head_ref) != (role.repository, role.target_branch, role.head_repository, role.head_ref) or (role.state == "confirmed" and role.pr_number != number):
            return AttributionResult(AttributionDisposition.CONFLICT, boundary="GitHub PR identity contradicts the publication role", managed_revalidation=retained_managed)
        try:
            require_cloud_issue_receipt(run, github_client)
        except Exception as exc:
            exact_role = retained_role is not None and retained_role.disposition is WorkflowBindingDisposition.CONFIRMED and retained_role.binding == role
            retry = _managed_source_read_retry(exc, repository, run.issue_number) if exact_role and origin.provider == "codex-cloud" else None
            boundary = f"Managed source Issue read failed: HTTP {retry.status}" if retry else redact_string(f"Managed publication authority is unavailable: {exc}")
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=boundary, managed_revalidation=retained_managed, source_read_retry=retry)
        confirmed_role = ledger.confirm(
            role.binding_id,
            number,
            repository=observed_base_repository,
            target_branch=observed_base_ref,
            head_repository=head_repo,
            implementation_adoption=run.adoption_id,
            head_ref=head_ref,
        )
        if confirmed_role.disposition is WorkflowBindingDisposition.UNAVAILABLE:
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=confirmed_role.diagnostic, managed_revalidation=retained_managed)
        if confirmed_role.disposition is not WorkflowBindingDisposition.CONFIRMED:
            return AttributionResult(AttributionDisposition.CONFLICT, boundary=confirmed_role.diagnostic or "workflow PR role could not be confirmed", managed_revalidation=retained_managed)
        from .managed_implementation_handoff import retain_product_role

        try:
            retain_product_role(confirmed_role)
        except Exception as exc:
            return AttributionResult(AttributionDisposition.UNAVAILABLE, boundary=redact_string(f"Managed product PR identity could not be retained: {exc}"), managed_revalidation=retained_managed)
    if established is not None:
        return existing
    return bindings.establish(origin)
