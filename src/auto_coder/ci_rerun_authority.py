"""Current PR authority shared by the two controller-owned job reruns."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from httpx import HTTPStatusError

from .pr_automation_guard import has_pending_pr_label
from .util.gh_cache import SafeGhApiProxy
from .util.github_request_outcome import DeliveryCertainty, GitHubRequestContext, GitHubRequestError, guard_github_mutations

_PAGE_SIZE = 100


def _positive(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("missing_native_identity")
    return value


def _mapping(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("ambiguous_native_identity")
    return value


def _pages(api: Any, path: str, key: str, *, page_size: int = _PAGE_SIZE, max_total: int | None = None, **query: object) -> list[dict]:
    items: list[dict] = []
    seen: set[int] = set()
    expected_total: int | None = None
    for page in range(1, 1001):
        payload = _mapping(api(path, verb="GET", query={**query, "per_page": page_size, "page": page}))
        entries = payload.get(key)
        total = payload.get("total_count")
        if not isinstance(entries, list) or (total is not None and (type(total) is not int or total < 0)):
            raise ValueError("incomplete_native_inventory")
        if max_total is not None and (total is None or total > max_total or len(entries) != min(page_size, total - len(items))):
            raise ValueError("incomplete_native_inventory")
        if page == 1:
            expected_total = total
        elif total != expected_total:
            raise ValueError("changing_native_inventory")
        for entry in entries:
            item = _mapping(entry)
            identity = _positive(item.get("id"))
            if identity in seen:
                raise ValueError("ambiguous_native_inventory")
            seen.add(identity)
            items.append(item)
        if type(total) is int:
            if len(items) > total:
                raise ValueError("changing_native_inventory")
            if len(items) == total:
                return items
            if not entries:
                raise ValueError("incomplete_native_inventory")
        elif len(entries) < page_size:
            return items
    raise ValueError("native_inventory_limit")


def _validate_pr(api: Any, repository: str, pr_number: int, expected_head: str, *, client: Any = None) -> dict:
    if client is not None and callable(getattr(type(client), "get_pull_request_metadata_strict", None)):
        metadata = _mapping(client.get_pull_request_metadata_strict(repository, pr_number))
    else:
        metadata = _mapping(api(f"/repos/{repository}/pulls/{pr_number}", verb="GET"))
    if metadata.get("number") != pr_number or metadata.get("state") != "open" or metadata.get("merged_at") is not None:
        raise ValueError("pr_not_open")
    head = _mapping(metadata.get("head"))
    base = _mapping(metadata.get("base"))
    if head.get("sha") != expected_head:
        raise ValueError("stale_head")
    if _mapping(base.get("repo")).get("full_name", "").lower() != repository.lower() or not _mapping(head.get("repo")).get("full_name"):
        raise ValueError("ambiguous_pr_repository")
    return metadata


def _validate_run(item: dict, metadata: dict, repository: str, pr_number: int, expected_head: str) -> None:
    associations = item.get("pull_requests")
    if item.get("event") != "pull_request" or item.get("head_sha") != expected_head:
        raise ValueError("not_current_normal_pr_workflow")
    if not isinstance(associations, list) or len(associations) != 1:
        raise ValueError("ambiguous_pr_association")
    association = _mapping(associations[0])
    if association.get("number") != pr_number or _mapping(association.get("head")).get("sha") != expected_head:
        raise ValueError("ambiguous_pr_association")
    if _mapping(item.get("repository")).get("full_name", "").lower() != repository.lower():
        raise ValueError("ambiguous_run_repository")
    expected_repository = _mapping(_mapping(metadata.get("head")).get("repo")).get("full_name")
    if _mapping(item.get("head_repository")).get("full_name") != expected_repository:
        raise ValueError("ambiguous_head_repository")


def _belongs_to_pr(item: dict, pr_number: int) -> bool:
    """Exclude proven other PRs. Missing associations are not negative evidence."""
    associations = item.get("pull_requests")
    if not isinstance(associations, list) or not associations:
        raise ValueError("ambiguous_pr_association")
    return pr_number in {_positive(_mapping(entry).get("number")) for entry in associations}


def effective_pr_run(runs: list[dict], metadata: dict, repository: str, pr_number: int, head: str, path: str, *, require_idle: bool, workflow_id: int | None = None) -> dict | None:
    """Select by run number only after accounting for every active PR attempt."""
    candidates: dict[int, dict] = {}
    active: set[int] = set()
    other_event = False
    for item in runs:
        if str(item.get("path") or "").split("@", 1)[0] != path:
            if workflow_id is not None and item.get("workflow_id") == workflow_id:
                raise ValueError("ambiguous_workflow")
            continue
        if item.get("event") in {"push", "workflow_dispatch"}:
            other_event = True
            continue
        # Current-head discovery uses head_sha. Final branch history also
        # includes older revisions whose manual reruns share the same PR group.
        run_head = item.get("head_sha")
        if workflow_id is not None and isinstance(run_head, str) and run_head and run_head != head and item.get("status") == "completed":
            continue
        if not _belongs_to_pr(item, pr_number):
            continue
        if item.get("event") != "pull_request":
            raise ValueError("not_current_normal_pr_workflow")
        native_workflow = _positive(item.get("workflow_id"))
        if workflow_id is not None and native_workflow != workflow_id:
            raise ValueError("ambiguous_workflow")
        number = _positive(item.get("run_number"))
        _positive(item.get("run_attempt"))
        if item.get("status") != "completed":
            active.add(item["id"])
            if workflow_id is not None and run_head != head:
                continue
        _validate_run(item, metadata, repository, pr_number, head)
        if number in candidates:
            raise ValueError("ambiguous_effective_run")
        candidates[number] = item
    if not candidates:
        if other_event:
            raise ValueError("not_current_normal_pr_workflow")
        return None
    latest = candidates[max(candidates)]
    if require_idle and active:
        raise ValueError("active_execution" if latest["id"] in active else "competing_execution")
    return latest


class RerunRefused(Exception):
    """The native job POST provably did not start."""


@dataclass(frozen=True)
class RerunTarget:
    repository: str
    pr_number: int
    head: str
    workflow_id: int
    workflow_path: str
    run_id: int
    attempt: int
    job_id: int

    def validate(self, client: Any, api: Any) -> None:
        def read_pr() -> dict:
            pr = _validate_pr(api, self.repository, self.pr_number, self.head, client=client)
            if has_pending_pr_label(pr.get("labels")):
                raise RerunRefused("pending_label")
            return pr

        metadata = read_pr()
        branch = metadata["head"].get("ref")
        if not isinstance(branch, str) or not branch:
            raise ValueError("missing_pr_branch")
        # Reruns retain their original run number and SHA but can arrive after
        # a newer run. Scope history to this workflow and source branch, then
        # identify the PR independently (fork branch names need not be unique).
        root = f"/repos/{self.repository}/actions"
        runs = _pages(api, f"{root}/workflows/{self.workflow_id}/runs", "workflow_runs", max_total=1000, event="pull_request", branch=branch)
        latest = effective_pr_run(runs, metadata, self.repository, self.pr_number, self.head, self.workflow_path, require_idle=True, workflow_id=self.workflow_id)
        if latest is None or (latest["id"], latest["run_attempt"]) != (self.run_id, self.attempt):
            raise ValueError("superseded_attempt")

        detail = _mapping(api(f"{root}/runs/{self.run_id}", verb="GET"))
        _validate_run(detail, metadata, self.repository, self.pr_number, self.head)
        if any(_positive(detail.get(field)) != latest[field] for field in ("id", "workflow_id", "run_number", "run_attempt")) or any(detail.get(field) != latest.get(field) for field in ("path", "status", "conclusion")):
            raise ValueError("superseded_attempt")
        # This must remain the final remote read. Actions can still report an
        # unchanged historical revision after the PR itself has advanced.
        current = read_pr()
        if current["head"].get("ref") != branch or current["head"]["repo"]["full_name"] != metadata["head"]["repo"]["full_name"]:
            raise ValueError("ambiguous_head_repository")


def post_current_job_rerun(client: Any, api: Any, write_api: Any, target: RerunTarget, still_current: Callable[[], bool], **kwargs: object) -> None:
    """Recheck after renewable credentials, before nonblocking POST admission."""
    path = f"/repos/{target.repository}/actions/jobs/{target.job_id}/rerun"
    entered = False

    def validate() -> None:
        try:
            target.validate(client, api)
        except RerunRefused:
            raise
        except (GitHubRequestError, HTTPStatusError) as exc:
            status = exc.outcome.status if isinstance(exc, GitHubRequestError) else exc.response.status_code
            raise RerunRefused("permission_refused" if status in {401, 403} else "identity_changed_before_send") from exc
        except Exception as exc:
            # Never expose native transport or signed URL text to a receipt.
            reason = str(exc) if isinstance(exc, ValueError) and str(exc) in {"stale_head", "competing_execution"} else "identity_changed_before_send"
            raise RerunRefused(reason) from exc

    def check_invalidation() -> None:
        if not still_current():
            raise RerunRefused("ci_observation_invalidated")

    if not isinstance(write_api, SafeGhApiProxy):
        # Direct adapters can lack a transport hook. Check at the call boundary
        # and retain the wire guard if the adapter delegates to gh_cache.
        validate()
        check_invalidation()

    def prepare(request: Any, context: GitHubRequestContext) -> None:
        if entered:
            raise RuntimeError("A previous rerun POST requires reconciliation")
        if context.method == "POST" and request.url.path == path:
            validate()

    def bind(request: Any, context: GitHubRequestContext) -> None:
        nonlocal entered
        if context.method == "POST" and request.url.path == path:
            check_invalidation()
            entered = True

    # Proof reads precede the governor's single wire reservation. Only a local
    # invalidation check runs inside it. Never release a possible first send
    # based on the rejection of a subsequent redirect.
    try:
        with guard_github_mutations(prepare, bind):
            write_api(path, verb="POST", **kwargs)
    except GitHubRequestError as exc:
        if exc.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT:
            if entered:
                raise RuntimeError("Indeterminate prior rerun") from exc
            if isinstance(exc.__cause__, RerunRefused):
                raise exc.__cause__
            raise RerunRefused("github_request_not_sent") from exc
        raise
