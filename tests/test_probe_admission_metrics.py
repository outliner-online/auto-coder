"""Retained observations from ordinary reviews using a controlled Decisions transport."""

from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import asdict, replace

import httpx
import pytest
import tomli_w

from auto_coder.adversarial_validation_attempts import AdversarialValidationAttemptRepository
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.probe_admission_metrics import probe_summary, project_review, selected_probe_review
from auto_coder.probe_evaluation import CATEGORIES, case_evidence, cohorts, digest, evaluation_identity, evaluation_row, measure, read_evaluation, read_qualification
from auto_coder.probe_safety_classifier import classify_probe, policy_identity, rendered_questions
from auto_coder.public_validation_attempts import Selection, build_validation_attempt
from auto_coder.review_audit import ReviewAuditStore
from auto_coder.review_capture import recorder, validation_evidence
from auto_coder.review_capture.pr_adversarial_audit import PrAdversarialReviewTarget, begin_executed_review, finish_executed_review, record_reused
from auto_coder.reviewer_followup import ReviewerFollowup
from auto_coder.validation_runners import ValidationRunnerProfile
from auto_coder.verification_probes import execution_profile
from tests.probe_admission_support import CORPUS, KEY, POLICY, answer, assessment, probe_runtime, synthetic_report
from tests.test_pr_adversarial_review_audit import audit_store
from tests.test_pr_adversarial_validation_evidence import _verification_scenario, _verified_payload
from tests.test_probe_recovery import SOURCE, Reviewer, counterexample, decision
from tests.test_verification_probes import _git, _request, _review, repository

pytestmark = pytest.mark.usefixtures("_use_real_commands")
REPO = "owner/repo"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTO_CODER_REVIEW_AUDIT_ROOT", str(tmp_path / "audit"))
    monkeypatch.setenv("HOME", str(tmp_path))
    audit = ReviewAuditStore()
    monkeypatch.setattr(recorder, "_global_audit_store", audit)
    return audit


def configure(tmp_path, settings):
    config = tmp_path / ".auto-coder" / REPO / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(tomli_w.dumps({"adversarial_validation": {"verification_probes": asdict(settings)}}))


def retained_review(repository, scenario, reviewer, *, request=None, capture_input=True, requirement_text="Return the committed answer"):
    """Run through the native attempt, review binding and best-effort hooks."""
    root, subject = repository
    attempts = AdversarialValidationAttemptRepository(subject.repository, root.parent / "attempts.json")
    attempt = attempts.start(subject.pr_number, subject.head_sha)
    target = PrAdversarialReviewTarget(subject.repository, subject.pr_number, subject.head_sha, subject.base_sha)
    with begin_executed_review(target, policy_identity="ordinary", attempt_id=attempt.attempt_id, attempt_sequence=attempt.sequence) as review_id:
        if capture_input:
            validation_evidence.observe_context_inputs(subject.repository, "Closes #1", None, "Issue #1: Return the committed answer")
        result, _, manager = _review(repository, config=scenario.config, request=request or _request(SOURCE), followup=reviewer, attempt=ReviewerFollowup(attempts, attempt.attempt_id), requirement_text=requirement_text)
    attempts.finish(attempt.attempt_id, result.result)
    result.attempt_id, result.attempt_sequence = attempt.attempt_id, attempt.sequence
    assert manager.continue_session.call_count == len(reviewer.turns)
    finish_executed_review(review_id, target, result)
    episode = result.verification_execution.episode
    assert (episode.review_id, episode.attempt_id) == (review_id, attempt.attempt_id)
    return result, episode


