"""Optional native readiness presentation for an already admitted generation."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime

from .github_pending_work import PendingObligation, PendingReason, StageOutcome, WorkIdentity, get_pending_work_store, is_current_pending_work_claim, repository_ownership_key
from .logger_config import get_logger
from .managed_family import FamilyBlocked, FamilyDeferred, FamilyPlan, ManagedFamilyStore
from .managed_family_admission import FamilyAdmission, family_gates, parent_presentation
from .managed_issue_projection import ManagedIssueProjector, _definitely_refused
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
    done: bool = False  # Retires mutating presentation, not effect attribution.
    add_sent: bool = False  # An unresolved possible add survives retirement.
    remove_sent: bool = False
    receipts: tuple[int, ...] = ()


def _presentable(gate: FamilyAdmission) -> bool:
    return gate.eligible or (gate.status == "tracking" and gate.generation.startswith("spec-adopted:"))


def _current(github: GitHubClient, plans: ManagedFamilyStore, plan: FamilyPlan, number: int) -> FamilyAdmission:
    gate = family_gates(github, plan, store=plans)[number]
    return parent_presentation(plans.work, plan, gate)


class ManagedReadinessProjection:
    def __init__(self, github: GitHubClient, plans: ManagedFamilyStore | None = None) -> None:
        self.github = github
        self.plans = plans or ManagedFamilyStore()

    def schedule(self, plan: FamilyPlan, number: int, gate: FamilyAdmission) -> None:
        """Persist presentation intent only; the producer never performs label I/O."""
        repository = plan.pair.implementation.canonical_name
        if not _presentable(gate) or (gate.plan_id, gate.native_id) != (plan.plan_id, plan.member(number).native_id):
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

    def retain_admission(self, repository: str, request: str, token: str, snapshot: dict, stamp: datetime) -> None:
        """Retain the held native admission boundary without outbound I/O."""
        labels = snapshot.get("labels")
        names = [label.get("name") if isinstance(label, dict) else label for label in labels] if isinstance(labels, list) else None
        proof = {"token": token, "stamp": stamp.isoformat(), "revision": snapshot["updated_at"], "labels": sorted({name for name in names if isinstance(name, str)} & _LABELS) if names is not None and all(isinstance(name, str) and name for name in names) else None}
        with self.plans.work._transaction(write=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS managed_readiness_admissions(request TEXT, repository TEXT, issue INTEGER, native_id INTEGER, evidence TEXT NOT NULL, PRIMARY KEY(request,repository,issue))")
            db.execute("INSERT OR IGNORE INTO managed_readiness_admissions VALUES(?,?,?,?,?)", (request, repository.casefold(), snapshot["number"], snapshot["id"], json.dumps(proof, sort_keys=True)))

    def _observe(self, plan: FamilyPlan, number: int, expected: FamilyAdmission, actor: int, state: _Progress | None = None) -> tuple[set[str], str]:
        repository = plan.pair.implementation.canonical_name
        gate = _current(self.github, self.plans, plan, number)
        if gate.status == "deferred":
            if gate.failure is not None:
                raise gate.failure
            raise ValueError(gate.reason)
        if not _presentable(gate) or gate != expected:
            raise FamilyBlocked("The admitted readiness generation is no longer current")
        if ManagedIssueProjector(self.github, self.plans.work.path)._actor_id(repository) != actor:
            raise FamilyBlocked("The readiness writer identity changed")
        owner, repo = repository.split("/")
        native_repo = self.github.api_for(repository, required_permissions={"metadata": "read"}, extra_headers={"Cache-Control": "no-cache"}).repos.get(owner, repo)
        if type(native_repo.get("id")) is not int or native_repo["id"] <= 0 or (native_repo["id"], str(native_repo.get("full_name", "")).casefold()) != (plan.pair.implementation.repository_id, repository.casefold()):
            raise FamilyBlocked("The readiness destination is no longer the admitted repository")
        baseline = {(row[0], row[1]) for row in json.loads(state.owner_events)} if state else set()
        permitted = set()
        if state and state.add_sent and expected.eligible:
            permitted.add(("labeled", "implementation-ready"))
        if state and state.remove_sent:
            permitted.add(("unlabeled", "review-ready"))
        observed_receipts: list[int] = []
        root_events: list[tuple] = []
        if plan.root.issue != number:
            with self.plans.work._transaction() as db:
                rows = db.execute("SELECT progress FROM managed_readiness_projections WHERE repository=? AND issue=?", (repository.casefold(), plan.root.issue)).fetchall()
            own_removals: set[int] = set()
            for row in rows:
                parent = _Progress(**json.loads(row[0]))
                if parent.plan == plan.plan_id and parent.native_id == plan.root.native_id and parent.remove_sent:
                    own_removals.update(parent.receipts)
            _, root_events = self._labels(plan, plan.root.issue, actor, baseline, set(), [], own_removals=own_removals)
        labels, events = self._labels(plan, number, actor, baseline, permitted, observed_receipts, root_events)
        events.extend(root_events)
        fingerprint = json.dumps(sorted(events), separators=(",", ":"))
        if state and fingerprint == state.owner_events and set(observed_receipts) - set(state.receipts):
            state.receipts = tuple(sorted(set(state.receipts) | set(observed_receipts)))
            self._save(repository, number, state)
        return labels, fingerprint

    def _labels(self, plan: FamilyPlan, number: int, actor: int, baseline: set[tuple[int, int]], permitted: set[tuple[str, str]], receipts: list[int], root_events: list[tuple] | None = None, *, own_removals: set[int] | None = None) -> tuple[set[str], list[tuple]]:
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
            if own_removals and event_id in own_removals and (kind, label) == ("unlabeled", "review-ready"):
                continue
            if (number, event_id) in baseline or user["id"] != actor or (kind, label) not in permitted:
                external.append((number, event_id, kind, label, user["id"], stamp))
            else:
                receipts.append(event_id)
        self._submission_history(plan, number, issue, external, root_events)
        if any((kind == "labeled") != (label in names) for label, kind in latest.items()):
            raise ValueError("Readiness labels and native event history disagree")
        return {name for name in names if isinstance(name, str)}, external

    def _submission_history(self, plan: FamilyPlan, number: int, issue: dict, events: list[tuple], root_events: list[tuple] | None = None) -> None:
        """Prove first-read ancestry from admitted evidence, never from latest labels."""
        from .managed_issue_intake import _time, _user

        member = plan.member(number)
        submitted = member.submission
        repository = plan.pair.implementation.canonical_name
        if submitted is None:
            raise ValueError("Readiness presentation awaits attributable original submission evidence")
        prefix = f"managed-family-submission:{plan.request_id}:issue-id={member.native_id}:updated-at="
        if (submitted.repository.casefold(), submitted.issue_number, submitted.native_issue_id) != (repository.casefold(), number, member.native_id) or not submitted.source_identity.startswith(prefix):
            raise FamilyBlocked("The readiness submission evidence belongs to different admitted work")
        cutoff = _time(submitted.source_identity[len(prefix) :])
        with self.plans.work._transaction() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_readiness_admissions'").fetchone()
            retained = db.execute("SELECT native_id,evidence FROM managed_readiness_admissions WHERE request=? AND repository=? AND issue=?", (plan.request_id, repository.casefold(), plan.root.issue)).fetchone() if exists else None
        proof = json.loads(retained[1]) if retained is not None else None
        if proof is not None and retained is not None:
            digest = hashlib.sha256(f"{repository.casefold()}:{proof['token']}".encode()).hexdigest()
            if retained[0] != plan.root.native_id or plan.request_id != "native-issue-submission:" + digest:
                raise FamilyBlocked("Readiness admission belongs to different native work")
            root_submission = plan.root.submission
            root_prefix = f"managed-family-submission:{plan.request_id}:issue-id={plan.root.native_id}:updated-at="
            if root_submission is None or root_submission.source_identity != root_prefix + proof["revision"]:
                raise FamilyBlocked("Readiness admission differs from the retained root revision")
        stamps = [_time(event[5]) for event in events]
        if stamps != sorted(stamps):
            raise ValueError("Readiness submission chronology is unavailable")
        if number == plan.root.issue and plan.request_id.startswith("native-issue-submission:"):
            owner = _user(issue.get("user"))
            if owner is None:
                raise ValueError("The admitted native submission owner is unavailable")

            def request(token: str) -> str:
                digest = hashlib.sha256(f"{repository.casefold()}:{token}".encode()).hexdigest()
                return "native-issue-submission:" + digest

            anchors = [index for index, event in enumerate(events) if event[2] == "labeled" and event[4] == owner and request(f"{member.native_id}:event:{event[1]}:{owner}") == plan.request_id]
            if len(anchors) == 1:
                anchor = anchors[0]
                if cutoff > stamps[anchor]:
                    raise ValueError("The native submission event does not cover its admitted revision")
                if any(index != anchor and stamp == stamps[anchor] for index, stamp in enumerate(stamps)):
                    raise ValueError("Native readiness history at the submission timestamp awaits exact submission ancestry")
                if anchor != len(events) - 1:
                    raise FamilyBlocked("A later native readiness or lifecycle action superseded this presentation")
                return
            if request(f"{member.native_id}:opened:{owner}") != plan.request_id or cutoff != _time(issue.get("created_at")):
                raise ValueError("The exact admitted native submission event is unavailable")
            if proof is not None and proof["labels"] is not None:
                # Opening labels are held admission evidence. Native creation
                # and its initial label timeline may have different timestamps.
                # A remove/re-add or any other action is never folded away.
                names = set(proof["labels"])
                if len(events) > len(names) or any(event[2] != "labeled" or event[3] not in names or event[4] != owner for event in events):
                    raise FamilyBlocked("Opening readiness history contains a different owner action")
                if {event[3] for event in events} != names:
                    raise ValueError("The held opening labels await their native timeline evidence")
                if any(stamp < cutoff for stamp in stamps):
                    raise ValueError("Opening readiness chronology is unavailable")
                return
            raw_labels = issue.get("labels", [])
            current = {label.get("name") if isinstance(label, dict) else label for label in raw_labels} & _LABELS
            if events or current:
                raise ValueError("Opened readiness history lacks held admission label evidence")
        if number != plan.root.issue:
            # The authenticated parent submission covers the frozen child
            # revision, including a label that was that revision's last edit.
            # _observe already validated this exact parent history. This also
            # recovers historical plans without inventing admission evidence.
            parent_anchors = [event for event in root_events or () if event[2] == "labeled" and "native-issue-submission:" + hashlib.sha256(f"{repository.casefold()}:{plan.root.native_id}:event:{event[1]}:{event[4]}".encode()).hexdigest() == plan.request_id]
            boundary = _time(parent_anchors[0][5]) if len(parent_anchors) == 1 else None
            # An opened parent need not have a label event. Its held opening
            # evidence supplies the boundary only after _observe validates the
            # exact root, current owner, opening request and unchanged history.
            if boundary is None and root_events is not None and proof is not None and isinstance(proof["labels"], list) and proof["token"].startswith(f"{plan.root.native_id}:opened:") and _time(proof["stamp"]) == _time(proof["revision"]):
                boundary = _time(proof["stamp"])
            if boundary is not None and cutoff < boundary:
                if any(stamp > cutoff for stamp in stamps):
                    raise FamilyBlocked("Child readiness changed after its admitted revision")
                return
        # Explicit submissions and historical children have no proven boundary.
        # Only history strictly preceding their retained revision is proven
        # ancestral. Do not guess whether equal/later history was admitted.
        if any(stamp >= cutoff for stamp in stamps):
            raise ValueError("Readiness history awaits exact submission ancestry at the admitted revision")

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
                # Retire only this generation's presentation intent. Dispatch
                # and the owner's fresh submission retain their existing owners.
                with self.plans.work._transaction(write=True) as db:
                    row = db.execute("SELECT progress FROM managed_readiness_projections WHERE repository=? AND issue=? AND generation=?", (repository.casefold(), number, gate.generation)).fetchone()
                    if row is not None:
                        stopped = _Progress(**json.loads(row[0]))
                        stopped.done = True
                        db.execute("UPDATE managed_readiness_projections SET progress=? WHERE repository=? AND issue=? AND generation=?", (json.dumps(asdict(stopped), sort_keys=True), repository.casefold(), number, gate.generation))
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
            # Only proven ancestry reaches this baseline. A historical label
            # withdrawal still must not be undone by the presentation layer.
            latest = {}
            for subject, _, kind, label, _, _ in json.loads(events):
                if label in _LABELS:
                    latest[subject] = kind
            withdrawn = any(kind == "unlabeled" for kind in latest.values())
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

        target = "implementation-ready" if gate.eligible else "spec-adopted"
        labels = observe()
        if not gate.eligible and "review-ready" not in labels and not state.remove_sent:
            raise FamilyBlocked("No submitted parent label remains")
        if target not in labels:
            prior_possible_add = state.add_sent
            state.add_sent = True
            self._save(repository, number, state)
            try:
                self.github.add_labels(repository, number, [target])
            except Exception as exc:
                if _definitely_refused(exc):
                    # A definite refusal settles this send only. Never erase
                    # the ambiguity of an earlier possible send in this intent.
                    state.add_sent = prior_possible_add
                    self._save(repository, number, state)
                raise
        labels = observe()
        if target not in labels:
            raise ValueError("The added readiness label has not been confirmed")
        if "review-ready" in labels:
            state.remove_sent = True
            self._save(repository, number, state)
            self.github.remove_labels(repository, number, ["review-ready"])
        labels = observe()
        if target not in labels or "review-ready" in labels:
            raise ValueError("The readiness label transition has not been confirmed")
        state.done = True
        self._save(repository, number, state)

    def _save(self, repository: str, number: int, state: _Progress) -> None:
        with self.plans.work._transaction(write=True) as db:
            db.execute("INSERT OR REPLACE INTO managed_readiness_projections VALUES(?,?,?,?)", (repository.casefold(), number, state.generation, json.dumps(asdict(state), sort_keys=True)))


def _indistinguishable_add(state: _Progress, number: int, event_id: int, timeline: list[dict]) -> bool:
    """Exclude the possible add's label epoch, while allowing proven later input."""
    from .managed_issue_intake import _time

    try:
        baseline = {row[1]: row for row in json.loads(state.owner_events) if row[0] == number}
        if event_id in baseline:
            return False
        history: list[tuple[int, str, str | None, int, datetime]] = []
        positions: dict[int, int] = {}
        for item in timeline:
            kind = item.get("event")
            label = item.get("label", {}).get("name")
            if kind not in {"labeled", "unlabeled", "closed", "reopened"} or kind in {"labeled", "unlabeled"} and label not in _LABELS:
                continue
            key, actor = item.get("id"), item.get("actor")
            if type(key) is not int or key <= 0 or key in positions or not isinstance(actor, dict):
                return True
            actor_id = actor.get("id")
            if type(actor_id) is not int or actor_id <= 0:
                return True
            stamp = _time(item.get("created_at"))
            positions[key] = len(history)
            history.append((key, kind, label, actor_id, stamp))
        if [row[4] for row in history] != sorted(row[4] for row in history):
            return True
        for key, row in baseline.items():
            if key not in positions or history[positions[key]][1:] != (row[2], row[3], row[4], _time(row[5])):
                return True
        boundary = max((positions[key] for key in baseline), default=-1)
        selected = positions.get(event_id, -1)
        candidates = [index for index, row in enumerate(history) if index > boundary and row[1:4] == ("labeled", "implementation-ready", state.actor)]
        if not candidates or selected < candidates[0]:
            return True
        first = candidates[0]
        # Same-account authorship cannot identify this first possible effect.
        # A subsequent native removal and strictly later re-add establish a new
        # label epoch that the retired add must not suppress.
        return not any(row[1:3] == ("unlabeled", "implementation-ready") and history[first][4] <= row[4] < history[selected][4] for row in history[first + 1 : selected])
    except (FamilyDeferred, ValueError, TypeError, KeyError, IndexError, AttributeError):
        return True


