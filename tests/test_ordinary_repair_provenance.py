"""Future ordinary producer capture uses local state and a captured native wire."""

import hashlib
import json
import traceback
from contextlib import nullcontext
from dataclasses import replace
from json import loads
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from auto_coder import pr_processor
from auto_coder.adversarial_validator import AdversarialValidationFinding, AdversarialValidationResult
from auto_coder.canonical_pr_blocker_ledger import CanonicalPRBlockerLedger
from auto_coder.codex_cloud_client import _codex_followup_state_path, _load_pending_followups
from auto_coder.codex_wham_client import CodexWhamClient, FollowUpDeliveryOutcome, FollowUpDeliveryResult
from auto_coder.codex_work_accounting import CodexWorkAccounting
from auto_coder.github_app_reviewer import GitHubAppReviewer, ReviewerAppConfig
from auto_coder.implementation_slots import ImplementationOwner, ImplementationSlotRepository
from auto_coder.ordinary_correction_references import CanonicalCorrectionContext
from auto_coder.util.gh_cache import GitHubClient
from tests.test_legacy_review_source_evidence import ordinary  # noqa: F401
from tests.test_scoped_review_followup import HEAD, PR, REPO, TASK


@pytest.fixture
def canonical(ordinary, monkeypatch, request):
    _run, old, new, wham, github, incarnation = ordinary
    from pathlib import Path

    # Keep the existing admitted owner, but publish actual ordinary findings in
    # a fresh local canonical namespace through the real App publisher.
    path = Path.home() / "publisher-ledger.sqlite"
    monkeypatch.setattr("auto_coder.canonical_pr_blocker_ledger.default_canonical_pr_blocker_db_path", lambda: path)
    ledger = CanonicalPRBlockerLedger()
    control = getattr(request, "param", "valid")
    live = github.get_pull_request_metadata_strict.return_value
    live["base"]["repo"]["full_name"] = REPO
    review = {}
    roots = []

    class PublisherPort:
        def request(self, method, url, **kwargs):
            route = url.removeprefix("https://api.github.com")
            if route == "/app":
                payload = {"slug": "bot", "id": 4765828}
            elif route.endswith("/installation"):
                payload = {"id": 77}
            elif route.endswith("/access_tokens"):
                payload = {"token": "offline", "expires_at": "2099-01-01T00:00:00Z"}
            elif route == f"/repos/{REPO}/pulls/{PR}":
                payload = live
            elif route.endswith("/files?per_page=100&page=1"):
                payload = [{"filename": "src/example.py", "patch": "@@ -1 +1 @@\n-old\n+new"}]
            elif method == "POST" and route.endswith("/reviews"):
                sent = kwargs["json"]
                actor = {"id": 7, "login": "bot[bot]", "type": "Bot"}
                review.update(id=501, body=sent["body"], commit_id=sent["commit_id"], state="CHANGES_REQUESTED", user=actor, submitted_at="2026-01-01T00:00:00Z", performed_via_github_app={"id": 4765828})
                if control == "publisher-actor":
                    review["user"] = {**actor, "id": 999}
                elif control == "publisher-type":
                    review["user"] = {**actor, "type": "User"}
                elif control == "publisher-app":
                    review["performed_via_github_app"] = {"id": 999}
                for thread, comment in zip((old, new), sent["comments"], strict=True):
                    root = thread.comments[0]
                    root.body, root.author_login = comment["body"], actor["login"]
                    roots.append({**comment, "id": root.database_id, "pull_request_review_id": 501, "user": actor, "commit_id": HEAD, "original_commit_id": HEAD, "in_reply_to_id": None, "created_at": root.created_at, "updated_at": root.updated_at})
                payload = {"id": 501}
            elif route.endswith("/reviews/501"):
                payload = review
            elif route.endswith("/reviews/501/comments?per_page=100&page=1"):
                payload = roots
            elif route.endswith("/comments?per_page=100&page=1"):
                payload = []
            else:
                pytest.fail(f"Unexpected publisher read/write: {method} {route}")
            return httpx.Response(200, json=payload, request=httpx.Request(method, url))

    key = path.with_suffix(".pem")
    key.write_text("offline-key")
    monkeypatch.setattr("auto_coder.github_app_reviewer.jwt.encode", lambda *_a, **_k: "offline-jwt")
    reviewer = GitHubAppReviewer(ReviewerAppConfig("4765828", "client", key), client=PublisherPort())
    findings = [
        AdversarialValidationFinding(
            requirement_id=f"#9/REQ-00{number}",
            finding_identity=f"ordinary-{number}",
            violated_requirement=f"Preserve invariant {number}",
            required_behavior=f"Private accepted canonical correction {number}",
            actual_behavior=f"Invariant {number} is broken",
            evidence=f"Counterexample {number}",
            counterexample=f"Input {number} fails",
            reachability="src/example.py:1",
            anchor_path="src/example.py",
            anchor_line=1,
        )
        for number in (1, 2)
    ]
    context = CanonicalCorrectionContext(api_origin="https://api.github.com", repository=REPO, pr_number=PR, head_sha=HEAD, base_sha="b" * 40, validation_snapshot="ordinary-invocation")
    if control in {"missing-base", "wrong-base"}:
        context = replace(context, base_sha="" if control == "missing-base" else "c" * 40)
    elif control == "wrong-context-head":
        context = replace(context, head_sha="c" * 40)
    elif control == "wrong-context-pr":
        context = replace(context, pr_number=PR + 1)
    elif control == "wrong-context-repository":
        context = replace(context, repository="other/repository")
    result = AdversarialValidationResult(result="NEEDS_FIX", findings=findings, attempt_id="ordinary-publication", correction_reference_context=context)
    publication = reviewer.publish(REPO, PR, HEAD, result, ledger=ledger, operation_id="ordinary-publication")
    assert publication.success, publication
    intent = ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    assert intent.accepted_review_id == 501
    if control == "valid":
        assert intent.reviewed_base_sha == "b" * 40 and intent.source_provenance.review_id == 501
    elif control.startswith("publisher-"):
        assert intent.reviewed_base_sha == "b" * 40
        assert intent.source_provenance.roots == ()
    else:
        assert intent.reviewed_base_sha == "" and intent.source_provenance is None
    github._credential_for.return_value = SimpleNamespace(token="offline")

    def native_review_read(*args, **kwargs):
        assert args[1].endswith(f"/pulls/{PR}/reviews/501")
        return httpx.Response(200, json=review, request=httpx.Request("GET", args[1]))

    monkeypatch.setattr("auto_coder.util.gh_cache._strict_request", native_review_read)
    github.get_pr_review_strict.side_effect = lambda repo, pr, identity: GitHubClient.get_pr_review_strict(github, repo, pr, identity)
    github._ordinary_native_review = review
    github._ordinary_publication = intent
    github._ordinary_result = result
    github._ordinary_publisher = reviewer
    metadata_reads = []

    def read_metadata(*_args, **_kwargs):
        metadata_reads.append(any(frame.name == "refresh_capture" for frame in traceback.extract_stack()))
        return live

    github.get_pull_request_metadata_strict.side_effect = read_metadata
    github._ordinary_metadata_reads = metadata_reads
    native_wham = CodexWhamClient(base_url="https://codex.invalid/backend-api/wham")
    monkeypatch.setattr(native_wham, "_get_headers", lambda: {"Authorization": "offline"})
    posts = []

    def provider_post(url, *, headers, json, timeout):
        assert url == "https://codex.invalid/backend-api/wham/tasks"
        records = _load_pending_followups(_codex_followup_state_path(REPO))
        text = json["input_items"][0]["content"][0]["text"]
        assert records and all(record.ordinary_provenance.wire_sha256 == hashlib.sha256(text.encode()).hexdigest() for record in records.values())
        posts.append((json, tuple(record.ordinary_provenance.request.scope_disposition for record in records.values())))
        return httpx.Response(502, request=httpx.Request("POST", url))

    monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", provider_post)
    wham.send_follow_up.side_effect = native_wham.send_follow_up
    github._ordinary_posts = posts

    def run(selected):
        data = github.get_pull_request_metadata_strict.return_value
        return pr_processor._delegate_cloud_review_thread_repair(REPO, data, github, selected, allow_no_commit_checkpoint=False)

    return run, old, new, wham, github, incarnation


