"""Cross-connection regressions for candidate decisions and publication-source pins."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest

from auto_coder.specification_candidate_state import CandidateChoice, CandidateIdentity, CandidateStore

A = "a" * 40
B = "b" * 40
P = "c" * 40
SCOPE = ((17, "Retry cancelled jobs.", "submission:17"),)
OPTIONS = ("Keep three attempts to bound the wait.", "Allow five attempts to handle longer outages.")


def identity():
    return CandidateIdentity("spec-binding", "pair-1", "org/specs", 23, A, P, "review-state-a", "delivery-1", SCOPE, "paths/checks/intent-1")


def test_reopened_store_pins_product_source_and_members_before_publication(tmp_path):
    path = tmp_path / "state.db"
    store = CandidateStore(path)
    store.bind_source("pair", "publication", (17, 18), P)
    reopened = CandidateStore(path)
    reopened.bind_source("pair", "publication", (17, 18), P)
    with pytest.raises(ValueError, match="already binds"):
        reopened.bind_source("pair", "publication", (17,), P)
    with pytest.raises(ValueError, match="already binds"):
        reopened.bind_source("pair", "publication", (17, 18), A)
    assert store.source("pair", "publication") == ((17, 18), P)
    assert store.source("other-pair", "publication") is None
    assert store.source("pair", "unbound") is None


def test_replayed_delivery_after_a_b_a_cannot_decide_or_answer_for_returned_head(tmp_path):
    path = tmp_path / "review.sqlite3"
    worker = CandidateStore(path)
    original = identity()
    old = worker.observe(original)
    assert worker.record(old, "choice", "Which limit should apply?", options=OPTIONS)
    second = CandidateStore(path)
    changed = replace(original, head_sha=B, observation_revision="state-b", delivery_id="delivery-2")
    review_b = second.observe(changed)
    assert second.record_repair(review_b, "REQ-001 has a broken acceptance reference.", {17: "Amended candidate"})
    with pytest.raises(ValueError, match="Superseded"):
        worker.observe(original)
    returned = worker.observe(replace(original, delivery_id="delivery-3"))
    assert not worker.choose(old, OPTIONS[0], "owner-comment:123")
    assert not second.record(old, "ready", "")
    assert not second.ready(returned)
    assert not second.choose(returned, OPTIONS[0], "owner-comment:123")
    assert second.record(returned, "ready", "All current requirements passed.")
    assert [(r.ticket.identity.head_sha, r.status, r.findings) for r in worker.history(original.binding_id)] == [
        (A, "choice", "Which limit should apply?"),
        (B, "repair", "REQ-001 has a broken acceptance reference."),
        (A, "ready", "All current requirements passed."),
    ]


@pytest.mark.parametrize(
    "changed",
    [
        {"pair_identity": "different-pair"},
        {"members": ((17, "Retry cancelled jobs.", "new-owner-choice"),)},
        {"product_sha": B},
        {"repository": "org/other-specs"},
        {"inputs_digest": "check-failed"},
    ],
)
def test_different_review_inputs_never_reuse_ready(tmp_path, changed):
    store = CandidateStore(tmp_path / "state.db")
    original = identity()
    old = store.observe(original)
    assert store.record(old, "ready", "")
    current = store.observe(replace(original, **changed))
    assert current != old
    assert not store.ready(current)
    assert not store.ready(old)
    assert not store.record(old, "ready", "")
    store.invalidate(current.identity.binding_id)
    recovered = store.observe(current.identity)
    assert recovered != current
    assert not store.record(current, "ready", "")
    assert store.status(recovered) is None


def test_racing_owner_choices_and_delayed_reviews_never_grant_readiness(tmp_path):
    path = tmp_path / "state.db"
    store = CandidateStore(path)
    old = store.observe(identity())
    assert store.record(old, "choice", "Choose a retry limit", options=OPTIONS)
    assert not store.record(old, "ready", "late pass")
    assert not store.choose(old, "AI invented a third option", "owner-comment:1")
    barrier = Barrier(2)

    def reply(index):
        other = CandidateStore(path)
        barrier.wait(timeout=15)
        return other.choose(old, OPTIONS[index], f"owner-comment:{index}")

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reply, [0, 1]))
    assert results.count(True) == 1
    index = results.index(True)
    before_review = CandidateStore(path)
    selected = before_review.observe(identity())
    assert selected != old
    assert before_review.status(selected) == "chosen"
    assert before_review.choice(selected) == CandidateChoice(OPTIONS[index], f"owner-comment:{index}")
    assert not before_review.ready(selected)
    assert not before_review.record(old, "ready", "stale pre-choice pass")
    assert before_review.record_repair(selected, "Apply the owner-selected limit.", {17: "Apply the selected limit"})
    amended = before_review.observe(replace(identity(), head_sha=B, delivery_id="delivery-new", observation_revision="state-b"))
    assert before_review.choice(amended) is None
    assert before_review.record(amended, "choice", "Another choice", options=OPTIONS)
    assert not before_review.choose(amended, OPTIONS[index], f"owner-comment:{index}")
    history = before_review.history(old.identity.binding_id)
    assert history[0].options == OPTIONS
    assert history[1].choice == CandidateChoice(OPTIONS[index], f"owner-comment:{index}")
    assert history[1].status == "repair"


def test_draft_decision_recovery_and_scope_change_before_any_pr_exists(tmp_path):
    path = tmp_path / "state.db"
    store = CandidateStore(path)
    assert store.draft_choice("pair", "attempt", "scope-a") is None
    request = store.offer_draft_choice("pair", "attempt", "scope-a", "Choose limit", OPTIONS)
    other = CandidateStore(path)
    assert other.offer_draft_choice("pair", "attempt", "scope-a", "Choose limit", OPTIONS) == request
    assert not other.choose_draft(request, "scope-b", OPTIONS[0], "comment:1")
    assert not other.choose_draft(request, "scope-a", "third option", "comment:1")
    assert other.choose_draft(request, "scope-a", OPTIONS[1], "comment:2")
    assert store.choose_draft(request, "scope-a", OPTIONS[1], "comment:2")
    assert not store.choose_draft(request, "scope-a", OPTIONS[0], "comment:3")
    assert CandidateStore(path).draft_choice("pair", "attempt", "scope-a") == CandidateChoice(OPTIONS[1], "comment:2")
    assert store.draft_choice("pair", "attempt", "scope-b") is None
    assert not store.choose_draft(request, "scope-a", OPTIONS[1], "comment:2")
    assert store.draft_choice("pair", "attempt", "scope-a") is None
    again = other.offer_draft_choice("pair", "attempt", "scope-a", "Choose limit", OPTIONS)
    assert again != request
    assert not store.choose_draft(again, "scope-a", OPTIONS[1], "comment:2")
    assert not store.choose_draft(request, "scope-a", OPTIONS[1], "comment:4")
    assert store.choose_draft(again, "scope-a", OPTIONS[0], "comment:4")

    # A reply to the draft must never be replayed to authorize a PR decision.
    review = store.observe(identity())
    assert store.record(review, "choice", "Pick the material repair", options=OPTIONS)
    assert not store.choose(review, OPTIONS[0], "comment:4")
    assert store.choose(review, OPTIONS[0], "comment:5")
    assert store.choose(review, OPTIONS[0], "comment:5")


def test_repair_payload_and_verdict_are_atomic_and_fenced_on_reopen(tmp_path):
    path = tmp_path / "state.db"
    store = CandidateStore(path)
    identity_a = replace(identity(), members=(*SCOPE, (19, "Keep retries bounded.", "submission:19")))
    ticket = store.observe(identity_a)
    findings = "Fix the linked acceptance scenario."
    docs = {17: "Part one\r\nREQ-001: 三回\n", 19: "Part two\n"}

    # A failed payload write must not leave a durable verdict that cannot resume.
    with sqlite3.connect(path) as db:
        db.execute("CREATE TRIGGER fail_payload BEFORE INSERT ON candidate_repairs BEGIN SELECT RAISE(ABORT, 'disk failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="disk failure"):
        store.record_repair(ticket, findings, docs)
    assert store.status(ticket) is None and store.pending_repair(ticket) is None
    with sqlite3.connect(path) as db:
        db.execute("DROP TRIGGER fail_payload")

    with pytest.raises(ValueError, match="complete"):
        store.record_repair(ticket, findings, {17: docs[17]})
    assert store.record_repair(ticket, findings, docs)
    reopened = CandidateStore(path)
    assert reopened.status(ticket) == "repair" and reopened.pending_repair(ticket) == (findings, docs)
    assert reopened.record_repair(ticket, findings, dict(reversed(docs.items())))
    assert not reopened.record_repair(ticket, findings, {**docs, 19: "a fresh AI answer"})
    assert not reopened.record_repair(ticket, "different finding", docs)
    assert not reopened.record(ticket, "ready", "")
    assert reopened.pending_repair(replace(ticket, identity=replace(identity_a, product_sha=B))) is None
    assert reopened.pending_repair(ticket) == (findings, docs)

    changed = reopened.observe(replace(identity_a, head_sha=B, delivery_id="b", observation_revision="b"))
    returned = reopened.observe(replace(identity_a, delivery_id="a-again"))
    assert all(store.pending_repair(t) is None for t in (ticket, changed, returned))
    assert not store.record_repair(ticket, findings, docs)


def test_initial_amendment_commit_is_immutable_after_restart(tmp_path):
    path = tmp_path / "state.db"
    CandidateStore(path).bind_amendment("binding", A)
    reopened = CandidateStore(path)
    with pytest.raises(ValueError, match="Initial amendment publication changed"):
        reopened.bind_amendment("binding", B)
    reopened.bind_amendment("binding", A)
