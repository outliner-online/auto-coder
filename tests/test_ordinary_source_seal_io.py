"""Optional App source sealing must not hold the repo lock or undo confirmation."""

import copy
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

import httpx
import pytest

from auto_coder import ordinary_source_birth as producer
from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.github_app_reviewer import GitHubAppReviewer
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_ordinary_repair_provenance import canonical  # noqa: F401
from tests.test_ordinary_source_birth import births, publisher_birth, reserve  # noqa: F401
from tests.test_scoped_review_followup import PR, REPO


@dataclass
class SealProbe:
    mode: str = "normal"
    reads: int = 0
    confirmations: int = 0
    ledger: object = None
    confirmation: dict = field(default_factory=dict)
    on_read: object = None
    publications: list = field(default_factory=list)


@pytest.fixture
def seal_probe(monkeypatch):
    probe = SealProbe()
    confirm = producer.confirm_publication_intent
    canonical_confirm = CanonicalPRBlockerLedger.confirm_publication_intent
    publish = GitHubAppReviewer.publish

    def published(publisher, *args, **kwargs):
        result = publish(publisher, *args, **kwargs)
        probe.publications.append(result)
        return result

    def counted(ledger, *args, **kwargs):
        probe.confirmations += 1
        return canonical_confirm(ledger, *args, **kwargs)

    def observed(ledger, metadata_reader, **confirmation):
        probe.ledger, probe.confirmation = ledger, confirmation

        def optional_read():
            probe.reads += 1
            retained = ledger.get_publication_intent(confirmation["api_origin"], REPO, PR, confirmation["intent_id"])
            assert retained.status == "CONFIRMED"
            if probe.mode == "timeout":
                raise httpx.ReadTimeout("private optional response must never leak")
            if probe.mode == "http-503":
                httpx.Response(503, text="private optional response must never leak", request=httpx.Request("GET", "https://api.github.com/offline")).raise_for_status()
            if probe.mode == "malformed":
                return []
            if probe.mode == "parse":
                return httpx.Response(200, text="{invalid private response", request=httpx.Request("GET", "https://api.github.com/offline")).json()
            live = metadata_reader()
            if probe.on_read is not None:
                return probe.on_read(live)
            return live

        return confirm(ledger, optional_read, **confirmation)

    monkeypatch.setattr(CanonicalPRBlockerLedger, "confirm_publication_intent", counted)
    monkeypatch.setattr(producer, "confirm_publication_intent", observed)
    monkeypatch.setattr(GitHubAppReviewer, "publish", published)
    return probe


@pytest.mark.parametrize("mode", ["timeout", "http-503", "malformed", "parse"])
def test_optional_http_failure_keeps_real_app_publication_confirmed_and_recoverable(seal_probe, request, mode):
    logs = []
    sink = producer.logger.add(lambda message: logs.append(str(message)), level="DEBUG")
    seal_probe.mode = mode
    try:
        produced, _observations = request.getfixturevalue("publisher_birth")
    finally:
        producer.logger.remove(sink)
    assert seal_probe.publications[-1].success and not seal_probe.publications[-1].pending_receipt
    assert "private optional response must never leak" not in "\n".join(logs) + repr(seal_probe.publications)
    _run, _old, _new, _wham, github, _incarnation = produced
    row = births()["ordinary-publication"]
    assert row["seal"] is None and "sealed_revision" not in row
    ledger = seal_probe.ledger
    intent = ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    assert intent.status == "CONFIRMED" and intent.source_provenance.roots
    assert seal_probe.confirmations == 1 and seal_probe.reads == 1
    seal_probe.mode = "normal"
    recovered = github._ordinary_publisher._recover_publication_intent(REPO, PR, intent.intent_id, intent.blocker_ids, "offline", ledger)
    assert recovered.success and not recovered.pending_receipt
    assert births()["ordinary-publication"]["seal"] is not None
    assert seal_probe.confirmations == 1 and seal_probe.reads == 2
    assert github._ordinary_posts == []