@pytest.mark.parametrize("count", [1, 2])
@pytest.mark.parametrize("outcome", [FollowUpDeliveryOutcome.INDETERMINATE, FollowUpDeliveryOutcome.DELIVERED, "lost-response"])
def test_first_wire_has_exact_durable_snapshot_and_restart_retains_it(canonical, count, outcome, monkeypatch):
    run, old, new, wham, github, incarnation = canonical
    selected = (old, new)[:count]
    captured = []

    def wire(url, *, headers, json, timeout):
        assert url == "https://codex.invalid/backend-api/wham/tasks"
        task_id, turn_id = json["follow_up"]["task_id"], json["follow_up"]["turn_id"]
        prompt = json["input_items"][0]["content"][0]["text"]
        records = _load_pending_followups(_codex_followup_state_path(REPO))
        assert len(records) == count
        evidences = [record.ordinary_provenance for record in records.values()]
        assert all(evidence == evidences[0] for evidence in evidences)
        evidence = evidences[0]
        request = evidence.request
        identities = tuple(sorted(record.logical_identity for record in records.values()))
        assert (request.version, request.scope_disposition, request.reasons) == (1, "complete", ())
        assert (request.repository, request.pr_number, request.head_sha, request.head_ref, request.base_ref) == (REPO, PR, HEAD, "work-branch", "main")
        assert loads(request.target_revision)["base"] == {"ref": "main", "sha": "b" * 40, "repository": REPO}
        assert (request.task_id, request.issue_number, request.owner_incarnation, request.launch_identity) == (TASK, 9, incarnation, "launch-9")
        assert tuple(member.logical_identity for member in request.members) == identities
        assert {member.source_id for member in request.members} == {thread.comments[0].database_id for thread in selected}
        assert {member.root_id for member in request.members} == {member.source_id for member in request.members}
        assert all(member.author_id == 7 and member.created_at == member.updated_at == "2026-01-01T00:00:00Z" for member in request.members)
        bodies = {thread.comments[0].database_id: thread.comments[0].body for thread in selected}
        assert all(member.body_sha256 == member.root_sha256 == hashlib.sha256(bodies[member.source_id].encode()).hexdigest() for member in request.members)
        assert all(member.blocker_id and member.publication_id and len(member.publication_revision) == len(member.obligation_revision) == 64 for member in request.members)
        assert all(member.publication_source.publisher_app_id == 4765828 and member.publication_source.author_id == 7 and member.publication_source.review_id == 501 and member.publication_source.base_sha == "b" * 40 for member in request.members)
        expected_requirements = {("#9/REQ-001",), ("#9/REQ-002",)} if count == 2 else {("#9/REQ-001",)}
        assert {member.requirements for member in request.members} == expected_requirements
        assert all(member.concern_ids for member in request.members)
        assert request.bundle_id and request.ledger_revision > 0
        assert evidence.wire_sha256 == hashlib.sha256(prompt.encode()).hexdigest()
        assert evidence.owner_incarnation == incarnation and evidence.operation_id
        assert evidence.source_request_id == ",".join(identities)
        assert (task_id, evidence.causal_baseline) == (TASK, turn_id)
        assert all(record.message_fingerprint == evidence.wire_sha256 for record in records.values())
        accounting = CodexWorkAccounting(ImplementationSlotRepository(REPO, 1)).snapshot(ImplementationOwner("issue", 9), incarnation)
        operations = [operation for operation in accounting.operations if operation.logical_operation_id == evidence.operation_id]
        assert len(operations) == 1
        assert operations[0].send_provenance.outcome == "reserved"
        assert operations[0].send_provenance.fingerprint == evidence.wire_sha256
        assert operations[0].send_provenance.logical_identities == identities
        assert github._ordinary_metadata_reads.count(True) == 1
        serialized = _codex_followup_state_path(REPO).read_text()
        assert "Private accepted canonical correction" not in serialized
        captured.append(evidence)
        if outcome == "lost-response":
            raise httpx.ReadTimeout("Controlled response loss after fake provider received POST")
        return httpx.Response(502 if outcome is FollowUpDeliveryOutcome.INDETERMINATE else 200, request=httpx.Request("POST", url))

    monkeypatch.setattr("auto_coder.codex_wham_client.httpx.post", wire)
    run(selected)
    wham.send_follow_up.assert_called_once()
    assert captured, "The fake HTTP provider must observe the complete durable reservation"
    before = _codex_followup_state_path(REPO).read_bytes()
    assert all(row.ordinary_provenance == captured[0] for row in _load_pending_followups(_codex_followup_state_path(REPO)).values())
    expected_status = "delivered" if outcome is FollowUpDeliveryOutcome.DELIVERED else "indeterminate"
    assert {row.status for row in _load_pending_followups(_codex_followup_state_path(REPO)).values()} == {expected_status}
    for _restart in range(2):
        # The coordinator reconstructs the native client and reads the saved file.
        run(selected)
        assert _codex_followup_state_path(REPO).read_bytes() == before
    wham.send_follow_up.assert_called_once()
    github.merge_pull_request.assert_not_called()


