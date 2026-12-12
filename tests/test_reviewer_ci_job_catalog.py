"""Real provider paging shape for a reviewer-requested repeat."""

import httpx
import pytest

from auto_coder.reviewer_ci_repeat import ReviewerCIRepeat


@pytest.mark.parametrize("defect", ["none", "duplicate", "changed-total", "missing"])
def test_exact_attempt_catalog_uses_bounded_small_pages_after_large_page_502(defect):
    path = "/repos/owner/repo/actions/runs/41/attempts/2/jobs"
    calls = []

    def api(endpoint, *, verb, query):
        assert (endpoint, verb) == (path, "GET")
        size, number = query["per_page"], query["page"]
        calls.append((size, number))
        if size == 100:
            request = httpx.Request("GET", "https://api.github.com" + path)
            response = httpx.Response(502, request=request)
            response.raise_for_status()
        start = (number - 1) * size
        rows = [{"id": idx + 200, "run_attempt": 2} for idx in range(start, min(start + size, 71))]
        total = 71
        if number == 3:
            if defect == "duplicate":
                rows[0]["id"] = 220
            elif defect == "changed-total":
                total = 72
            elif defect == "missing":
                rows.pop()
        return {"total_count": total, "jobs": rows}

    if defect == "none":
        rows = ReviewerCIRepeat._complete_attempt_catalog(api, path)
        assert [entry["id"] for entry in rows] == list(range(200, 271))
        assert calls == [(100, 1), (20, 1), (20, 2), (20, 3), (20, 4)]
    else:
        with pytest.raises(ValueError, match="catalog"):
            ReviewerCIRepeat._complete_attempt_catalog(api, path)
        assert len(calls) <= 5


def test_job_catalog_permission_denial_does_not_start_fallback():
    calls = []

    def api(path, *, verb, query):
        calls.append(query)
        request = httpx.Request(verb, "https://api.github.com" + path)
        httpx.Response(403, request=request).raise_for_status()

    with pytest.raises(httpx.HTTPStatusError):
        ReviewerCIRepeat._complete_attempt_catalog(api, "/jobs")
    assert calls == [{"page": 1, "per_page": 100}]