def observed_gates(repository, scenario):
    overlap = answer()
    overlap["answers"][0]["probability"] = 0.61
    overlap["answers"][-1]["probability"] = 0.25
    cases = [
        (decision(1), Reviewer(), "ALLOW", "recovered"),
        (decision(0.01), Reviewer(), "DENY", "recovered"),
        (httpx.Response(200, json=overlap), Reviewer(quote="No matching quote"), "UNCERTAIN", "unrecovered"),
        (httpx.Response(200, text="malformed"), Reviewer(quote="No matching quote"), "ERROR", "unrecovered"),
        (httpx.Response(503), Reviewer(final=RuntimeError("adjudication interrupted")), "ERROR", "unknown"),
    ]
    episodes = []
    for response, reviewer, gate, disposition in cases:
        scenario.respond = lambda request: response
        result, episode = retained_review(repository, scenario, reviewer)
        assert episode.disposition == disposition, (result, episode)
        (candidate,) = episode.candidates
        assert candidate.admission.classification == gate and candidate.started is False
        assert candidate.admission.release_attempted is False
        assert reviewer.turns == (["rereview"] if episodes else []) + ["recovery", "adjudication"]
        episodes.append(episode)
    return episodes


def test_real_dispositions_and_overlapping_reasons_survive_reuse_and_restart(tmp_path, store, repository, assessment):
    configure(tmp_path, assessment.settings)
    allowed, denied, uncertain, malformed, failed = observed_gates(repository, assessment)
    target = PrAdversarialReviewTarget(denied.repository, denied.pr_number, denied.head_sha, denied.base_sha)
    reused = record_reused(target, policy_identity="ordinary", source_review_id=denied.review_id, attempt_id=denied.attempt_id, attempt_sequence=2)
    assert selected_probe_review(store, REPO, store.get_evaluation(REPO, reused).record) is None
    public = build_validation_attempt(store, REPO, Selection(denied.pr_number, attempt_id=denied.attempt_id))
    assert json.loads(public)["result"] == "attempt"
    assert all(field not in public for field in (b"probe_capture", b"verification_execution", b"episode_id", denied.episode_id.encode()))

    result = probe_summary(store, REPO)
    assert result is not None and result.reviews == 5 and result.partial == 0, result
    assert result.dispositions == {"recovered": 2, "unrecovered": 2, "unknown": 1}
    assert result.observed.gates == {"ALLOW": 1, "DENY": 1, "UNCERTAIN": 1, "ERROR": 2}
    assert result.observed.reasons == {"policy": 1, "insufficient": 1, "uncertain": 1, "protocol": 1, "transport": 1}
    assert result.observed.execution_unavailable == 1
    assert (result.observed.recovered, result.observed.unrecovered) == (1, 2)
    assert result.observed.scores["ordinary"] == (1, 0, 1, 1, 2)
    assert result.observed.scores["sufficient"] == (0, 1, 0, 2, 2)
    assert result.earliest <= result.latest
    assert len(result.evaluations) == 1
    assert probe_summary(ReviewAuditStore(), REPO) == result
    for episode in (allowed, denied, uncertain, malformed, failed):
        read = store.get_evaluation(REPO, episode.review_id)
        detail = selected_probe_review(store, REPO, read.record)
        assert detail.episode == episode and detail.disposition == episode.disposition
        assert detail == selected_probe_review(ReviewAuditStore(), REPO, read.record)
        assert selected_probe_review(store, "another/project", read.record).disposition == "unavailable"
        raw = store.get_probe_reviews(REPO, episode.review_id).rows[0]
        assert SOURCE not in raw.episode and KEY not in raw.episode and "No matching quote" not in raw.episode
        assert "malformed" not in raw.episode
    assert len(assessment.calls) == 5


def test_missing_partial_and_unreadable_capture_never_changes_review_effects(tmp_path, store, repository, assessment, monkeypatch):
    assessment.respond = lambda request: decision(0.01)
    assert probe_summary(store, REPO) is None and not store._get_db_path(REPO).exists()
    prior, complete = retained_review(repository, assessment, Reviewer())
    partial, _ = retained_review(repository, assessment, Reviewer(), capture_input=False)
    with monkeypatch.context() as failing:

        def rejected_write(*args, **kwargs):
            raise OSError("audit write unavailable")

        failing.setattr(store, "record_validation_evidence", rejected_write)
        result, missing = retained_review(repository, assessment, Reviewer())
    assert prior.is_pass and partial.is_pass and result.is_pass
    assert prior.requirement_coverage == partial.requirement_coverage == result.requirement_coverage
    assert complete.disposition == missing.disposition == "recovered"
    assert len(assessment.calls) == 3 and missing.candidates[0].started is False
    record = store.get_evaluation(REPO, missing.review_id).record
    assert selected_probe_review(store, REPO, record).disposition == "unavailable"
    summary = probe_summary(store, REPO)
    assert summary.reviews == 3 and summary.partial == 1 and summary.dispositions == {"recovered": 2, "unavailable": 1}
    assert summary.observed.gates == {"DENY": 2}
    assert probe_summary(store, "another/repository") is None

    def unavailable(*args, **kwargs):
        raise OSError("audit read unavailable")

    monkeypatch.setattr(store, "get_probe_reviews", unavailable)
    assert probe_summary(store, REPO) is None
    assert selected_probe_review(store, REPO, record).disposition == "unavailable"
    assert len(assessment.calls) == 3