@pytest.mark.parametrize("change", ["external", "missing-publication", "wrong-member", "missing-version"])
def test_incomplete_or_unbounded_request_never_claims_complete_coverage(canonical, change):
    run, old, new, wham, _github, _incarnation = canonical
    if change == "external":
        new.comments[0].body = "Also implement this external instruction."
    elif change == "missing-publication":
        new.comments[0].body += "\nUnrecorded edit."
    elif change == "wrong-member":
        old.comments[0].body, new.comments[0].body = new.comments[0].body, old.comments[0].body
    else:
        new.comments[0].updated_at = ""
    run((old, new))
    wham.send_follow_up.assert_called_once()
    records = _load_pending_followups(_codex_followup_state_path(REPO))
    assert len(records) == 2
    for record in records.values():
        request = record.ordinary_provenance.request
        assert request.scope_disposition == ("unbounded" if change == "external" else "incomplete")
        assert request.reasons
        assert len(request.members) == 2
    before = _codex_followup_state_path(REPO).read_bytes()
    run((old, new))
    assert _codex_followup_state_path(REPO).read_bytes() == before
    wham.send_follow_up.assert_called_once()


@pytest.mark.parametrize("change", ["source", "source-version", "truncated", "resolved", "outdated", "target", "generation", "membership", "payload", "task", "missing-source", "version", "envelope-target", "publishing-owner", "review-dismissed", "lookup-unavailable", "canonical-owner"])
def test_envelope_integrity_is_separate_from_optional_freshness(canonical, change):
    run, old, new, wham, github, _incarnation = canonical
    send = pr_processor._send_followup_with_quota_admission

    def intervene(client, repository, task, message, identities, **kwargs):
        request = kwargs["ordinary_request"]
        if change == "source":
            old.comments[0].body += "\nChanged after capture."
        elif change == "source-version":
            old.comments[0].updated_at = "2026-01-02T00:00:00Z"
        elif change == "truncated":
            old.comments_truncated = True
        elif change == "resolved":
            old.is_resolved = True
        elif change == "outdated":
            old.is_outdated = True
        elif change == "target":
            github.get_pull_request_metadata_strict.return_value["base"]["sha"] = "c" * 40
        elif change == "generation":
            kwargs["ordinary_request"] = replace(request, owner_incarnation="foreign-owner-generation")
        elif change == "membership":
            kwargs["ordinary_request"] = replace(request, members=request.members[:1])
        elif change == "payload":
            message += "\nUncaptured instruction."
        elif change == "task":
            kwargs["ordinary_request"] = replace(request, task_id="task_e_foreign")
        elif change == "version":
            kwargs["ordinary_request"] = replace(request, version=2)
        elif change == "envelope-target":
            kwargs["ordinary_request"] = replace(request, head_sha="c" * 40)
        elif change == "publishing-owner":
            github._ordinary_native_review["user"] = {"id": 999, "login": "bot[bot]", "type": "Bot"}
        elif change == "review-dismissed":
            github._ordinary_native_review["state"] = "DISMISSED"
        elif change == "lookup-unavailable":
            original_read = github.get_pull_request_metadata_strict.side_effect

            def unavailable(*args, **kwargs):
                if any(frame.name == "refresh_capture" for frame in traceback.extract_stack()):
                    raise RuntimeError("Optional fresh source read unavailable")
                return original_read(*args, **kwargs)

            github.get_pull_request_metadata_strict.side_effect = unavailable
        elif change == "canonical-owner":
            ledger = CanonicalPRBlockerLedger()
            with ledger._connect() as connection:
                connection.execute("UPDATE blockers SET last_updated_revision = last_updated_revision + 1")
        else:
            github.get_pr_review_threads_strict.return_value = (new,)
        return send(client, repository, task, message, identities, **kwargs)

    with patch.object(pr_processor, "_send_followup_with_quota_admission", side_effect=intervene):
        run((old, new))
    envelope_changes = {"membership", "payload", "task", "version", "envelope-target"}
    if change in envelope_changes:
        wham.send_follow_up.assert_not_called()
        assert _load_pending_followups(_codex_followup_state_path(REPO)) == {}
    else:
        wham.send_follow_up.assert_called_once()
        records = _load_pending_followups(_codex_followup_state_path(REPO))
        assert len(records) == 2
        assert all(record.ordinary_provenance.request.scope_disposition == "incomplete" and record.ordinary_provenance.request.reasons for record in records.values())
    state = json.loads(pr_processor._cloud_review_repair_state_path(REPO).read_text())
    assert len(state["pending_feedback"]) == 2
    assert state["delivered_feedback"] == []
    github.merge_pull_request.assert_not_called()


