"""Real JSONL, retention and logger-routing regressions for API access logs."""

import gzip
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path

import pytest
from loguru import logger

from src.auto_coder import github_api_log
from src.auto_coder.logger_config import setup_logger


@pytest.fixture(autouse=True)
def isolated_api_logging(monkeypatch):
    github_api_log.shutdown_github_api_logging()
    logger.remove()
    logger.configure(patcher=None, extra={})
    monkeypatch.delenv("AUTO_CODER_GITHUB_API_LOG_ENABLED", raising=False)
    monkeypatch.delenv("LLM_LOGGING_DISABLED", raising=False)
    yield
    github_api_log.shutdown_github_api_logging()
    logger.remove()
    logger.configure(patcher=None, extra={})
    logger.add(sys.stderr)


def read_events(directory):
    events = []
    for path in directory.glob("requests-*.jsonl*"):
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as stream:
            events.extend(json.loads(line) for line in stream)
    return events


def test_stdout_and_daily_file_are_independent_of_general_log_level(tmp_path, monkeypatch, capsys):
    api_directory = tmp_path / "api"
    ordinary_path = tmp_path / "application.log"
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_DIR", str(api_directory))
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_ENABLED", "1")
    monkeypatch.setenv("AUTO_CODER_FILE_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("AUTO_CODER_INSTANCE_NAME", "release")
    setup_logger(log_level="ERROR", log_file=str(ordinary_path))
    logger.configure(extra={"unrelated_secret": "must-not-be-serialized"})
    logger.bind(github_request={"attempt_id": "legacy"}).debug("github_request_diagnostic legacy")
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "one", "status": 200})
    logger.error("ordinary-message")
    logger.complete()

    records = read_events(api_directory)
    assert len(records) == 1
    record = records[0]
    assert record["event"] == "wire_response"
    assert record["attempt_id"] == "one"
    assert record["status"] == 200
    assert record["schema_version"] == 1
    assert record["instance"] == "release"
    assert record["process_id"] == os.getpid()
    assert record["filename"] == "test_github_api_log.py"
    assert record["function"] == "test_stdout_and_daily_file_are_independent_of_general_log_level"
    assert record["line"] > 0
    assert datetime.fromisoformat(record["timestamp"]).utcoffset() == timedelta(0)
    assert "must-not-be-serialized" not in json.dumps(record)
    stdout_lines = capsys.readouterr().out.splitlines()
    assert len(stdout_lines) == 1
    assert json.loads(stdout_lines[0]) == record
    ordinary = ordinary_path.read_text()
    assert "ordinary-message" in ordinary
    assert "wire_response" not in ordinary
    assert "github_request_diagnostic" not in ordinary


def test_disabled_logging_creates_no_files_or_output(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "api"
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_ENABLED", "0")
    github_api_log.setup_github_api_logging(directory)
    github_api_log.emit_github_api_event({"event": "wire_response"})
    assert not directory.exists()
    assert capsys.readouterr().out == ""
    monkeypatch.delenv("AUTO_CODER_GITHUB_API_LOG_ENABLED")
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_DIR", str(directory))
    github_api_log.setup_github_api_logging()
    github_api_log.emit_github_api_event({"event": "wire_response"})
    assert not directory.exists()


def test_existing_file_disable_preserves_stdout_only(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "api"
    monkeypatch.setenv("LLM_LOGGING_DISABLED", "1")
    github_api_log.setup_github_api_logging(directory)
    github_api_log.emit_github_api_event({"event": "wire_failure"})
    assert not directory.exists()
    assert json.loads(capsys.readouterr().out)["event"] == "wire_failure"


def test_daily_rotation_compresses_prior_day_and_keeps_valid_json(tmp_path, monkeypatch):
    clock = [datetime(2026, 12, 1, 23, 59, tzinfo=timezone.utc)]
    monkeypatch.setattr(github_api_log, "_utc_now", lambda: clock[0])
    github_api_log.setup_github_api_logging(tmp_path)
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "before"})
    clock[0] += timedelta(minutes=2)
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "after"})

    assert len(list(tmp_path.glob("*.jsonl"))) == 1
    assert len(list(tmp_path.glob("*.jsonl.gz"))) == 1
    assert {record["attempt_id"] for record in read_events(tmp_path)} == {"before", "after"}
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in tmp_path.iterdir())


def test_idle_cleanup_prunes_dead_writers_and_own_logs_without_new_request(tmp_path, monkeypatch):
    clock = [datetime(2026, 12, 1, 12, tzinfo=timezone.utc)]
    monkeypatch.setattr(github_api_log, "_utc_now", lambda: clock[0])
    monkeypatch.setattr(github_api_log, "_CLEANUP_INTERVAL_SECONDS", 0.01)
    expired = tmp_path / "requests-2026-11-20-old-9-123456abcdef.jsonl.gz"
    expired.write_text("expired")
    interrupted = tmp_path / "requests-2026-11-20-old-9-123456abcdef.jsonl.gz.tmp"
    interrupted.write_text("incomplete compression")
    unrelated = tmp_path / "manual-report.jsonl"
    unrelated.write_text("keep")
    github_api_log.setup_github_api_logging(tmp_path)
    assert not expired.exists()
    assert not interrupted.exists()
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "idle"})
    assert read_events(tmp_path)[0]["attempt_id"] == "idle"

    clock[0] += timedelta(days=8)
    deadline = time.monotonic() + 2
    while list(tmp_path.glob("requests-*.jsonl*")) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert list(tmp_path.glob("requests-*.jsonl*")) == []
    assert unrelated.read_text() == "keep"
    state = github_api_log._state
    assert state is not None and state.thread is not None and state.thread.daemon
    github_api_log.shutdown_github_api_logging()
    assert not state.thread.is_alive()


