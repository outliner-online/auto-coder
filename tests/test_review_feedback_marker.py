"""Tests for the cloud implementation agent's review-thread addressed protocol (issue #1618)."""

import pytest

from auto_coder.prompt_loader import get_prompt_template, render_prompt
from auto_coder.review_feedback_marker import (
    REVIEW_ADDRESSED_MARKER,
    reply_claims_review_addressed,
)

ISSUE_ACTION_RENDER_KWARGS = dict(
    repo_name="owner/repo",
    issue_number=123,
    issue_title="Example issue",
    issue_body="Example body",
    issue_labels="",
    issue_state="open",
    issue_author="someone",
    commit_log="",
    linked_issues_context="",
)


class TestReviewAddressedMarker:
    def test_marker_is_stable_and_versioned(self):
        assert REVIEW_ADDRESSED_MARKER == "<!-- auto-coder-review-addressed:v1 -->"

    def test_marker_detected_in_reply(self):
        body = "Fixed the null check in foo.py; added a regression test.\n" + REVIEW_ADDRESSED_MARKER
        assert reply_claims_review_addressed(body) is True

    def test_ordinary_discussion_is_not_a_claim(self):
        # AC-002: natural language like "fixed" or "done" must never be treated
        # as an implementation-complete claim without the explicit marker.
        assert reply_claims_review_addressed("I think this is fixed") is False
        assert reply_claims_review_addressed("done") is False
        assert reply_claims_review_addressed("resolved this") is False

    def test_non_string_body_is_not_a_claim(self):
        assert reply_claims_review_addressed(None) is False
        assert reply_claims_review_addressed(123) is False

    def test_empty_body_is_not_a_claim(self):
        assert reply_claims_review_addressed("") is False


class TestPromptsRequireAddressWithoutResolve:
    """REQ-001/REQ-002/REQ-003/REQ-007: every cloud-agent review-feedback prompt
    must forbid resolving threads and require the machine-readable marker,
    without depending on any single reviewer's wording."""

    def _assert_protocol_present(self, template: str):
        lowered = template.lower()
        assert "not resolve" in lowered
        assert REVIEW_ADDRESSED_MARKER in template
        # REQ-004: disagreeing with or considering a finding invalid must also
        # withhold the marker, not just an inability to fix/verify it.
        assert "disagree with the finding" in lowered
        # REQ-007: must not hard-code one reviewer's identity as the only source of feedback.
        assert "codex" in lowered
        assert "adversarial" in lowered

    def test_issue_action_prompt(self):
        assert "Do not post review-addressed claims from intake" in get_prompt_template("issue.action")

    def test_adversarial_validation_fix_prompt(self):
        self._assert_protocol_present(get_prompt_template("pr.adversarial_validation_fix"))

    def test_codex_cloud_continuation_prompt(self):
        self._assert_protocol_present(get_prompt_template("codex_cloud.continuation"))

    def test_codex_cloud_initial_issue_prompt(self):
        self._assert_protocol_present(get_prompt_template("codex_cloud.initial_issue_implementation"))

    def test_codex_cloud_ci_review_repair_details_prompt(self):
        self._assert_protocol_present(get_prompt_template("codex_cloud.ci_review_repair_details"))

    def test_effective_rendered_issue_dispatch_prompt(self):
        rendered = render_prompt("issue.action", **ISSUE_ACTION_RENDER_KWARGS)
        assert "Do not post review-addressed claims from intake" in rendered
        assert "This intake has no adopted specification" in rendered


@pytest.mark.parametrize(
    "body, expected",
    [
        ("Required recovery is still missing\n<!-- auto-coder-review-guidance:v1 -->", True),
        ("Required recovery is still missing", False),
        ("Implemented the focused fix", False),
        ("Quoted `<!-- auto-coder-review-guidance:v1 -->`", False),
        ("> <!-- auto-coder-review-guidance:v1 -->", False),
        ("```\n<!-- auto-coder-review-guidance:v1 -->\n```", False),
        ("Text\n<!-- auto-coder-review-guidance:v2 -->", False),
        ("Text\n<!-- auto-coder-review-guidance:v1 -->\nMore text", False),
        ("Fixed\n<!-- auto-coder-review-addressed:v1 -->\n<!-- auto-coder-review-guidance:v1 -->", False),
        ("<!-- auto-coder-review-guidance:v1 -->\n<!-- auto-coder-review-guidance:v1 -->", False),
        ("Required correction\n<!-- auto-coder-review-guidance:v1 -->\n<!-- auto-coder-review-guidance:v1 -->", True),
        (None, False),
    ],
)
def test_explicit_guidance_role(body, expected):
    from auto_coder.review_feedback_marker import reply_requests_review_correction

    assert reply_requests_review_correction(body) is expected


@pytest.mark.parametrize("marker_count", [1, 2])
def test_guidance_cannot_forward_an_adjudication_envelope(marker_count):
    from auto_coder.review_adjudication import Decision, render_decision
    from auto_coder.review_feedback_marker import REVIEW_GUIDANCE_MARKER, reply_requests_review_correction

    envelope = render_decision(Decision("decision", "context", "a" * 40, "digest", "UPHOLD", "FIX", (), "Keep the correction", "chatgpt-assisted"))
    assert reply_requests_review_correction(envelope + ("\n" + REVIEW_GUIDANCE_MARKER) * marker_count) is False