def test_duplicate_evaluation_at_wire_keeps_first_reservation(canonical):
    run, old, new, wham, _github, _incarnation = canonical

    def wire(**_kwargs):
        before = _codex_followup_state_path(REPO).read_bytes()
        run((old, new))
        assert _codex_followup_state_path(REPO).read_bytes() == before
        return FollowUpDeliveryResult(FollowUpDeliveryOutcome.INDETERMINATE, 502)

    wham.send_follow_up.side_effect = wire
    run((old, new))
    wham.send_follow_up.assert_called_once()


@pytest.mark.parametrize("canonical", ["missing-base", "wrong-base", "wrong-context-head", "wrong-context-pr", "wrong-context-repository", "publisher-actor", "publisher-type", "publisher-app"], indirect=True)
def test_real_publisher_with_incomplete_or_conflicting_anchor_preserves_wire_without_complete(canonical):
    run, old, new, wham, github, _incarnation = canonical
    run((old, new))
    wham.send_follow_up.assert_called_once()
    records = _load_pending_followups(_codex_followup_state_path(REPO))
    assert len(records) == 2
    assert all(record.ordinary_provenance.request.scope_disposition == "incomplete" for record in records.values())
    assert len(github._ordinary_posts) == 1 and github._ordinary_posts[0][1] == ("incomplete", "incomplete")
    assert github._ordinary_metadata_reads == [False] * 5
    github.get_pr_review_threads_strict.assert_not_called()
    github.get_pr_review_strict.assert_not_called()