def test_reconfiguration_and_external_handler_removal_do_not_duplicate_records(tmp_path, capsys):
    github_api_log.setup_github_api_logging(tmp_path)
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "one"})
    logger.remove()
    github_api_log.setup_github_api_logging(tmp_path)
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "two"})
    assert sorted(record["attempt_id"] for record in read_events(tmp_path)) == ["one", "two"]
    assert len(capsys.readouterr().out.splitlines()) == 2


def test_serialization_and_file_write_failures_do_not_escape(tmp_path, monkeypatch):
    github_api_log.setup_github_api_logging(tmp_path)
    github_api_log.emit_github_api_event({"event": "invalid", "value": object()})
    assert not list(tmp_path.glob("*.jsonl"))

    def unavailable(_self, _message):
        raise OSError("disk full")

    monkeypatch.setattr(github_api_log._DailyJsonlSink, "write", unavailable)
    github_api_log.emit_github_api_event({"event": "wire_response"})
    github_api_log.shutdown_github_api_logging()
    unavailable_directory = tmp_path / "file"
    unavailable_directory.write_text("not a directory")
    github_api_log.setup_github_api_logging(unavailable_directory)
    github_api_log.emit_github_api_event({"event": "wire_response"})


def test_two_processes_keep_independent_jsonl_files(tmp_path):
    code = """
import sys
from pathlib import Path
from loguru import logger
from src.auto_coder.github_api_log import setup_github_api_logging, emit_github_api_event, shutdown_github_api_logging
logger.remove()
setup_github_api_logging(Path(sys.argv[1]), enabled=True)
for index in range(5):
    emit_github_api_event({'event': 'wire_response', 'attempt_id': str(index)})
shutdown_github_api_logging()
"""
    root = Path(__file__).resolve().parents[1]
    children = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path)], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
    for child in children:
        stdout, stderr = child.communicate(timeout=20)
        assert child.returncode == 0, stderr
        assert len(stdout.splitlines()) == 5
    assert len(list(tmp_path.glob("*.jsonl"))) == 2
    records = read_events(tmp_path)
    assert len(records) == 10
    assert len({record["process_id"] for record in records}) == 2
    assert len({record["process_run_id"] for record in records}) == 2


def test_closed_stdout_does_not_suppress_available_file(tmp_path, monkeypatch):
    stream = StringIO()
    monkeypatch.setattr(sys, "stdout", stream)
    github_api_log.setup_github_api_logging(tmp_path)
    stream.close()
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "written"})
    assert [record["attempt_id"] for record in read_events(tmp_path)] == ["written"]


def test_in_flight_attempt_survives_logger_reconfiguration(tmp_path, monkeypatch):
    from scripts.summarize_github_api_logs import summarize

    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_ENABLED", "1")
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_DIR", str(tmp_path / "api"))
    payload = {"attempt_id": "one", "api_origin": "https://api.github.com", "quota_key": "user:42"}
    setup_logger(log_level="ERROR", log_file=str(tmp_path / "ordinary.log"))
    github_api_log.emit_github_api_event({**payload, "event": "wire_start"})
    setup_logger(log_level="ERROR", log_file=str(tmp_path / "ordinary.log"))
    github_api_log.emit_github_api_event({**payload, "event": "wire_response", "status": 200})

    rows = read_events(tmp_path / "api")
    assert len(rows) == 2
    assert len({row["process_run_id"] for row in rows}) == 1
    summary = summarize([tmp_path / "api"])
    assert summary.total_attempts == 1
    assert summary.groups[0].incomplete == 0
    assert summary.groups[0].http_responses == 1


def test_explicit_stderr_routing_preserves_data_stdout(tmp_path, monkeypatch, capsys):
    directory = tmp_path / "api"
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_ENABLED", "1")
    monkeypatch.setenv("AUTO_CODER_GITHUB_API_LOG_DIR", str(directory))
    setup_logger(log_level="ERROR", log_file=str(tmp_path / "ordinary.log"), stream=sys.stderr)
    github_api_log.emit_github_api_event({"event": "wire_response", "attempt_id": "routed"})
    print("requested-data")

    captured = capsys.readouterr()
    assert captured.out == "requested-data\n"
    assert json.loads(captured.err)["attempt_id"] == "routed"
    assert [record["attempt_id"] for record in read_events(directory)] == ["routed"]