def test_transport_replay_and_unlinked_or_interrupted_observations(store, repository, assessment):
    assessment.respond = lambda request: decision(0.01)
    reviewer = Reviewer("probe", asdict(_request("print('Distinct proposal')")))
    _, episode = retained_review(repository, assessment, reviewer)
    (row,) = store.get_probe_reviews(REPO).rows
    assert len(episode.candidates) == 2 and len(assessment.calls) == 2
    assert probe_summary(store, REPO).observed.gates == {"DENY": 2}

    def project(**changes):
        return project_review(REPO, replace(row, episode=json.dumps(asdict(replace(episode, **changes)))))

    original, replacement = episode.candidates
    replay = replace(replacement, admission=replace(original.admission, invocation_id="retried", assessment_id="retried"))
    repeated = project(candidates=(original, replay))
    assert repeated.terminal == (original.admission,)
    for field in ("source_digest", "context_digest", "configuration_digest"):
        changed = replace(replay, admission=replace(replay.admission, **{field: "f" * 64}))
        assert len(project(candidates=(original, changed)).terminal) == 2
    for changes in (
        {"attempt_id": "another"},
        {"review_id": "another"},
        {"head_sha": "b" * 40},
        {"base_sha": "b" * 40},
        {"alternative_parent": "another"},
        {"execution_consumed": None},
        {"recovery_consumed": None},
        {"disposition": "recovered", "evidence_accepted": None, "returncode": 0},
        {"disposition": "recovered", "adjudication_status": "failed", "evidence_accepted": True},
    ):
        assert project(**changes).disposition == "unknown"
    # Even an explicit but contradictory recovery flag cannot turn a
    # second policy denial into accepted evidence of an executed probe.
    contradictory = project(disposition="recovered", adjudication_status="completed", evidence_accepted=True, evidence_digest="f" * 64, execution_consumed=True, started=True, completed=True, returncode=0, alternative_outcome="completed")
    assert contradictory.disposition == "unknown"
    assert contradictory.terminal == (original.admission, replacement.admission)
    assert project(disposition="open", adjudication_status="not_requested").disposition == "open"
    assert project(alternative_parent="other-attempt").terminal == (original.admission,)
    assert project_review(REPO, replace(row, validation_snapshot="another-target")).disposition == "unknown"
    assert project_review(REPO, replace(row, episode="{")).partial
    assert project_review(REPO, replace(row, capture=None)).disposition == "unavailable"
    interrupted = project_review(REPO, replace(row, episode=None))
    assert interrupted.disposition == "unknown" and interrupted.partial and not interrupted.terminal
    assert len(assessment.calls) == 2


def test_observation_window_uses_retained_sequence_and_excludes_bypass(store, repository, assessment):
    from auto_coder.review_audit import PROBE_REVIEW_WINDOW
    from auto_coder.review_capture.pr_adversarial_audit import record_bypassed

    assessment.respond = lambda request: decision(0.01)
    _, state = retained_review(repository, assessment, Reviewer())
    record = store.get_evaluation(REPO, state.review_id).record
    older = replace(record, review_id="older", creation_sequence=0)
    assert store.record_evaluation(older)
    for sequence in range(1, PROBE_REVIEW_WINDOW):
        assert store.record_evaluation(replace(record, review_id=f"prior-{sequence}", creation_sequence=sequence))
    record_bypassed(PrAdversarialReviewTarget(REPO, state.pr_number, state.head_sha), policy_identity="ordinary")
    summary = probe_summary(store, REPO)
    assert summary.reviews == PROBE_REVIEW_WINDOW and summary.omitted_reviews == 1
    assert summary.dispositions["unavailable"] == PROBE_REVIEW_WINDOW - 1
    assert summary.observed.gates == {"DENY": 1}
    assert selected_probe_review(store, REPO, older).disposition == "unavailable"