@pytest.mark.parametrize("corruption", ["missing-base", "wrong-base", "missing-review", "root-actor", "root-version", "legacy", "null-target", "malformed-source"])
def test_incomplete_retained_native_source_does_not_poll_or_claim_complete(canonical, corruption):
    run, old, new, wham, github, _incarnation = canonical
    ledger = CanonicalPRBlockerLedger()
    connection = ledger._connect()
    try:
        if corruption in {"missing-base", "wrong-base"}:
            connection.execute("UPDATE publication_intents SET reviewed_base_sha = ?", ("" if corruption == "missing-base" else "c" * 40,))
        elif corruption == "missing-review":
            connection.execute("UPDATE publication_intents SET accepted_review_id = NULL")
        elif corruption in {"root-actor", "root-version"}:
            value = json.loads(connection.execute("SELECT source_provenance_json FROM publication_intents").fetchone()[0])
            value["roots"][0]["author_id" if corruption == "root-actor" else "updated_at"] = 999 if corruption == "root-actor" else "2026-01-03T00:00:00Z"
            connection.execute("UPDATE publication_intents SET source_provenance_json = ?", (json.dumps(value),))
        elif corruption == "legacy":
            connection.execute("UPDATE publication_intents SET source_provenance_json = '{}'")
        elif corruption == "malformed-source":
            connection.execute("UPDATE publication_intents SET source_provenance_json = 'null'")
    finally:
        connection.close()
    capture = pr_processor.capture_ordinary_request

    def missing_capture_metadata(*args, **kwargs):
        return capture(*args[:6], None, *args[7:], **kwargs)

    with patch.object(pr_processor, "capture_ordinary_request", side_effect=missing_capture_metadata) if corruption == "null-target" else nullcontext():
        run((old, new))
    wham.send_follow_up.assert_called_once()
    records = _load_pending_followups(_codex_followup_state_path(REPO))
    assert len(records) == 2
    assert all(record.ordinary_provenance.request.scope_disposition == "incomplete" for record in records.values())
    assert len(github._ordinary_posts) == 1 and github._ordinary_posts[0][1] == ("incomplete", "incomplete")
    assert github._ordinary_metadata_reads == [False] * 5
    github.get_pr_review_threads_strict.assert_not_called()