@pytest.mark.usefixtures("_use_real_sleep")
def test_other_repo_worker_gets_state_lock_while_same_owner_stays_excluded(seal_probe, request):
    import threading

    owner = ImplementationOwner("issue", 9)
    waiting = threading.Event()
    workers = []
    with ThreadPoolExecutor(max_workers=2) as executor:

        def read(live):
            slots = ImplementationSlotRepository(REPO, 1)

            def other_slot():
                with slots._state_lock():
                    return slots._read()

            def same_owner():
                waiting.set()
                with slots.serialize(owner):
                    return True

            shared = executor.submit(other_slot)
            serialized = executor.submit(same_owner)
            workers.append(serialized)
            assert waiting.wait(2)
            assert shared.result(timeout=2)
            assert not serialized.done(), "The same owner escaped publication serialization"
            return live

        seal_probe.on_read = read
        request.getfixturevalue("publisher_birth")
        assert workers[0].result(timeout=2)
    assert births()["ordinary-publication"]["seal"] is not None


def test_exact_sealed_replay_is_local_without_canonical_or_slot_churn(seal_probe, request):
    produced, _observations = request.getfixturevalue("publisher_birth")
    _run, _old, _new, _wham, github, _incarnation = produced
    slots = ImplementationSlotRepository(REPO, 1)
    before = slots.storage_path.read_bytes()
    canonical = seal_probe.ledger.get_snapshot("https://api.github.com", REPO, PR, require_retained_state=True)
    for _replay in range(2):
        result = github._ordinary_publisher._recover_publication_intent(REPO, PR, "ordinary-publication", tuple(root.blocker_id for root in seal_probe.confirmation["source_provenance"].roots), "offline", seal_probe.ledger)
        assert result.success and not result.pending_receipt
    assert seal_probe.reads == 1 and seal_probe.confirmations == 1
    assert slots.storage_path.read_bytes() == before
    assert seal_probe.ledger.get_snapshot("https://api.github.com", REPO, PR, require_retained_state=True) == canonical


@pytest.mark.parametrize("change", ["head", "base", "repository", "pr", "closed", "run", "incarnation", "epoch", "missing-birth", "old-birth", "revision", "coverage", "canonical", "intent"])
def test_post_read_changed_evidence_never_seals_or_rewrites_enrollment(seal_probe, request, change):
    after_read = []

    def read(live):
        slots = ImplementationSlotRepository(REPO, 1)
        owner = ImplementationOwner("issue", 9)
        if change in {"head", "base"}:
            live[change]["sha"] = "c" * 40
        elif change == "repository":
            live["head"]["repo"]["full_name"] = "other/repository"
        elif change == "pr":
            live["number"] = PR + 1
        elif change == "closed":
            live["state"] = "closed"
        elif change == "run":
            from auto_coder.cloud_run import CloudRunRepository

            runs = CloudRunRepository(REPO)
            run = runs.list_all()[0]
            run.launch_identity = "changed-launch"
            runs.save(run)
        elif change == "epoch":
            from auto_coder.pr_review_cycle import PrReviewCycleRepository

            cycle = PrReviewCycleRepository(REPO)
            cycle.mark_closed(PR)
            cycle.mark_reopened(PR)
        elif change == "coverage":
            reserve(slots.owner_incarnation(owner), "during-optional-read")
        elif change in {"canonical", "intent"}:
            db = seal_probe.ledger._connect()
            try:
                if change == "canonical":
                    db.execute("UPDATE blockers SET required_correction_outcome='changed canonical obligation'")
                else:
                    db.execute("UPDATE publication_intents SET payload_hash='changed retained intent' WHERE intent_id='ordinary-publication'")
                db.commit()
            finally:
                db.close()
        else:
            with slots._state_lock():
                records = slots._read()
                row = records[owner.key][CodexWorkAccounting._FIELD][producer.FIELD]["ordinary-publication"]
                if change == "incarnation":
                    records[owner.key]["incarnation"] = "changed-incarnation"
                elif change == "missing-birth":
                    records[owner.key][CodexWorkAccounting._FIELD][producer.FIELD].clear()
                elif change == "old-birth":
                    row["snapshot"]["context"]["validation_snapshot"] = "different-old-source"
                    row["revision"] = producer.digest(row["snapshot"])
                else:
                    row["revision"] = "0" * 64
                slots._write(records)
        after_read.append(slots.storage_path.read_bytes())
        return live

    seal_probe.on_read = read
    produced, _observations = request.getfixturevalue("publisher_birth")
    _run, _old, _new, _wham, github, _incarnation = produced
    row = births().get("ordinary-publication")
    assert row is None or row["seal"] is None
    assert ImplementationSlotRepository(REPO, 1).storage_path.read_bytes() == after_read[0]
    assert seal_probe.ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication").status == "CONFIRMED"
    assert seal_probe.reads == seal_probe.confirmations == 1
    assert github._ordinary_posts == []


