"""Optional native readiness presentation for an already admitted generation."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from .github_pending_work import PendingObligation, PendingReason, StageOutcome, WorkIdentity, get_pending_work_store, is_current_pending_work_claim
from .logger_config import get_logger
from .managed_family import FamilyBlocked, FamilyPlan, ManagedFamilyStore
from .managed_family_admission import FamilyAdmission, family_gates
from .managed_issue_projection import ManagedIssueProjector
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .security_utils import redact_string
from .specification_work_state import WorkStateStore
from .util.gh_cache import GitHubClient
from .util.github_request_outcome import GitHubRequestError

STAGE = "managed-readiness-projection"
EFFECT = "project-implementation-ready"
_LABELS = {"review-ready", "implementation-ready"}
logger = get_logger(__name__)


@dataclass
class _Progress:
    plan: str
    generation: str
    native_id: int
    actor: int
    owner_events: str
    done: bool = False
    add_sent: bool = False
    remove_sent: bool = False
    receipts: tuple[int, ...] = ()


class ManagedReadinessProjection:
    def __init__(self, github: GitHubClient, plans: ManagedFamilyStore | None = None) -> None:
        self.github = github
        self.plans = plans or ManagedFamilyStore()

    def schedule(self, plan: FamilyPlan, number: int, gate: FamilyAdmission) -> None:
        """Persist presentation intent only; the producer never performs label I/O."""
        repository = plan.pair.implementation.canonical_name
        if not gate.eligible or (gate.plan_id, gate.native_id) != (plan.plan_id, plan.member(number).native_id):
            raise FamilyBlocked("Readiness intent differs from the admitted native generation")
        state = _Progress(plan.plan_id, gate.generation, gate.native_id, 0, "")
        with self.plans.work._transaction(write=True) as db:
            self._schema(db)
            db.execute("INSERT OR IGNORE INTO managed_readiness_projections VALUES(?,?,?,?)", (repository.casefold(), number, gate.generation, json.dumps(asdict(state), sort_keys=True)))
            row = db.execute("SELECT progress FROM managed_readiness_projections WHERE repository=? AND issue=? AND generation=?", (repository.casefold(), number, gate.generation)).fetchone()
        retained = _Progress(**json.loads(row[0]))
        if (retained.plan, retained.native_id) != (plan.plan_id, gate.native_id):
            raise FamilyBlocked("The retained readiness intent belongs to different work")
        if not retained.done:
            get_pending_work_store(repository).ensure_reevaluation(WorkIdentity(repository, f"issue:{number}", STAGE, gate.generation), (EFFECT,))

    @staticmethod
    def _schema(db) -> None:
        db.execute("CREATE TABLE IF NOT EXISTS managed_readiness_projections(repository TEXT, issue INTEGER, generation TEXT, progress TEXT NOT NULL, PRIMARY KEY(repository,issue,generation))")

    def _observe(self, plan: FamilyPlan, number: int, expected: FamilyAdmission, actor: int, state: _Progress | None = None) -> tuple[set[str], str]:
        repository = plan.pair.implementation.canonical_name
        gate = family_gates(self.github, plan, store=self.plans)[number]
        if gate.status == "deferred":
            if gate.failure is not None:
                raise gate.failure
            raise ValueError(gate.reason)
        if not gate.eligible or gate != expected:
            raise FamilyBlocked("The admitted readiness generation is no longer current")
        if ManagedIssueProjector(self.github, self.plans.work.path)._actor_id(repository) != actor:
            raise FamilyBlocked("The readiness writer identity changed")
        owner, repo = repository.split("/")
        native_repo = self.github.api_for(repository, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"}).repos.get(owner, repo)
        if type(native_repo.get("id")) is not int or native_repo["id"] <= 0 or (native_repo["id"], str(native_repo.get("full_name", "")).casefold()) != (plan.pair.implementation.repository_id, repository.casefold()):
            raise FamilyBlocked("The readiness destination is no longer the admitted repository")
        baseline = {(row[0], row[1]) for row in json.loads(state.owner_events)} if state else set()
        permitted = set()
        if state and state.add_sent:
            permitted.add(("labeled", "implementation-ready"))
        if state and state.remove_sent:
            permitted.add(("unlabeled", "review-ready"))
        observed_receipts: list[int] = []
        labels, events = self._labels(plan, number, actor, baseline, permitted, observed_receipts)
        if plan.root.issue != number:
            _, root_events = self._labels(plan, plan.root.issue, actor, baseline, set(), [])
            events.extend(root_events)
        fingerprint = json.dumps(sorted(events), separators=(",", ":"))
        if state and fingerprint == state.owner_events and set(observed_receipts) - set(state.receipts):
            state.receipts = tuple(sorted(set(state.receipts) | set(observed_receipts)))
            self._save(repository, number, state)
        return labels, fingerprint

    def _labels(self, plan: FamilyPlan, number: int, actor: int, baseline: set[tuple[int, int]], permitted: set[tuple[str, str]], receipts: list[int]) -> tuple[set[str], list[tuple]]:
        from .managed_issue_intake import _time

        repository = plan.pair.implementation.canonical_name
        issue = self.github.get_issue_dispatch_snapshot_strict(repository, number, fresh=True)
        if issue.get("id") != plan.member(number).native_id or issue.get("number") != number or issue.get("url", "").casefold() != f"https://api.github.com/repos/{repository}/issues/{number}".casefold() or issue.get("state") != "open" or "pull_request" in issue:
            raise FamilyBlocked("The readiness destination is no longer the admitted native Issue")
        raw = issue.get("labels")
        if not isinstance(raw, list):
            raise ValueError("Native readiness labels are unavailable")
        names = [label.get("name") if isinstance(label, dict) else label for label in raw]
        if any(not isinstance(name, str) or not name for name in names):
            raise ValueError("Native readiness labels are incomplete")
        events = self.github.get_issue_timeline_strict(repository, number)
        if not isinstance(events, list):
            raise ValueError("Native readiness timeline is unavailable")
        external = []
        latest = {}
        seen = set()
        for event in events:
            if not isinstance(event, dict):
                raise ValueError("Native readiness timeline is incomplete")
            kind = event.get("event")
            if kind not in {"labeled", "unlabeled", "closed", "reopened"}:
                continue
            label = event.get("label", {}).get("name")
            if kind in {"labeled", "unlabeled"} and label not in _LABELS:
                continue
            event_id, user = event.get("id"), event.get("actor")
            if type(event_id) is not int or event_id <= 0 or event_id in seen or not isinstance(user, dict) or type(user.get("id")) is not int:
                raise ValueError("Native readiness event identity is unavailable")
            seen.add(event_id)
            stamp = _time(event.get("created_at")).isoformat()
            if label in _LABELS:
                latest[label] = kind
            if (number, event_id) in baseline or user["id"] != actor or (kind, label) not in permitted:
                external.append((number, event_id, kind, label, user["id"], stamp))
            else:
                receipts.append(event_id)
        if any((kind == "labeled") != (label in names) for label, kind in latest.items()):
            raise ValueError("Readiness labels and native event history disagree")
        return {name for name in names if isinstance(name, str)}, external

    def reconcile(self, plan: FamilyPlan, number: int, gate: FamilyAdmission, *, obligation: PendingObligation | None = None) -> None:
        """Execute optional effects only under the existing scheduler's claim."""
        if obligation is None or not is_current_pending_work_claim(obligation):
            raise FamilyBlocked("Readiness effects require their durable pending-work claim")
        repository = plan.pair.implementation.canonical_name
        identity = WorkIdentity(repository, f"issue:{number}", STAGE, gate.generation)
        if obligation.identity != identity:
            raise FamilyBlocked("The pending claim belongs to a different readiness intent")
        pending = get_pending_work_store(repository)
        path = lock_path(repository, self.plans.work.path, STAGE, str(number))
        ensure_lock_directory(path)
        with file_lock(path, reentrant=False):
            retained = pending.get(identity)
            if retained is not None and (obligation is None or not is_current_pending_work_claim(obligation)):
                return
            try:
                self._project(plan, number, gate)
            except FamilyBlocked:
                pending.supersede(identity)
            except Exception as exc:
                pending.ensure_reevaluation(identity, (EFFECT,))
                if isinstance(exc, GitHubRequestError):
                    pending.defer(identity, exc, (EFFECT,))
                else:
                    pending.block(identity, PendingReason.EVALUATION_FAILED, redact_string(str(exc)))
                logger.warning("Readiness label presentation remains pending for {}#{}: {}", repository, number, redact_string(str(exc)))
            else:
                pending.complete_effect(identity, EFFECT)

    def _project(self, plan: FamilyPlan, number: int, gate: FamilyAdmission) -> None:
        repository = plan.pair.implementation.canonical_name
        with self.plans.work._transaction(write=True) as db:
            self._schema(db)
            row = db.execute("SELECT progress FROM managed_readiness_projections WHERE repository=? AND issue=? AND generation=?", (repository.casefold(), number, gate.generation)).fetchone()
        if row is None:
            raise FamilyBlocked("The durable readiness intent is unavailable")
        state: _Progress | None = _Progress(**json.loads(row[0]))
        if state is None or (state.plan, state.generation, state.native_id) != (plan.plan_id, gate.generation, gate.native_id):
            raise FamilyBlocked("The retained readiness projection belongs to different work")
        if state and state.done:
            return
        # A zero actor denotes scheduled intent that has not observed its writer.
        if state and state.actor == 0:
            state = None
        actor = state.actor if state else ManagedIssueProjector(self.github, self.plans.work.path)._actor_id(repository)
        labels, events = self._observe(plan, number, gate, actor, state)
        if state is None:
            # An owner withdrawal before the first projection is authoritative.
            from .managed_issue_intake import _time

            latest = {}
            withdrawn = False
            for subject, _, kind, label, _, stamp in json.loads(events):
                if label in _LABELS:
                    latest[subject] = kind
                elif kind in {"closed", "reopened"}:
                    source = plan.member(subject).source_identity.rsplit(":updated-at=", 1)[-1]
                    withdrawn |= _time(stamp) > _time(source)
            withdrawn |= any(kind == "unlabeled" for kind in latest.values())
            state = _Progress(plan.plan_id, gate.generation, gate.native_id, actor, events, withdrawn)
            self._save(repository, number, state)
        if state.done:
            return

        def observe() -> set[str]:
            labels, events = self._observe(plan, number, gate, actor, state)
            if events != state.owner_events:
                state.done = True
                self._save(repository, number, state)
                raise FamilyBlocked("Owner readiness or lifecycle changes ended this projection")
            return labels

        labels = observe()
        if "implementation-ready" not in labels:
            state.add_sent = True
            self._save(repository, number, state)
            self.github.add_labels(repository, number, ["implementation-ready"])
        labels = observe()
        if "implementation-ready" not in labels:
            raise ValueError("The added readiness label has not been confirmed")
        if "review-ready" in labels:
            state.remove_sent = True
            self._save(repository, number, state)
            self.github.remove_labels(repository, number, ["review-ready"])
        labels = observe()
        if "implementation-ready" not in labels or "review-ready" in labels:
            raise ValueError("The readiness label transition has not been confirmed")
        state.done = True
        self._save(repository, number, state)

    def _save(self, repository: str, number: int, state: _Progress) -> None:
        with self.plans.work._transaction(write=True) as db:
            db.execute("INSERT OR REPLACE INTO managed_readiness_projections VALUES(?,?,?,?)", (repository.casefold(), number, state.generation, json.dumps(asdict(state), sort_keys=True)))


