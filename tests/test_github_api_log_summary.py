from __future__ import annotations

import gzip
import json
import subprocess
import sys
from pathlib import Path

from scripts.summarize_github_api_logs import summarize


def _row(event, attempt, **changes):
    return {
        "schema_version": 1,
        "event": event,
        "timestamp": "2026-12-01T00:00:01Z",
        "process_run_id": "process-one",
        "attempt_id": attempt,
        "operation_id": "operation-one",
        "api_origin": "https://api.github.com",
        "instance": "release",
        "quota_key": "app_installation:1:11",
        "rate_limit_resource": "core",
        "endpoint_template": "/repos/o/r/issues/{id}",
        "subsystem": "ghapi",
        **changes,
    }


def _write(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_interleaved_details_enrich_without_double_counting_or_replacing_wire_evidence(tmp_path):
    path = tmp_path / "requests.jsonl"
    _write(
        path,
        [
            _row("wire_detail", "a", timestamp="2026-12-01T00:00:03Z", quota_key="user:42", classification="secondary_throttled", status=200, rate_limit_remaining=9999),
            _row("wire_start", "a", quota_key="unknown:opaque", rate_limit_resource=None),
            _row("wire_response", "a", quota_key="unknown:opaque", status=403, classification="forbidden_unclassified", rate_limit_remaining=20, rate_limit_used=80, rate_limit_limit=100),
            _row("wire_response", "b", timestamp="2026-12-01T00:00:04Z", quota_key="user:42", status=200, classification="success", rate_limit_remaining=18, rate_limit_used=82, rate_limit_limit=100),
            _row("wire_start", "b", quota_key="user:42", rate_limit_resource=None),
            _row("wire_detail", "c", quota_key="user:42", classification="success"),
        ],
    )
    summary = summarize([path])
    assert summary.total_attempts == 2
    assert summary.orphan_details == 1
    assert len(summary.groups) == 1
    group = summary.groups[0]
    assert group.quota_key == "user:42"
    assert group.attempts == group.http_responses == 2
    assert group.statuses == {"200": 1, "403": 1}
    assert group.classifications == {"secondary_throttled": 1, "success": 1}
    assert group.minimum_remaining == 18
    assert group.latest_snapshot["rate_limit_used"] == 82


def test_actual_revalidation_retries_cache_and_incomplete_sends_are_distinct(tmp_path):
    _write(
        tmp_path / "requests.jsonl",
        [
            _row("wire_start", "initial"),
            _row("wire_response", "initial", status=200, classification="success", rate_limit_remaining=45),
            _row("wire_response", "conditional", status=304, classification="success", rate_limit_remaining=45),
            _row("wire_detail", "conditional", status=200, rate_limit_remaining=999),
            _row("local_cache_hit", "cache", status=200, rate_limit_remaining=1),
            _row("refused", "no-send", classification="refused"),
            _row("wire_failure", "retry-1", quota_key="unknown:one", classification="transport_failure"),
            _row("wire_start", "retry-1", quota_key="unknown:one"),
            _row("wire_response", "retry-2", quota_key="unknown:one", status=200, classification="success"),
            _row("wire_start", "pending", quota_key="unknown:two", rate_limit_resource=None),
            _row("wire_response", "initial", process_run_id="process-two", quota_key="app_installation:2:22", status=200, classification="success"),
        ],
    )
    summary = summarize([tmp_path], ("instance", "endpoint", "subsystem"))
    assert summary.total_attempts == 6
    assert summary.ignored_events == 2
    groups = {group.quota_key: group for group in summary.groups}
    assert groups["app_installation:1:11"].statuses == {"200": 1, "304": 1}
    assert groups["app_installation:1:11"].minimum_remaining == 45
    assert groups["unknown:one"].attempts == 2
    assert groups["unknown:one"].transport_failures == 1
    assert groups["unknown:two"].incomplete == 1
    assert groups["unknown:two"].rate_limit_resource == "unknown"
    assert groups["app_installation:2:22"].attempts == 1
    assert groups["app_installation:1:11"].dimensions == {"instance": "release", "endpoint": "/repos/o/r/issues/{id}", "subsystem": "ghapi"}


def test_compressed_duplicate_inputs_malformed_lines_and_cli_json(tmp_path):
    raw = tmp_path / "requests.jsonl"
    _write(raw, [_row("wire_start", "a"), _row("wire_response", "a", status=200, classification="success")])
    with raw.open("a", encoding="utf-8") as stream:
        stream.write('{"truncated":\n[]\n')
    compressed = tmp_path / "old.jsonl.gz"
    with gzip.open(compressed, "wt", encoding="utf-8") as stream:
        stream.write(json.dumps(_row("wire_response", "b", quota_key="user:8", status=429, classification="primary_throttled", rate_limit_remaining=0)) + "\n")
    summary = summarize([tmp_path, raw])
    assert summary.files == 2
    assert summary.total_attempts == 2
    assert summary.malformed_lines == 2
    command = [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts/summarize_github_api_logs.py"), str(tmp_path), "--json"]
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    output = json.loads(result.stdout)
    assert output["total_attempts"] == 2
    assert output["malformed_lines"] == 2
    assert output["groups"][1]["minimum_remaining"] == 0
    assert result.stderr == ""


def test_unreadable_files_report_partial_results_without_crashing(tmp_path):
    missing = tmp_path / "missing.jsonl.gz"
    summary = summarize([missing])
    assert summary.total_attempts == 0
    assert len(summary.file_errors) == 1
    assert summary.file_errors[0].endswith("FileNotFoundError")
