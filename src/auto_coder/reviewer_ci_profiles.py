"""Fixed evidence readers for controller-allowed existing CI jobs.

Native job/step identities and official artifacts are required in addition to
scenario output. Nothing from a reviewer chooses a path, marker, or parser.
"""

from __future__ import annotations

import hashlib
import io
import math
import re
import zipfile
from datetime import datetime, timedelta
from typing import Callable

DIRECT_RUNNER_OS = "outliner-direct-runner-os-v1"
JOB_NAME = "CI infrastructure / Verify bounded direct-runner OS acquisition"
SCENARIO = "microsoft-unrelated-403"
MEMBER = "direct-runner-os-regression-2.log"
MAX_JOB_LOG_BYTES = 4 * 1024 * 1024
MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
MAX_MEMBER_BYTES = 2 * 1024 * 1024
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SUMMARY = re.compile(r"^microsoft-unrelated-403: elapsed=([0-9]+(?:\.[0-9]+)?)ms exit=(-?[0-9]+)$", re.MULTILINE)
_MARKERS = (
    "MICROSOFT_OVERLAP_FORBIDDEN_READY_REJECTED",
    "MICROSOFT_STALE_FORBIDDEN_OUTCOMES_REJECTED",
    "MICROSOFT_STALE_GENERIC_FAILURE_REJECTED",
    "MICROSOFT_UNRELATED_FIREFOX_LAUNCHED",
    "MICROSOFT_UNRELATED_403_READY",
)


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Invalid native CI object")
    return value


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _step(native: dict, name: str) -> dict:
    steps = native.get("steps")
    if not isinstance(steps, list):
        raise ValueError("Native job steps unavailable")
    selected = [step for step in steps if _object(step).get("name") == name]
    if len(selected) != 1 or selected[0].get("status") != "completed":
        raise ValueError(f"Native step unavailable: {name}")
    return selected[0]


def _step_log(text: str, step: dict) -> str:
    # GitHub step timestamps have second precision. Include that final second,
    # but no other step's lines; command/output matching below is still required.
    start, end = _time(step["started_at"]), _time(step["completed_at"]) + timedelta(seconds=1)
    selected = []
    for line in text.splitlines():
        timestamp, separator, content = line.partition(" ")
        if not separator:
            continue
        try:
            instant = _time(timestamp)
        except ValueError:
            continue
        if start <= instant < end:
            selected.append(_ANSI.sub("", content))
    return "\n".join(selected)


def official_job_log(api: Callable, repository: str, job_id: int) -> str:
    """Fetch the official job log for a controller-approved repetition."""
    raw = api(f"/repos/{repository}/actions/jobs/{job_id}/logs", verb="GET")
    if not isinstance(raw, (str, bytes)):
        raise ValueError("Official job log unavailable")
    payload = raw.encode() if isinstance(raw, str) else raw
    if len(payload) > MAX_JOB_LOG_BYTES:
        raise ValueError("Official job log exceeds 4 MiB processing bound")
    return payload.decode("utf-8", errors="strict")


def actual_checkout(native: dict, text: str) -> str:
    checkout = _step(native, "Checkout code")
    if checkout.get("conclusion") != "success":
        raise ValueError("Checkout step did not succeed")
    return _checkout_identity(_step_log(text, checkout))


def _checkout_identity(output: str) -> str:
    lines = output.splitlines()
    identities = [lines[index + 1] for index, line in enumerate(lines[:-1]) if re.fullmatch(r"\[command\][^\n]*[/ ]git log -1 --format=%H", line) and re.fullmatch(r"[0-9a-f]{40}", lines[index + 1])]
    if len(identities) != 1:
        raise ValueError("No unique actual checkout from native Checkout code step")
    return identities[0]