def is_controller_readiness_event(work: WorkStateStore, repository: str, number: int, native_id: int, event: dict) -> bool:
    """A recorded controller effect cannot become a fresh owner submission.

    An unresolved send sharing the owner's account remains ambiguous until
    readback; it cannot positively authorize native work. A later owner action
    after confirmed publication remains a distinct submission.
    """
    with work._transaction() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_readiness_projections'").fetchone():
            return False
        rows = db.execute("SELECT progress FROM managed_readiness_projections WHERE repository=? AND issue=?", (repository.casefold(), number)).fetchall()
    for row in rows:
        state = _Progress(**json.loads(row[0]))
        if state.native_id != native_id or event.get("actor", {}).get("id") != state.actor or event.get("event") != "labeled" or event.get("label", {}).get("name") != "implementation-ready":
            continue
        event_id = event.get("id")
        if event_id in state.receipts:
            return True
        baseline = {(item[0], item[1]) for item in json.loads(state.owner_events)}
        if not state.done and state.add_sent and (number, event_id) not in baseline:
            return True
    return False


class ManagedReadinessHandler:
    def __init__(self, github: GitHubClient, repository: str) -> None:
        self.github, self.repository = github, repository

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        identity = obligation.identity
        if identity.repository != self.repository or identity.stage != STAGE or not identity.entity.startswith("issue:"):
            return StageOutcome(superseded=True)
        try:
            number = int(identity.entity.split(":", 1)[1])
            plans = ManagedFamilyStore()
            plan = plans.for_issue(self.repository, number)
            if plan is None:
                return StageOutcome(superseded=True)
            gate = family_gates(self.github, plan, store=plans)[number]
            if gate.status == "deferred":
                if isinstance(gate.failure, GitHubRequestError):
                    return StageOutcome(error=gate.failure)
                return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=gate.reason)
            if not gate.eligible or gate.generation != identity.revision:
                return StageOutcome(superseded=True)
            ManagedReadinessProjection(self.github, plans).reconcile(plan, number, gate, obligation=obligation)
            return StageOutcome()
        except Exception as exc:
            return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=redact_string(str(exc)))

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        return self.dispatch(obligation)