def is_controller_readiness_event(work: WorkStateStore, repository: str, number: int, native_id: int, event: dict, *, timeline: list[dict]) -> bool:
    """Known receipts and indistinguishable adds cannot authorize owner submission.

    Presentation retirement does not settle a possible send. The complete native
    history can prove a later owner remove/re-add without reissuing any write.
    Missing or ambiguous history retains exclusion only where attribution remains
    indistinguishable from that possible controller effect.
    """
    with work._transaction() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='managed_readiness_projections'").fetchone():
            return False
        rows = db.execute("SELECT progress FROM managed_readiness_projections WHERE repository=? AND issue=?", (repository.casefold(), number)).fetchall()
    for row in rows:
        state = _Progress(**json.loads(row[0]))
        if state.generation.startswith("spec-adopted:") or state.native_id != native_id or event.get("actor", {}).get("id") != state.actor or event.get("event") != "labeled" or event.get("label", {}).get("name") != "implementation-ready":
            continue
        event_id = event.get("id")
        if type(event_id) is not int or event_id <= 0:
            return True
        if event_id in state.receipts:
            return True
        if state.add_sent and _indistinguishable_add(state, number, event_id, timeline):
            return True
    return False


class ManagedReadinessHandler:
    def __init__(self, github: GitHubClient, repository: str) -> None:
        self.github, self.repository = github, repository_ownership_key(repository)

    def dispatch(self, obligation: PendingObligation) -> StageOutcome:
        identity = obligation.identity
        try:
            if repository_ownership_key(identity.repository) != self.repository or identity.stage != STAGE or not identity.entity.startswith("issue:"):
                return StageOutcome(superseded=True)
            number = int(identity.entity.split(":", 1)[1])
            plans = ManagedFamilyStore()
            plan = plans.for_issue(self.repository, number)
            if plan is None:
                return StageOutcome(superseded=True)
            gate = _current(self.github, plans, plan, number)
            if gate.status == "deferred":
                if isinstance(gate.failure, GitHubRequestError):
                    return StageOutcome(error=gate.failure)
                return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=gate.reason)
            if not _presentable(gate) or gate.generation != identity.revision:
                return StageOutcome(superseded=True)
            ManagedReadinessProjection(self.github, plans).reconcile(plan, number, gate, obligation=obligation)
            return StageOutcome()
        except Exception as exc:
            return StageOutcome(blocked_reason=PendingReason.EVALUATION_FAILED, blocked_error=redact_string(str(exc)))

    def recover(self, obligation: PendingObligation) -> StageOutcome:
        return self.dispatch(obligation)
