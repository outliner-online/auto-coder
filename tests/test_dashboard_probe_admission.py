"""Real mounted review history and PR details over retained probe observations."""

import re
from dataclasses import replace

import pytest

from auto_coder.review_capture.pr_adversarial_audit import PrAdversarialReviewTarget, record_reused
from tests.probe_admission_support import KEY, assessment, probe_runtime
from tests.support.browser_launch import headless_page
from tests.test_dashboard_slots_scroll_stability import _standalone_dashboard_env
from tests.test_probe_admission_metrics import REPO, configure, observed_gates, retained_review, store, synthetic_holdout
from tests.test_probe_recovery import SOURCE, Reviewer, decision
from tests.test_verification_probes import repository

pytestmark = [pytest.mark.browser, pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")]


def _see(page, text):
    page.get_by_text(text, exact=True).first.wait_for(timeout=10000)


def _expand(page):
    page.get_by_text("Reasons, scores and held-out evaluations", exact=True).click()


def test_mounted_dispositions_scores_and_exact_pr_receipts(tmp_path, store, repository, assessment):
    configure(tmp_path, assessment.settings)
    _, denied, uncertain, _, failed = observed_gates(repository, assessment)
    record_reused(PrAdversarialReviewTarget(denied.repository, denied.pr_number, denied.head_sha), policy_identity="ordinary", source_review_id=denied.review_id, attempt_id=denied.attempt_id, attempt_sequence=2)
    with _standalone_dashboard_env(REPO) as (base, _, _), headless_page(viewport={"width": 1080, "height": 900}) as page:
        page.goto(f"{base}/reviews?repository=another/project")
        _see(page, "Review creation period")
        page.get_by_text(re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d → (?:\d{4}-\d\d-\d\d )?\d\d:\d\d:\d\d UTC$")).wait_for()
        _see(page, "Terminal candidates 5 · ALLOW 1 · DENY 1 · UNCERTAIN 1 · ERROR 2")
        _see(page, "Policy denial 1/5 (20.0%)")
        _see(page, "Classifier non-allow 4/5 (80.0%)")
        _see(page, "Execution unavailable after ALLOW 1")
        _see(page, "Recovered 1/3 (33.3%)")
        _see(page, "Unrecovered 2/3 (66.7%)")
        _see(page, "Open 0 · unknown 1 · partial 0 · omitted entries 0 · prior write failures 0 · without terminal gate 0")
        _expand(page)
        _see(page, "Overlapping reasons · each uses all terminal candidates")
        for reason in ("Information insufficient", "Low confidence", "Malformed response", "API or transport failure"):
            _see(page, f"{reason} 1/5 (20.0%)")
        bins = page.locator("table").first.locator("tbody tr").first
        assert bins.locator("td").all_inner_texts() == ["ordinary", "1", "0", "1", "1", "2"]
        page.set_viewport_size({"width": 390, "height": 850})
        table = page.locator("table").first
        assert table.locator("th").last.inner_text() == "Missing"
        assert table.evaluate("(el) => el.scrollWidth <= el.parentElement.clientWidth + 1")
        page.set_viewport_size({"width": 1080, "height": 900})
        page.get_by_role("button", name="Refresh metrics").click()
        _see(page, "Policy denial 1/5 (20.0%)")
        page.get_by_role("button", name="Inspect here").nth(1).click()
        _see(page, f"Root request · {failed.episode_id}")
        _see(page, "Candidate 1 · ERROR · transport")
        for episode in (denied, uncertain):
            page.goto(f"{base}/detail/pr/{episode.pr_number}?review_id={episode.review_id}")
            _see(page, "Probe admission receipt")
            _see(page, f"Attempt · {episode.attempt_id}")
            _see(page, f"Root request · {episode.episode_id}")
            candidate = episode.candidates[0].admission
            _see(page, f"Candidate 1 · {candidate.classification} · {candidate.classification_reason}")
            page.get_by_text("Candidate 1 identities", exact=True).click()
            _see(page, f"Source · {candidate.source_digest}")
            _see(page, f"Configuration · {candidate.configuration_digest}")
            _see(page, f"Policy · {candidate.policy_digest}")
            assert SOURCE not in page.locator("body").inner_text() and KEY not in page.locator("body").inner_text()
    assert len(assessment.calls) == 5


def test_mounted_pinned_and_mismatched_heldout_errors(tmp_path, store, repository, assessment):
    pinned, _ = synthetic_holdout(tmp_path, store, repository, assessment)
    with _standalone_dashboard_env(REPO) as (base, _, _), headless_page(viewport={"width": 900, "height": 800}) as page:
        page.goto(f"{base}/reviews")
        _expand(page)
        _see(page, "False nonexecution 3/4 (75.0%)")
        _see(page, "False allowance 1/2 (50.0%)")
        _see(page, "Eligible attempts not admitted · Policy denial 1 · Low confidence 1 · API or transport failure 1")
        _see(page, "Must-not-allow attempts excluded from valid classifications · API or transport failure 1")
        _see(page, f"Matched report · {pinned.report_digest}")
        _see(page, f"Matched dataset · {pinned.corpus_digest}")
        assert "Classifier-only false rejection unavailable" in page.locator("body").inner_text()
        configure(tmp_path, replace(assessment.settings, pids=33))
        page.get_by_role("button", name="Refresh metrics").click()
        page.get_by_text("False allowance 1/2 (50.0%)", exact=True).wait_for(state="detached")
        _expand(page)
        _see(page, "Held-out error rates unavailable. No verified report matches this cohort and the configured evaluation.")
        assert "False nonexecution 3/4" not in page.locator("body").inner_text()
    assert len(assessment.calls) == 1


def test_mounted_missing_capture_and_read_failure_show_unavailable(store, repository, assessment, monkeypatch):
    assessment.respond = lambda request: decision(0.01)
    with monkeypatch.context() as failing:
        failing.setattr(store, "record_validation_evidence", lambda *args, **kwargs: False)
        result, failed = retained_review(repository, assessment, Reviewer())
    assert result.is_pass
    with _standalone_dashboard_env(REPO) as (base, _, _), headless_page(viewport={"width": 900, "height": 800}) as page:
        page.goto(f"{base}/reviews")
        _see(page, "Retained reviews 1 · older omitted 0 · no probe observed 0 · capture unavailable 1")
        _see(page, "Incomplete capture. Rates use only observed outcomes and may change if missing data becomes available.")
        _see(page, "Policy denial 0/0 (unavailable)")
        _see(page, "Recovered 0/0 (unavailable)")
        page.get_by_role("button", name="Inspect here").first.click()
        _see(page, "Probe capture unavailable for this review. Missing history cannot establish whether a request occurred.")
        db = store._get_db_path(REPO)
        db.rename(db.with_suffix(".preserved"))
        db.write_bytes(b"unreadable test audit")
        page.get_by_role("button", name="Refresh metrics").click()
        _see(page, "Probe observations unavailable. Refusal and recovery rates are unknown.")
        assert "Policy denial" not in page.locator("body").inner_text()
    assert len(assessment.calls) == 1


def test_pending_observation_and_selected_receipt_refresh_before_and_after_real_decision(store, repository, assessment):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    waiting = Event()
    release = Event()

    def classify(request):
        waiting.set()
        assert release.wait(timeout=30)
        return decision(0.01)

    assessment.respond = classify
    with _standalone_dashboard_env(REPO) as (base, _, _), headless_page(viewport={"width": 900, "height": 800}) as page, ThreadPoolExecutor(max_workers=1) as worker:
        future = worker.submit(retained_review, repository, assessment, Reviewer())
        try:
            assert waiting.wait(timeout=10)
            page.goto(f"{base}/reviews")
            _see(page, "Open 1 · unknown 0 · partial 1 · omitted entries 0 · prior write failures 0 · without terminal gate 1")
            _see(page, "Classifier non-allow 0/0 (unavailable)")
            page.get_by_role("button", name="Inspect here").first.click()
            _see(page, "Request open · terminal observations 0 · without a terminal observation 1")
        finally:
            release.set()
        result, episode = future.result(timeout=15)
        assert result.is_pass
        _see(page, f"Root request · {episode.episode_id}")
        _see(page, "Request recovered · terminal observations 1 · without a terminal observation 0")
        page.get_by_role("button", name="Refresh metrics").click()
        _see(page, "Recovered 1/1 (100.0%)")
    assert len(assessment.calls) == 1