@pytest.mark.usefixtures("_use_real_sleep")
def test_demonstrably_irrelevant_other_owner_progress_is_retained_and_allows_seal(seal_probe, request):
    from auto_coder.cloud_run import CloudRun, CloudRunRepository

    other = ImplementationOwner("issue", 10)
    recorded = []
    with ThreadPoolExecutor(max_workers=1) as worker:

        def read(live):
            def reserve_other():
                slots = ImplementationSlotRepository(REPO, 2)
                assert slots.reserve(other)
                incarnation = slots.establish_incarnation(other)
                CodexWorkAccounting(slots).initialize_fresh(other, incarnation)
                assert slots.record_implementation_pr(other, PR + 1)
                CloudRunRepository(REPO).save(CloudRun(REPO, 10, 1, "codex-cloud", task_id="task_e_other", launch_identity="other-launch", publication_head_repository=REPO, publication_head_ref="other-branch", pull_request_numbers=[PR + 1]))
                return slots._read()[other.key]

            recorded.append(worker.submit(reserve_other).result(timeout=3))
            return live

        seal_probe.on_read = read
        request.getfixturevalue("publisher_birth")
    assert births()["ordinary-publication"]["seal"] is not None
    assert ImplementationSlotRepository(REPO, 2)._read()[other.key] == recorded[0]
    assert seal_probe.confirmations == seal_probe.reads == 1


@pytest.mark.parametrize("change", ["missing-source", "review", "author", "attachment", "missing-root", "duplicate-root"])
def test_different_sealed_witness_never_reopens_or_rewrites_authority(seal_probe, request, change):
    request.getfixturevalue("publisher_birth")
    before = ImplementationSlotRepository(REPO, 1).storage_path.read_bytes()
    canonical = seal_probe.ledger.get_snapshot("https://api.github.com", REPO, PR, require_retained_state=True)
    confirmation = copy.deepcopy(seal_probe.confirmation)
    source = confirmation["source_provenance"]
    if change == "missing-source":
        source = None
    elif change == "review":
        source = replace(source, review_revision="different-native-review")
    elif change == "author":
        source = replace(source, author_id=8)
    elif change == "attachment":
        source = replace(source, roots=(replace(source.roots[0], body_sha256="c" * 64, updated_at="2026-02-01T00:00:00Z"), *source.roots[1:]))
    elif change == "missing-root":
        source = replace(source, roots=source.roots[:1])
    else:
        source = replace(source, roots=(*source.roots, source.roots[0]))
    confirmation["source_provenance"] = source
    assert producer.confirm_publication_intent(seal_probe.ledger, lambda: pytest.fail("A sealed witness performed optional HTTP"), **confirmation) == canonical
    assert seal_probe.reads == seal_probe.confirmations == 1
    assert ImplementationSlotRepository(REPO, 1).storage_path.read_bytes() == before
    assert seal_probe.ledger.get_snapshot("https://api.github.com", REPO, PR, require_retained_state=True) == canonical


