"""Short-lived, payload-only GitHub API access logs using Loguru."""

from __future__ import annotations

import atexit
import gzip
import json
import os
import re
import shutil
import sys
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, TextIO, cast

from loguru import logger

if TYPE_CHECKING:
    from loguru import Record

_RETENTION_DAYS = 7
_CLEANUP_INTERVAL_SECONDS = 3600.0
_FILE_NAME = re.compile(r"^requests-(\d{4}-\d{2}-\d{2})-[A-Za-z0-9_.-]+-\d+-[0-9a-f]{12}\.jsonl(?:\.gz(?:\.tmp)?)?$")
_FALSE_VALUES = {"0", "false", "no", "off"}
_TRUE_VALUES = {"1", "true", "yes", "on"}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _default_directory() -> Path:
    configured = os.environ.get("AUTO_CODER_GITHUB_API_LOG_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    base = os.environ.get("AUTO_CODER_HEALTH_LOG_DIR", "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".auto-coder" / "logs") / "github-api"


def cleanup_github_api_logs(directory: Path, now: datetime | None = None) -> None:
    """Remove only managed files whose entire UTC day is older than seven days."""
    cutoff = (now or _utc_now()) - timedelta(days=_RETENTION_DAYS)
    try:
        paths = list(directory.glob("requests-*.jsonl*"))
    except OSError:
        return
    for path in paths:
        match = _FILE_NAME.fullmatch(path.name)
        if not match:
            continue
        try:
            day_end = datetime.strptime(match.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
            if day_end <= cutoff:
                path.unlink(missing_ok=True)
        except (OSError, ValueError):
            # Another process may prune this file at the same time.
            continue


@dataclass
class _ConsoleSink:
    stream: TextIO

    def write(self, message: str) -> None:
        try:
            self.stream.write(str(message))
            self.stream.flush()
        except Exception:
            # A detached terminal or closed pipe must not suppress the file sink.
            pass


@dataclass
class _DailyJsonlSink:
    directory: Path
    suffix: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_day: str = ""

    def write(self, message: str) -> None:
        now = _utc_now()
        day = now.strftime("%Y-%m-%d")
        with self.lock:
            if day != self.last_day:
                self._maintain(now)
                self.last_day = day
            path = self.directory / f"requests-{day}-{self.suffix}.jsonl"
            # No persistent descriptor: an idle or terminated writer cannot pin
            # an expired file, and separate processes never share a file name.
            descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as output:
                output.write(str(message))

    def maintain(self) -> None:
        with self.lock:
            self._maintain(_utc_now())

    def _maintain(self, now: datetime) -> None:
        cleanup_github_api_logs(self.directory, now)
        current = f"requests-{now:%Y-%m-%d}-{self.suffix}.jsonl"
        for path in self.directory.glob(f"requests-*-{self.suffix}.jsonl"):
            if path.name == current:
                continue
            compressed = path.with_suffix(".jsonl.gz")
            temporary = compressed.with_suffix(".gz.tmp")
            try:
                temporary.touch(mode=0o600, exist_ok=True)
                os.chmod(temporary, 0o600)
                with path.open("rb") as source, gzip.open(temporary, "wb") as target:
                    shutil.copyfileobj(source, target)
                temporary.replace(compressed)
                path.unlink(missing_ok=True)
            except OSError:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass


@dataclass
class _LoggingState:
    instance: str
    run_id: str
    handlers: list[int] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


_state: _LoggingState | None = None
_state_lock = threading.RLock()
_process_id = os.getpid()
_process_run_id = uuid.uuid4().hex[:12]


def _serialize_record(record: Record) -> None:
    extra = record["extra"]
    payload = cast(dict[str, object], extra["github_api_access"])
    document = {
        **payload,
        "schema_version": 1,
        "timestamp": record["time"].astimezone(timezone.utc).isoformat(),
        "instance": extra["github_api_instance"],
        "process_id": record["process"].id,
        "process_run_id": extra["github_api_run_id"],
        "filename": record["file"].name,
        "function": record["function"],
        "line": record["line"],
    }
    # Do not serialize the Loguru record, exception, arbitrary extras or reprs.
    extra["github_api_json"] = json.dumps(document, ensure_ascii=True, allow_nan=False, separators=(",", ":"))


def _is_access_record(record: Record) -> bool:
    return "github_api_access" in record["extra"]


def _maintain_until_stopped(sink: _DailyJsonlSink, stop: threading.Event) -> None:
    while not stop.wait(_CLEANUP_INTERVAL_SECONDS):
        try:
            sink.maintain()
        except Exception:
            # Telemetry maintenance must not terminate the controller.
            pass


def shutdown_github_api_logging() -> None:
    """Release owned handlers and stop the idle-cleanup task on reconfiguration."""
    global _state
    with _state_lock:
        state, _state = _state, None
        if state is None:
            return
        state.stop.set()
        for handler in state.handlers:
            try:
                logger.remove(handler)
            except ValueError:
                # Application tests and logger reconfiguration can remove them.
                pass
    if state.thread is not None and state.thread is not threading.current_thread():
        state.thread.join(timeout=1.0)


def setup_github_api_logging(log_dir: Path | None = None, *, enabled: bool | None = None, stream: TextIO | None = None) -> None:
    """Configure isolated API stdout and daily files without changing API behavior."""
    global _state, _process_id, _process_run_id
    shutdown_github_api_logging()
    configured = os.environ.get("AUTO_CODER_GITHUB_API_LOG_ENABLED", "").strip().lower()
    if enabled is None:
        in_test = "pytest" in sys.modules or "unittest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))
        enabled = configured not in _FALSE_VALUES and (configured in _TRUE_VALUES or log_dir is not None or not in_test)
    if not enabled:
        return
    selected_stream = stream if stream is not None else sys.stdout
    instance = os.environ.get("AUTO_CODER_INSTANCE_NAME", "").strip() or os.environ.get("AUTO_CODER_CHANNEL", "").strip() or "default"
    instance = re.sub(r"[^A-Za-z0-9_.-]", "_", instance)[:80] or "default"
    with _state_lock:
        process_id = os.getpid()
        if process_id != _process_id:
            _process_id, _process_run_id = process_id, uuid.uuid4().hex[:12]
        # Logger reconfiguration must not split a request that is still in flight.
        state = _LoggingState(instance, _process_run_id)
        _state = state
        try:
            state.handlers.append(logger.add(_ConsoleSink(selected_stream), level="INFO", format="<cyan>{extra[github_api_json]}</cyan>", filter=_is_access_record, colorize=bool(getattr(selected_stream, "isatty", lambda: False)()), catch=False, diagnose=False))
        except Exception:
            pass
        try:
            if os.environ.get("LLM_LOGGING_DISABLED", "").strip().lower() in _TRUE_VALUES:
                return
            directory = log_dir or _default_directory()
            directory.mkdir(parents=True, exist_ok=True)
            sink = _DailyJsonlSink(directory, f"{instance}-{os.getpid()}-{state.run_id}")
            sink.maintain()
            state.handlers.append(logger.add(sink, level="INFO", format="{extra[github_api_json]}", filter=_is_access_record, catch=False, diagnose=False))
            state.thread = threading.Thread(target=_maintain_until_stopped, args=(sink, state.stop), name="github-api-log-cleanup", daemon=True)
            state.thread.start()
        except Exception:
            # A missing/unwritable log directory must never stop startup or calls.
            pass


def emit_github_api_event(payload: dict[str, object]) -> None:
    """Emit one safe event; neither serialization nor sink failures escape."""
    with _state_lock:
        state = _state
    if state is None:
        return
    try:
        logger.bind(github_api_access=payload, github_api_instance=state.instance, github_api_run_id=state.run_id).patch(_serialize_record).opt(depth=1).info("github_api_access")
    except Exception:
        pass


atexit.register(shutdown_github_api_logging)