def ordinary_checkout(native: dict[str, object], log: str, repository: str, head: str, merge_sha: object, pr_number: int) -> tuple[str, str]:
    """Require the first runner action, before any candidate shell step."""
    unknown = ("unknown", "")
    try:
        steps = native.get("steps")
        if not isinstance(steps, list) or len(steps) < 2 or steps[0]["name"] != "Set up job":
            return unknown
        step = steps[1]
        number = 2
        if step["name"] == "Initialize containers":
            if len(steps) < 3 or steps[0]["number"] != 1 or step["number"] != 2 or _step(native, "Initialize containers").get("conclusion") != "success":
                return unknown
            if not _time(step["started_at"]) <= _time(step["completed_at"]) <= _time(steps[2]["started_at"]):
                return unknown
            # A user step with the same display name still has a Run group.
            first = re.search(r"(?m)^(\S+) ##\[group\]Run (.+?)\r?$", log)
            if not first or not re.fullmatch(r"actions/checkout@[\w.-]+", first[2]):
                return unknown
            step, number = steps[2], 3
            if not _time(step["started_at"]) <= _time(first[1]) < _time(step["completed_at"]) + timedelta(seconds=1):
                return unknown
        if step["number"] != number or not re.fullmatch(r"(?:Checkout(?: code| repository)?|Run actions/checkout@[^ ]+)", step["name"], re.I):
            return unknown
        if _step(native, step["name"]).get("conclusion") != "success":
            return unknown
        lines = _step_log(log, step)
        groups = re.findall(r"^##\[group\]Run (.+)$", lines, re.M)
        if not groups or not re.fullmatch(r"actions/checkout@[\w.-]+", groups[0]) or any(group.startswith("actions/checkout@") for group in groups[1:]):
            return unknown
        # A later shell step may share the final second with checkout.
        lines = lines.split("##[group]Run ", 2)[1]
        if re.findall(r"^Syncing repository: (.+)$", lines, re.M) != [repository]:
            return unknown
        sha = _checkout_identity(lines)
        if sha == head:
            return "standalone_head", sha
        checkout_ref = re.search(rf"^\[command\][^\n]*[/ ]git checkout .*refs/remotes/pull/{pr_number}/merge$", lines, re.M)
        merge = re.search(rf"^HEAD is now at ([0-9a-f]{{7,40}}) Merge {head} into [0-9a-f]{{40}}$", lines, re.M)
        if sha == merge_sha or (checkout_ref and merge and sha.startswith(merge[1])):
            return "synthetic_merge", sha
        return "other", sha
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return unknown


def _scenario(text: str) -> dict:
    text = _ANSI.sub("", text)
    summaries = list(_SUMMARY.finditer(text))
    if len(summaries) != 1:
        return {"status": "unknown", "reason": "Scenario did not execute exactly once in this artifact member"}
    summary = summaries[0]
    elapsed, exit_code = float(summary[1]), int(summary[2])
    if not math.isfinite(elapsed) or elapsed <= 0:
        return {"status": "unknown", "reason": "Invalid real elapsed time"}
    if exit_code != 0 or elapsed >= 610000:
        return {"status": "assertion_failure", "elapsed_ms": elapsed, "exit_code": exit_code, "reason": "Scenario exit or strict elapsed-time assertion failed"}
    # The fixture emits the summary before its child output. Stop at the next
    # named scenario summary, so unrelated/canned markers elsewhere cannot count.
    tail = text[summary.end() :]
    next_summary = re.search(r"(?m)^[\w-]+: elapsed=", tail)
    block = tail[: next_summary.start()] if next_summary else tail
    if any(len(re.findall(rf"(?m)^{marker}$", block)) != 1 for marker in _MARKERS):
        return {"status": "unknown", "reason": "Missing or duplicate real Firefox/readiness/control markers in scenario block"}
    return {"status": "success", "elapsed_ms": elapsed, "exit_code": exit_code, "markers": list(_MARKERS), "reason": "Native execution and attempt-bound official artifact verify the shared scenario"}