def test_bare_ordinary_compatibility_keeps_existing_wire_without_new_trust_lookup(ordinary):
    run, old, _new, wham, github, _incarnation = ordinary
    original_metadata = github.get_pull_request_metadata_strict.return_value

    def metadata(*_a, **_k):
        assert not any(frame.filename.endswith("/ordinary_repair_provenance.py") for frame in traceback.extract_stack())
        return original_metadata

    github.get_pull_request_metadata_strict.side_effect = metadata
    original_threads = github.get_pr_review_threads_strict.return_value

    def threads(*_a, **_k):
        assert not any(frame.filename.endswith("/ordinary_repair_provenance.py") for frame in traceback.extract_stack())
        return original_threads

    github.get_pr_review_threads_strict.side_effect = threads
    run((old,))
    wham.send_follow_up.assert_called_once()
    record = next(iter(_load_pending_followups(_codex_followup_state_path(REPO)).values()))
    assert record.ordinary_provenance.request.scope_disposition == "unbounded"
    assert "unbounded_external_prose" in record.ordinary_provenance.request.reasons


def test_existing_disabled_gate_still_prevents_wire_and_optional_fresh_lookup(canonical, monkeypatch):
    run, old, new, wham, github, _incarnation = canonical
    monkeypatch.setattr(pr_processor, "_pr_automation_decision", lambda *_a, **_k: SimpleNamespace(allowed=False))
    run((old, new))
    wham.send_follow_up.assert_not_called()
    assert _load_pending_followups(_codex_followup_state_path(REPO)) == {}
    assert github._ordinary_metadata_reads == [False]
    github.get_pr_review_threads_strict.assert_not_called()


def test_source_lookup_is_destination_and_root_bounded_without_per_intent_scans(canonical, monkeypatch):
    _run, old, _new, _wham, github, _incarnation = canonical
    ledger = CanonicalPRBlockerLedger()
    snapshot = ledger.get_snapshot("https://api.github.com", REPO, PR)
    blocker = snapshot.get_blockers_for_alias("github_root_comment", str(old.comments[0].database_id))[0]
    ledger.record_publication_intent("https://api.github.com", REPO, PR, "unrelated-historical-publication", snapshot.ledger_revision, (blocker.blocker_id,), REPO, PR, HEAD)
    ledger.confirm_publication_intent("https://api.github.com", REPO, PR, "unrelated-historical-publication", ((blocker.blocker_id, 900),))
    connection = ledger._connect()
    closed = []

    class Connection:
        def execute(self, *args):
            return connection.execute(*args)

        def close(self):
            closed.append(True)
            connection.close()

    monkeypatch.setattr(ledger, "_connect", lambda: Connection())
    monkeypatch.setattr(ledger, "_check_db_integrity", lambda: pytest.fail("No database-wide integrity scan for optional source lookup"))
    monkeypatch.setattr(ledger, "get_publication_intent", lambda *_a: pytest.fail("No per-publication reopening"))
    found = ledger.get_confirmed_publication_sources("https://api.github.com", REPO, PR, (old.comments[0].database_id,))
    assert len(found) == 1 and found[0].intent_id == "ordinary-publication"
    assert found[0].source_provenance == github._ordinary_publication.source_provenance
    assert closed == [True]


def test_confirmed_source_is_first_write_and_legacy_confirmation_is_not_backfilled(canonical):
    _run, _old, _new, _wham, github, _incarnation = canonical
    ledger = CanonicalPRBlockerLedger()
    original = ledger.get_publication_intent("https://api.github.com", REPO, PR, "ordinary-publication")
    # Later recovery can confirm the same publication but cannot rewrite the
    # immutable original actor/version used by any attempted request.
    source = original.source_provenance
    ledger.confirm_publication_intent("https://api.github.com", REPO, PR, original.intent_id, original.confirmed_roots, source_provenance=replace(source, author_id=999))
    assert ledger.get_publication_intent("https://api.github.com", REPO, PR, original.intent_id).source_provenance == source
    connection = ledger._connect()
    try:
        connection.execute("UPDATE publication_intents SET source_provenance_json = '{}' WHERE intent_id = ?", (original.intent_id,))
    finally:
        connection.close()
    # Even real authenticated recovery has no enrollment to fill for an old row.
    recovered = github._ordinary_publisher._recover_publication_intent(REPO, PR, original.intent_id, original.blocker_ids, "offline", ledger)
    assert recovered.success
    assert ledger.get_publication_intent("https://api.github.com", REPO, PR, original.intent_id).source_provenance is None
