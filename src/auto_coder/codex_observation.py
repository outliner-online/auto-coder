"""Read-only, fail-closed observations for durably tracked Codex Cloud runs."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from .cloud_run import CloudRun, CloudRunRepository
from .cloud_task_client_base import CloudTaskState
from .codex_cloud_task import is_valid_codex_cloud_task_id
from .codex_pr_attribution import closes_issue, task_ids_from_text
from .codex_wham_client import CodexWhamClient, WhamTask
from .util.gh_cache import GitHubClient


class PullRequestPresence(str, Enum):
    PR_PRESENT = "pr_present"
    PREVIOUSLY_PUBLISHED = "previously_published"
    NO_MATCHING_PR = "no_matching_pr"
    AMBIGUOUS = "ambiguous"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ObservationBinding:
    repository: str
    issue_number: int
    attempt: int
    provider: str
    task_id: str
    backend_name: str
    environment_id: str
    base_branch: str
    launch_identity: str = ""
    publication_head_repository: str = ""
    publication_head_ref: str = ""
    adoption_id: str = ""
    implementation_incarnation: str = ""
    publication_attempt: str = ""

    @classmethod
    def from_run(cls, run: CloudRun) -> "ObservationBinding":
        return cls(
            run.repo_name, run.issue_number, run.attempt, run.provider, run.task_id, run.backend_name, run.environment_id, run.base_branch, run.launch_identity, run.publication_head_repository, run.publication_head_ref, run.adoption_id, run.implementation_incarnation, run.product_publication_attempt
        )


@dataclass(frozen=True)
class CodexExecutionEvidence:
    state: CloudTaskState = CloudTaskState.UNKNOWN
    assistant_turn_id: str = ""
    user_turn_id: str = ""
    recovery_eligible: bool = False
    raw_status: str = ""
    publication_status: str = ""


@dataclass(frozen=True)
class PullRequestEvidence:
    presence: PullRequestPresence = PullRequestPresence.UNKNOWN
    number: Optional[int] = None
    url: str = ""


@dataclass(frozen=True)
class CodexRunObservation:
    binding: ObservationBinding
    generation: int
    activity_generation: int
    execution: CodexExecutionEvidence = field(default_factory=CodexExecutionEvidence)
    pull_request: PullRequestEvidence = field(default_factory=PullRequestEvidence)
    issue_state: str = "unknown"
    errors: tuple[str, ...] = ()


_STATUS = {
    "completed": CloudTaskState.COMPLETED,
    "in_progress": CloudTaskState.RUNNING,
    "pending": CloudTaskState.QUEUED,
    "queued": CloudTaskState.QUEUED,
    "paused": CloudTaskState.PAUSED,
    "waiting_for_input": CloudTaskState.PAUSED,
    "failed": CloudTaskState.FAILED,
    "error": CloudTaskState.FAILED,
    "cancelled": CloudTaskState.CANCELLED,
    "canceled": CloudTaskState.CANCELLED,
}


def execution_evidence(task: Optional[WhamTask], binding: ObservationBinding) -> CodexExecutionEvidence:
    """Normalize only authoritative current-turn fields from task-details."""
    if task is None or task.id != binding.task_id:
        return CodexExecutionEvidence()
    if task.environment_id and task.environment_id != binding.environment_id:
        return CodexExecutionEvidence()
    return current_execution_evidence(task, binding.task_id)


def current_execution_evidence(task: Optional[WhamTask], task_id: str) -> CodexExecutionEvidence:
    """Normalize task-current fields without asserting repository/environment ownership."""
    if task is None or task.id != task_id:
        return CodexExecutionEvidence()
    assistant = task.current_assistant_turn
    if assistant is None or not assistant.id or not assistant.id.startswith(f"{task_id}~"):
        return CodexExecutionEvidence(user_turn_id=task.current_user_turn.id if task.current_user_turn else "")
    current = assistant.status.strip().lower()
    latest = task.latest_turn_status.strip().lower()
    state = _STATUS.get(current, CloudTaskState.UNKNOWN)
    # Latest metadata may corroborate or contradict, but a summary never creates
    # assistant identity. A queued current user means a newer turn is pending.
    user_status = task.current_user_turn.status.strip().lower() if task.current_user_turn else ""
    contradicted = bool(latest and latest != current) or user_status in {"pending", "queued", "in_progress"}
    raw = task.raw_data
    native = raw.get("current_assistant_turn") if isinstance(raw, dict) else None
    native_current = isinstance(native, dict) and native.get("id") == assistant.id and native.get("turn_status") == current
    # Installed task-details need not contain a synthetic latest-turn display.
    # An exact native current assistant corroborates completion instead; any
    # supplied latest status remains a veto when it contradicts that assistant.
    eligible = state is CloudTaskState.COMPLETED and (latest == current or native_current) and not contradicted
    if contradicted:
        state = CloudTaskState.UNKNOWN
    publication_status = ""
    if eligible and native_current and isinstance(native, dict):
        publication = native.get("pull_request_status")
        if isinstance(publication, str):
            publication_status = publication
            if publication == "not_created" and ("pull_request_data" not in native or native["pull_request_data"] is not None):
                publication_status = "conflict"
            diff_turn = raw.get("current_diff_task_turn") if isinstance(raw, dict) else None
            if isinstance(diff_turn, dict) and diff_turn.get("id") == assistant.id:
                if any(key in diff_turn and diff_turn[key] != native.get(key) for key in ("turn_status", "pull_request_status", "pull_request_data")):
                    publication_status = "conflict"
    return CodexExecutionEvidence(state, assistant.id, task.current_user_turn.id if task.current_user_turn else "", eligible, current, publication_status)


class CodexObservationService:
    """Combines provider and GitHub reads without scheduling or mutations."""

    def __init__(self, github: GitHubClient, runs: CloudRunRepository, wham: Optional[CodexWhamClient] = None) -> None:
        self.github = github
        self.runs = runs
        self.wham = wham or CodexWhamClient()
        self._lock = threading.Lock()
        self._issued = 0
        self._latest: dict[ObservationBinding, CodexRunObservation] = {}
        self._latest_issued: dict[ObservationBinding, int] = {}
        self._activity_key: dict[ObservationBinding, tuple[str, CloudTaskState]] = {}
        self._activity_generation: dict[ObservationBinding, int] = {}

    def observe(self, run: CloudRun) -> CodexRunObservation:
        binding = ObservationBinding.from_run(run)
        with self._lock:
            self._issued += 1
            generation = self._issued
            self._latest_issued[binding] = generation
        errors: list[str] = []
        task: Optional[WhamTask] = None
        if binding.provider != "codex-cloud" or not is_valid_codex_cloud_task_id(binding.task_id):
            errors.append("unsupported or invalid tracked Codex identity")
        else:
            task = self.wham.get_task(binding.task_id)
            if task is None:
                errors.append("Codex task details unavailable")
        execution = execution_evidence(task, binding)
        if task is not None and execution.state is CloudTaskState.UNKNOWN:
            errors.append("Codex current execution evidence is missing or contradictory")
        issue_state = "unknown"
        pr_evidence = PullRequestEvidence()
        try:
            issue = self.github.get_issue_dispatch_snapshot_strict(binding.repository, binding.issue_number)
            issue_state = str(issue.get("state", "unknown"))
            pr_evidence = self._observe_pr(binding)
        except Exception as exc:
            errors.append(f"GitHub observation unavailable: {type(exc).__name__}")
        with self._lock:
            if generation < self._latest_issued[binding] and binding in self._latest:
                return self._latest[binding]
            if execution.state is not CloudTaskState.UNKNOWN:
                key = (execution.assistant_turn_id or execution.user_turn_id, execution.state)
                if key != self._activity_key.get(binding):
                    self._activity_generation[binding] = self._activity_generation.get(binding, 0) + 1
                    self._activity_key[binding] = key
            activity_generation = self._activity_generation.get(binding, 0)
            result = CodexRunObservation(binding, generation, activity_generation, execution, pr_evidence, issue_state, tuple(errors))
            self._latest[binding] = result
            return result

    def _revalidate_retained_publication(self, run: CloudRun, number: int) -> bool:
        """Keep an established initial publication when only mutable markers vanish.

        This read-only check cannot establish a new origin or publication role.
        Conflict/unavailable attribution never enters this fallback.
        """
        from .managed_implementation_handoff import require_cloud_issue_receipt
        from .workflow_pr_binding import WorkflowBindingDisposition, WorkflowPrBindingRepository, WorkflowPrPurpose

        if not all((run.adoption_id, run.implementation_incarnation, run.publication_head_repository, run.publication_head_ref, run.specification_repository, run.specification_branch)):
            return False
        try:
            ledger = WorkflowPrBindingRepository(run.repo_name)
            retained = ledger.get_by_pr(number)
            active = ledger.get_active(run.issue_number, WorkflowPrPurpose.IMPLEMENTATION, implementation_repository=run.repo_name)
            role = retained.binding
            if retained.disposition is not WorkflowBindingDisposition.CONFIRMED or active.disposition is not WorkflowBindingDisposition.CONFIRMED or role is None or role != active.binding:
                return False
            if (role.repository, role.pr_number, role.purpose, role.members, role.publication_attempt, role.target_branch, role.head_repository, role.head_ref, role.specification_repository, role.specification_branch) != (
                run.repo_name,
                number,
                WorkflowPrPurpose.IMPLEMENTATION.value,
                (run.issue_number,),
                run.product_publication_attempt,
                run.base_branch,
                run.publication_head_repository,
                run.publication_head_ref,
                run.specification_repository,
                run.specification_branch,
            ):
                return False
            require_cloud_issue_receipt(run, self.github)
            return True
        except Exception:
            return False

    def _observe_pr(self, binding: ObservationBinding) -> PullRequestEvidence:
        from .codex_pr_attribution import AttributionDisposition, CodexPrAttributionRepository, resolve_codex_pr_origin

        timeline = self.github.get_issue_timeline_strict(binding.repository, binding.issue_number)
        open_prs = self.github.get_open_pull_requests_strict(binding.repository)
        current = self.runs.get(binding.issue_number, binding.attempt)
        if current is None or ObservationBinding.from_run(current) != binding:
            raise RuntimeError("durable run binding changed during observation")
        all_runs = self.runs.list_for_issue(binding.issue_number)
        known = {number for candidate in all_runs for number in candidate.pull_request_numbers}
        registry = CodexPrAttributionRepository(binding.repository)
        origins, _ = registry.snapshot()
        retained = {origin.pr_number for origin in origins if origin.repository == binding.repository and origin.task_id == binding.task_id}
        candidates = set(known) | retained
        if current.publication_head_repository and current.publication_head_ref:
            heads = self.github.get_pull_requests_for_head_strict(binding.repository, current.publication_head_repository, current.publication_head_ref)
            for pr in heads:
                number = pr.get("number")
                if isinstance(number, bool) or not isinstance(number, int):
                    raise ValueError("Exact-head PR enumeration returned an unreadable identity")
                candidates.add(number)

        native: set[int] = set()
        for event in timeline:
            source = event.get("source")
            issue = source.get("issue") if isinstance(source, dict) else None
            if isinstance(issue, dict) and isinstance(issue.get("pull_request"), dict) and isinstance(issue.get("number"), int):
                # GitHub timeline URLs establish repository scope, not coincidental numbers.
                html_url = issue.get("html_url", "")
                if isinstance(html_url, str) and html_url.startswith(f"https://github.com/{binding.repository}/pull/"):
                    candidates.add(issue["number"])
                    if event.get("event") == "connected":
                        native.add(issue["number"])
        candidates.update(item["number"] for item in open_prs if isinstance(item.get("number"), int))
        ambiguous = False
        matched: Optional[PullRequestEvidence] = None
        for number in sorted(candidates):
            pr = self.github.get_pull_request_metadata_strict(binding.repository, number)
            # Enumeration is discovery, not ownership. An unrelated PR's own
            # unavailable authority must not turn into repository-wide ambiguity.
            head = pr.get("head")
            head_repo = head.get("repo") if isinstance(head, dict) else None
            head_ref = head.get("ref") if isinstance(head, dict) else pr.get("headRefName")
            graph_repo = pr.get("headRepository")
            head_repository = head_repo.get("full_name") if isinstance(head_repo, dict) else graph_repo.get("nameWithOwner") if isinstance(graph_repo, dict) else None
            # An exact expected ref with missing repository coordinates is an
            # evidence gap, not positive evidence of an unrelated publication.
            head_relevant = bool(current.publication_head_ref and head_ref == current.publication_head_ref and (not head_repository or head_repository == current.publication_head_repository))
            exact_task_url = binding.task_id in task_ids_from_text(pr.get("body"))
            relevant = number in current.pull_request_numbers or number in retained or number in native or closes_issue(pr, binding.repository, binding.issue_number) or exact_task_url or head_relevant
            if not relevant:
                continue
            base = pr.get("base")
            base_repo = base.get("repo") if isinstance(base, dict) else None
            base_repository = base_repo.get("full_name") if isinstance(base_repo, dict) else None
            base_ref = base.get("ref") if isinstance(base, dict) else pr.get("baseRefName")
            url = pr.get("html_url")
            wrong_repository = bool(base_repository and base_repository != binding.repository) or bool(url and url != f"https://github.com/{binding.repository}/pull/{number}")
            if wrong_repository:
                ambiguous = True
                continue
            attribution = resolve_codex_pr_origin(binding.repository, pr, self.runs, registry, github_client=self.github)
            if attribution.disposition is AttributionDisposition.UNRESOLVED and number in retained and not closes_issue(pr, binding.repository, binding.issue_number) and task_ids_from_text(pr.get("body")) <= {binding.task_id} and self._revalidate_retained_publication(current, number):
                attribution = registry.get(number)
            if attribution.disposition is AttributionDisposition.VERIFIED and attribution.origin is not None:
                origin = attribution.origin
                if origin.task_id == binding.task_id:
                    if (origin.repository, origin.issue_number, origin.attempt, origin.provider, origin.backend_name, origin.launch_identity) != (binding.repository, binding.issue_number, binding.attempt, binding.provider, binding.backend_name, binding.launch_identity):
                        ambiguous = True
                        continue
                    wrong_head = bool(current.publication_head_ref) and (head_repository, head_ref, base_repository, base_ref) != (current.publication_head_repository, current.publication_head_ref, binding.repository, binding.base_branch)
                    if wrong_head:
                        ambiguous = True
                        continue
                    state = str(pr.get("state", "")).lower()
                    presence = {"open": PullRequestPresence.PR_PRESENT, "closed": PullRequestPresence.PREVIOUSLY_PUBLISHED}.get(state, PullRequestPresence.UNKNOWN)
                    candidate = PullRequestEvidence(presence, number, str(pr.get("html_url", "")))
                    if matched is not None and matched.number != number:
                        ambiguous = True
                    matched = candidate
                elif head_relevant or number in current.pull_request_numbers or number in retained or exact_task_url:
                    ambiguous = True
                continue
            ambiguous = True
        if self.runs.get(binding.issue_number, binding.attempt) != current:
            raise RuntimeError("durable run binding changed during PR observation")
        if ambiguous:
            return PullRequestEvidence(PullRequestPresence.AMBIGUOUS)
        return matched or PullRequestEvidence(PullRequestPresence.NO_MATCHING_PR)