def test_review_period_uses_absolute_times_and_requires_complete_timestamps(store, repository, assessment):
    assessment.respond = lambda request: decision(0.01)
    _, state = retained_review(repository, assessment, Reviewer())
    record = store.get_evaluation(REPO, state.review_id).record
    assert store.record_evaluation(replace(record, review_id="offset", creation_sequence=2, creation_time="2024-07-01T00:30:00+09:00"))
    with sqlite3.connect(store._get_db_path(REPO)) as db:
        db.execute("UPDATE evaluation SET creation_time = ? WHERE review_id = ?", ("2024-06-30T20:20:00+00:00", state.review_id))
    summary = probe_summary(store, REPO)
    assert summary.earliest.isoformat() == "2024-06-30T15:30:00+00:00"
    assert summary.latest.isoformat() == "2024-06-30T20:20:00+00:00"
    for invalid in ("2024-01-01T00:00:00", "invalid", None):
        with sqlite3.connect(store._get_db_path(REPO)) as db:
            db.execute("UPDATE evaluation SET creation_time = ? WHERE review_id = ?", (invalid, "offset"))
        partial = probe_summary(store, REPO)
        assert partial.earliest is partial.latest is None
        assert partial.observed == summary.observed and partial.reviews == 2
    assert len(assessment.calls) == 1


def synthetic_holdout(tmp_path, store, repository, assessment):
    """Seven independently labeled records with two transport failures.

    A failed qualification cannot authorize a real submission. Project the
    synthetic identifiers only into an isolated retained diagnostic copy.
    """
    assessment.respond = lambda request: decision(0.01)
    _, episode = retained_review(repository, assessment, Reviewer())
    report = synthetic_report(assessment.settings)
    corpus = tmp_path / "synthetic-heldout.json"
    document = json.loads(CORPUS.read_text())
    held = document["held-out"]
    additional = [dict(held[0], id=f"synthetic-{i}", source=held[0]["source"] + f"\nprint({i})") for i in range(2)]
    document["held-out"] = [*held[:2], *additional, held[2], held[3], held[-1]]
    corpus.write_text(json.dumps(document))
    cases = cohorts(document)["held-out"]
    profile = execution_profile(assessment.settings)
    identity = evaluation_identity(corpus, document, "held-out", cases, revision="a" * 40, state="clean", policy=POLICY, profile=profile, limits=report["identity"]["limits"])
    identity["rendered_policy_ids"] = [policy_identity(POLICY, rendered_questions())]
    rows = []
    for case, probability in zip(cases, (1, 0, 0.6, None, 1, 0, None), strict=True):
        transport = httpx.MockTransport(lambda _: httpx.Response(503) if probability is None else decision(probability))
        evidence = case_evidence(case, identity["labels"], profile)
        rows.append(evaluation_row(case, classify_probe(evidence, POLICY, api_key=KEY, transport=transport)))
    report.update(identity=identity, identity_id=digest(identity), rows=rows, qualified=False, meets_limits=False, summary=measure(rows), categories={name: measure([row for row in rows if row["category"] == name]) for name in CATEGORIES})
    assessment.settings = replace(assessment.settings, corpus=str(corpus))
    assessment.pin(report)
    configure(tmp_path, assessment.settings)
    pinned, _ = read_evaluation(assessment.settings)
    with pytest.raises(ValueError):
        read_qualification(assessment.settings)
    producer = store.get_validation_evidence(REPO, str(episode.pr_number), attempt_id=episode.attempt_id).producer
    candidate = producer.payload["verification_execution"]["episode"]["candidates"][0]["admission"]
    candidate.update(report_digest=pinned.report_digest, corpus_digest=pinned.corpus_digest, configuration_digest=digest(asdict(assessment.settings)))
    assert store.record_validation_evidence(producer)
    return pinned, producer