@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("change", ["body", "timestamp"])
def test_real_app_changed_attachment_keeps_exact_original_source_witness(seal_probe, request, monkeypatch, sealed, change):
    from auto_coder.github_app_reviewer import _REVIEW_ATTACHMENT_NOTE_END, _REVIEW_ATTACHMENT_NOTE_START, GitHubAppReviewer

    if not sealed:
        seal_probe.mode = "timeout"
    produced, _observations = request.getfixturevalue("publisher_birth")
    _run, _old, _new, _wham, github, _incarnation = produced
    before = births()
    intent = seal_probe.ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    original = GitHubAppReviewer._request

    def changed(self, method, route, *args, **kwargs):
        response = original(self, method, route, *args, **kwargs)
        if method == "GET" and "/reviews/501/comments?" in route:
            roots = response.json()
            if change == "body":
                roots[0]["body"] += _REVIEW_ATTACHMENT_NOTE_START + "Different controller attachment" + _REVIEW_ATTACHMENT_NOTE_END
            roots[0]["updated_at"] = "2026-02-01T00:00:00Z"
            return httpx.Response(200, json=roots, request=response.request)
        return response

    monkeypatch.setattr(GitHubAppReviewer, "_request", changed)
    seal_probe.mode = "normal"
    result = github._ordinary_publisher._recover_publication_intent(REPO, PR, intent.intent_id, intent.blocker_ids, "offline", seal_probe.ledger)
    assert result.success is (change == "timestamp") and not result.pending_receipt
    assert births() == before
    assert seal_probe.reads == seal_probe.confirmations == 1
    assert seal_probe.ledger.get_publication_intent("https://api.github.com", REPO, PR, intent.intent_id) == intent


def test_canonical_confirmation_failure_is_not_swallowed_as_optional_evidence(seal_probe, request):
    from auto_coder.canonical_pr_blocker_ledger import BlockerPersistenceError

    request.getfixturevalue("publisher_birth")
    confirmation = {**seal_probe.confirmation, "intent_id": "missing-canonical-operation"}
    with pytest.raises(BlockerPersistenceError):
        producer.confirm_publication_intent(seal_probe.ledger, lambda: pytest.fail("Canonical failure performed optional HTTP"), **confirmation)
    assert seal_probe.reads == 1


def test_partial_historical_seal_is_not_repaired_by_recovery(seal_probe, request):
    produced, _observations = request.getfixturevalue("publisher_birth")
    _run, _old, _new, _wham, github, _incarnation = produced
    slots = ImplementationSlotRepository(REPO, 1)
    with slots._state_lock():
        records = slots._read()
        row = records[ImplementationOwner("issue", 9).key][CodexWorkAccounting._FIELD][producer.FIELD]["ordinary-publication"]
        row["seal"] = None  # A retained sealed_revision is not an unsealed birth.
        slots._write(records)
    before = slots.storage_path.read_bytes()
    intent = seal_probe.ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    result = github._ordinary_publisher._recover_publication_intent(REPO, PR, intent.intent_id, intent.blocker_ids, "offline", seal_probe.ledger)
    assert result.success and not result.pending_receipt
    assert slots.storage_path.read_bytes() == before
    assert seal_probe.reads == seal_probe.confirmations == 1


@pytest.mark.parametrize("change", ["missing-membership", "pending"])
def test_closed_birth_cannot_repair_a_lost_canonical_witness(seal_probe, request, change):
    request.getfixturevalue("publisher_birth")
    db = seal_probe.ledger._connect()
    try:
        if change == "missing-membership":
            db.execute("UPDATE publication_intents SET confirmed_roots_json='[]',source_provenance_json='null' WHERE intent_id='ordinary-publication'")
        else:
            db.execute("UPDATE publication_intents SET status='PENDING' WHERE intent_id='ordinary-publication'")
        db.commit()
    finally:
        db.close()
    retained = seal_probe.ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    before = ImplementationSlotRepository(REPO, 1).storage_path.read_bytes()
    with pytest.raises(ValueError, match="no complete canonical confirmation"):
        producer.confirm_publication_intent(seal_probe.ledger, lambda: pytest.fail("Lost sealed closure performed HTTP"), **seal_probe.confirmation)
    assert seal_probe.confirmations == seal_probe.reads == 1
    assert seal_probe.ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication") == retained
    assert ImplementationSlotRepository(REPO, 1).storage_path.read_bytes() == before