def direct_runner_os_evidence(api: Callable, repository: str, run_id: int, attempt: int, head_sha: str, checkout_sha: str, native: dict, log: str) -> dict:
    """Verify this production job, not an arbitrary file or generic log PASS."""
    checkout = actual_checkout(native, log)
    if checkout != checkout_sha:
        return {"status": "unknown", "reason": "Actual checkout changed from immutable original binding", "checkout_sha": checkout}
    execution = _step(native, "Exercise real isolated package acquisition")
    if execution.get("conclusion") not in {"success", "failure"}:
        return {"status": "setup_failure", "reason": "Acquisition step did not execute", "checkout_sha": checkout}
    upload = _step(native, "Retain isolated acquisition evidence")
    if upload.get("conclusion") != "success":
        return {"status": "unknown", "reason": "Official artifact upload unavailable", "checkout_sha": checkout}
    name = f"direct-runner-os-regression-{run_id}-{attempt}"
    upload_text = _step_log(log, upload)
    ids = re.findall(rf"(?m)^Artifact {re.escape(name)} successfully finalized\. Artifact ID ([0-9]+)$", upload_text)
    if len(ids) != 1:
        return {"status": "unknown", "reason": "No unique native upload receipt for this run attempt", "checkout_sha": checkout}
    artifact_id = int(ids[0])
    root = f"/repos/{repository}/actions/artifacts/{artifact_id}"
    artifact = _object(api(root, verb="GET"))
    workflow = _object(artifact.get("workflow_run"))
    if artifact.get("id") != artifact_id or artifact.get("name") != name or artifact.get("expired") is not False or workflow.get("id") != run_id or workflow.get("head_sha") != head_sha:
        raise ValueError("Artifact source/run/attempt/head mismatch or expired evidence")
    if not _time(upload["started_at"]) <= _time(artifact["created_at"]) < _time(upload["completed_at"]) + timedelta(seconds=1):
        raise ValueError("Artifact creation is outside the actual upload step")
    if type(artifact.get("size_in_bytes")) is not int or not 0 < artifact["size_in_bytes"] <= MAX_ARTIFACT_BYTES:
        raise ValueError("Artifact exceeds fixed size bound")
    raw = api(f"{root}/zip", verb="GET")
    if not isinstance(raw, bytes) or len(raw) > MAX_ARTIFACT_BYTES:
        raise ValueError("Official artifact archive unavailable or oversized")
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        members = archive.infolist()
        if len(members) > 8 or sum(member.file_size for member in members) > 8 * 1024 * 1024:
            raise ValueError("Archive exceeds member/expanded-size bounds")
        selected = [member for member in members if member.filename == MEMBER]
        if len(selected) != 1 or selected[0].file_size > MAX_MEMBER_BYTES or selected[0].is_dir():
            raise ValueError("Fixed scenario artifact member missing, ambiguous or oversized")
        # Read only a fixed member into memory. No extraction or file creation.
        with archive.open(selected[0]) as stream:
            payload = stream.read(MAX_MEMBER_BYTES + 1)
        if len(payload) > MAX_MEMBER_BYTES:
            raise ValueError("Scenario member exceeds expanded-size bound")
    result = _scenario(payload.decode("utf-8", errors="strict"))
    # Independent official step output must corroborate the artifact's summary.
    native_summaries = list(_SUMMARY.finditer(_step_log(log, execution)))
    if len(native_summaries) != 1 or (float(native_summaries[0][1]), int(native_summaries[0][2])) != (result.get("elapsed_ms"), result.get("exit_code")):
        result = {"status": "unknown", "reason": "Artifact scenario summary is not corroborated by native execution step"}
    if result["status"] == "success" and (native.get("conclusion") != "success" or execution.get("conclusion") != "success"):
        result = {"status": "unknown", "reason": "Successful scenario cannot override a failed native job/step"}
    return {**result, "checkout_sha": checkout, "artifact_id": artifact_id, "artifact_reference": f"https://api.github.com{root}", "artifact_member": MEMBER, "artifact_member_sha256": hashlib.sha256(payload).hexdigest(), "job_log_sha256": hashlib.sha256(log.encode()).hexdigest()}