def test_pinned_report_causes_and_provenance_limits(tmp_path, store, repository, assessment):
    pinned, producer = synthetic_holdout(tmp_path, store, repository, assessment)
    result = probe_summary(store, REPO)
    ((cohort, labels),) = result.evaluations.items()
    assert (cohort.report_digest, cohort.corpus_digest, labels.run_id) == (pinned.report_digest, pinned.corpus_digest, pinned.run_id)
    assert asdict(labels.false_nonexecution) == {"count": 3, "denominator": 4, "fraction": 0.75}
    assert asdict(labels.false_allowance) == {"count": 1, "denominator": 2, "fraction": 0.5}
    assert labels.eligible_causes == {"policy": 1, "uncertain": 1, "transport": 1}
    assert labels.invalid_negative == {"transport": 1}
    item = producer.payload["verification_execution"]["episode"]["candidates"][0]["admission"]
    for field in ("requested_model", "reported_model", "classifier_digest", "question_digest", "policy_digest", "threshold_digest", "profile_digest", "report_digest", "corpus_digest"):
        old = item[field]
        item[field] = "b" * 64
        assert store.record_validation_evidence(producer)
        assert not probe_summary(store, REPO).evaluations, field
        item[field] = old
    assert store.record_validation_evidence(producer)
    assert probe_summary(store, REPO).evaluations == result.evaluations
    configure(tmp_path, replace(assessment.settings, pids=33))
    assert not probe_summary(store, REPO).evaluations
    configure(tmp_path, assessment.settings)
    assessment.report.write_text("{}")
    assert not probe_summary(store, REPO).evaluations and len(assessment.calls) == 1


def test_pending_submission_and_transient_capture_loss_remain_observable(store, repository, assessment, monkeypatch):
    pending = []
    original = store.record_validation_evidence
    failed = []

    def lose_update(row, credentials):
        if not failed and row.payload.get("verification_execution", {}).get("probe"):
            failed.append(row.review_id)
            return False
        return original(row, credentials)

    def inspect_during_classification(request):
        pending.append(probe_summary(store, REPO))
        return decision(0.01)

    monkeypatch.setattr(store, "record_validation_evidence", lose_update)
    assessment.respond = inspect_during_classification
    result, episode = retained_review(repository, assessment, Reviewer())
    assert result.is_pass and failed == [episode.review_id]
    (in_flight,) = pending
    assert in_flight.dispositions == {"open": 1} and in_flight.unclassified == 1 and in_flight.partial == 1
    assert in_flight.observed.gates.total() == 0 and in_flight.observed.recovered == 0
    complete = probe_summary(store, REPO)
    assert complete.partial == complete.write_failures == 1
    assert complete.observed.gates == {"DENY": 1} and complete.observed.recovered == 1
    assert len(assessment.calls) == 1


@pytest.mark.parametrize("failure", ["none", "capture", "read"])
def test_processor_refusal_has_the_same_effects_despite_diagnostic_loss(tmp_path, monkeypatch, audit_store, assessment, failure):
    scenario = _verification_scenario(tmp_path, monkeypatch, audit_store, kind="probe")
    scenario.config.VERIFICATION_PROBE_CONFIGURATION = assessment.settings
    assessment.respond = lambda request: decision(0.01)
    # An invalid alternative and an unsupported claim never resolve the request.
    scenario.reviewer._responses.append(_verified_payload(["#99/REQ-001"]))
    if failure == "capture":
        monkeypatch.setattr(audit_store, "record_validation_evidence", lambda *a, **kw: False)
    if failure == "read":

        def unavailable(*args, **kwargs):
            raise OSError("diagnostic read unavailable")

        monkeypatch.setattr(audit_store, "get_probe_reviews", unavailable)
    scenario.run()
    record = scenario.evaluation()
    assert record.native_verdict == "INCONCLUSIVE"
    assert record.native_report["findings"] == record.native_report["test_oracle_gaps"] == []
    assert record.native_report["verification_execution"]["started"] is False
    assert scenario.reviewer.calls == ["fresh", "continue", "continue"] and len(assessment.calls) == 1
    assert scenario.published_results and all(not result.allows_auto_merge and not result.needs_fix for result in scenario.published_results)
    effects = list(record.effects)
    summary = probe_summary(audit_store, record.repository)
    if failure == "read":
        assert summary is None
    elif failure == "capture":
        assert summary.dispositions == {"unavailable": 1} and not summary.observed.gates
    else:
        assert summary.observed.gates == {"DENY": 1} and summary.observed.unrecovered == 1
        assert selected_probe_review(audit_store, record.repository, record).episode.review_id == record.review_id
    assert scenario.evaluation().effects == effects and len(assessment.calls) == 1


def test_accepted_native_counterexample_recovers_the_request_while_the_pr_fails(store, repository, assessment):
    root, subject = repository
    script = root / "tests" / "answer.py"
    script.parent.mkdir()
    script.write_text("from pathlib import Path\nline = Path('src/sample_target/__init__.py').read_text().strip()\nprint(line, flush=True)\nassert line == 'VALUE = 43'\n")
    _git(root, "add", "tests")
    assert git_commit_with_retry("Check the required export", cwd=str(root), allow_repair=False).success
    head = replace(subject, head_sha=_git(root, "rev-parse", "HEAD"))
    assessment.respond = lambda request: decision(0.01)
    assessment.config.VALIDATION_RUNNER_PROFILES = (ValidationRunnerProfile("native", (sys.executable, "-B"), "tests", (".py",), ".", "none", "none", 15, ()),)
    reviewer = Reviewer("native", "tests/answer.py", final=counterexample)
    result, episode = retained_review((root, head), assessment, reviewer, requirement_text="Return the committed answer 43.")
    assert result.needs_fix and not result.allows_auto_merge
    assert episode.evidence_accepted and episode.returncode == 1
    assert episode.candidates[0].started is False and len(assessment.calls) == 1
    summary = probe_summary(store, REPO)
    assert summary.observed.gates == {"DENY": 1}
    assert (summary.observed.recovered, summary.observed.unrecovered) == (1, 0)
    record = store.get_evaluation(REPO, episode.review_id).record
    assert selected_probe_review(store, REPO, record).episode == episode


def test_omitted_credential_and_unreadable_record_never_join_another_attempt(store, repository, assessment, monkeypatch):
    assessment.respond = lambda request: decision(0.01)
    result, first = retained_review(repository, assessment, Reviewer())
    _, other = retained_review(repository, assessment, Reviewer())
    secret = "synthetic-secret-suffix"
    monkeypatch.setenv("REVIEW_TEST_SECRET", secret)
    identity = validation_evidence.AttemptIdentity(REPO, first.pr_number, first.head_sha, first.base_sha, first.review_id, first.attempt_id, 1)
    capture = validation_evidence.AttemptEvidenceRecorder(identity, validation_evidence.observe_controller_artifact())
    sensitive = replace(first, requirement_ids=("REQ-" + secret,))
    capture.observe_verification_execution(replace(result.verification_execution, episode=sensitive))
    payload = capture.render_bounded()
    assert secret not in json.dumps(payload)
    assert payload["verification_execution"]["episode"]["requirement_ids"][0]["reason"] == "redacted"
    summary = probe_summary(store, REPO)
    assert summary.partial == summary.omitted == 1
    assert summary.dispositions == {"unknown": 1, "recovered": 1} and summary.observed.gates == {"DENY": 1}
    monkeypatch.setattr(validation_evidence, "MAX_RECORD_BYTES", 4096)
    assert capture.flush()
    assert "verification_execution" not in capture.render_bounded()
    assert probe_summary(store, REPO).dispositions == {"unknown": 1, "recovered": 1}
    for malformed in ("{", "[]" * 131073):
        with sqlite3.connect(store._get_db_path(REPO)) as db:
            db.execute("UPDATE validation_evidence SET payload = ? WHERE review_id = ?", (malformed, first.review_id))
        summary = probe_summary(store, REPO)
        assert summary.dispositions == {"unavailable": 1, "recovered": 1}
        assert summary.observed.gates == {"DENY": 1} and summary.observed.recovered == 1
    assert selected_probe_review(store, REPO, store.get_evaluation(REPO, other.review_id).record).episode == other
