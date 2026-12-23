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
from urllib.parse import quote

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


def _checkout_identity(output: str, *, allow_windows: bool = False) -> str:
    lines = output.splitlines()
    identities = []
    for command, result in zip(lines, lines[1:]):
        if not re.fullmatch(r"[0-9a-f]{40}", result):
            continue
        if re.fullmatch(r"\[command\][^\n]*[/ ]git log -1 --format=%H", command) or (allow_windows and command == r'[command]"C:\Program Files\Git\bin\git.exe" log -1 --format=%H'):
            identities.append(result)
    if len(identities) != 1:
        raise ValueError("No unique actual checkout from native Checkout code step")
    return identities[0]


def _first_checkout(native: dict[str, object], log: str, repository: str, *, allow_container: bool) -> tuple[str, str] | None:
    """Bind the first action to its own repository, Git result and log segment."""
    try:
        steps = native.get("steps")
        if not isinstance(steps, list) or len(steps) < 2 or steps[0]["name"] != "Set up job":
            return None
        step = steps[1]
        number = 2
        if allow_container and step["name"] == "Initialize containers":
            if len(steps) < 3 or steps[0]["number"] != 1 or step["number"] != 2 or _step(native, "Initialize containers").get("conclusion") != "success":
                return None
            if not _time(step["started_at"]) <= _time(step["completed_at"]) <= _time(steps[2]["started_at"]):
                return None
            step, number = steps[2], 3
        checkout_name = r"(?:Checkout(?: code| repository)?|Run actions/checkout@[^ ]+)"
        if step["number"] != number or not re.fullmatch(checkout_name, step["name"], re.I):
            return None
        if step.get("status") != "completed" or step.get("conclusion") != "success":
            return None
        if sum(other.get("number") == number for other in steps) != 1:
            return None

        # Locate the first runner action before filtering by rounded timestamps.
        # A shell step can share the checkout display name and print fake evidence.
        log = _ANSI.sub("", log)
        groups = re.finditer(r"(?m)^(\S+) ##\[group\]Run (.*?)\r?$", log)
        first = next(groups, None)
        if not first or not re.fullmatch(r"actions/checkout@[\w.-]+", first[2]):
            return None
        start, end = _time(step["started_at"]), _time(step["completed_at"])
        action_start = _time(first[1])
        if start > end or not start <= action_start < end + timedelta(seconds=1):
            return None
        # A later Run group cannot prove that the first header survived.
        # Require strict ordering even when both steps round to one second.
        successor = steps[number] if len(steps) > number else {}
        next_start = _time(successor["started_at"]) if successor.get("started_at") else None
        if len(steps) > number and next_start is None and action_start >= end:
            return None
        if next_start is not None and action_start >= next_start:
            return None
        # Checkout's own subgroups continue after its input block ends. Only
        # the next Run header starts another action, even in the final second.
        following = next(groups, None)
        # If the next checkout shares this second, its output falls inside
        # _step_log's window. Require the delimiter even if only one SHA survived.
        if next_start is not None and next_start <= end and re.fullmatch(checkout_name, successor.get("name", ""), re.I):
            if not following or not re.fullmatch(r"actions/checkout@[\w.-]+", following[2]) or not end <= _time(following[1]) < end + timedelta(seconds=1):
                return None
        if following and following[2].startswith("actions/checkout@") and _time(following[1]) < end + timedelta(seconds=1):
            if successor.get("number") != number + 1 or next_start != end or _time(following[1]) < end:
                return None
        lines = _step_log(log[first.end() : following.start() if following else None], step)
        if re.findall(r"^Syncing repository: (.+)$", lines, re.M) != [repository]:
            return None
        return _checkout_identity(lines, allow_windows=True), lines
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return None


def verify_current_checkout(client: object, repository: str, pr_number: int, head_sha: str, checkout: str, *, subsystem: str, review_base: str | None = None, review_branch: str | None = None) -> str:
    """Authenticate checkout ancestry against the strict current PR identity."""
    api = client.api_for(repository, required_permissions={"contents": "read"}, extra_headers={"Cache-Control": "no-cache"}, subsystem=subsystem)  # type: ignore[attr-defined]

    def ref_sha(ref: str) -> str:
        result = _object(api(f"/repos/{repository}/git/ref/{quote(ref, safe='/')}", verb="GET"))
        obj = _object(result.get("object"))
        sha = obj.get("sha")
        if result.get("ref") != f"refs/{ref}" or obj.get("type") != "commit" or not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("Canonical native ref identity/type/SHA unavailable")
        return sha

    def target() -> tuple[str, str, str, str]:
        pr = _object(client.get_pull_request_metadata_strict(repository, pr_number))  # type: ignore[attr-defined]
        head, base = _object(pr.get("head")), _object(pr.get("base"))
        branch = base.get("ref")
        if (
            pr.get("number") != pr_number
            or pr.get("state") != "open"
            or head.get("sha") != head_sha
            or (review_base is not None and (base.get("sha") != review_base or branch != review_branch))
            or _object(head.get("repo")).get("full_name") != repository
            or _object(base.get("repo")).get("full_name") != repository
            or not isinstance(branch, str)
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", branch)
            or ".." in branch
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in branch.split("/"))
        ):
            raise ValueError("Strict PR head/base/repository identity unavailable")
        actual_base = ref_sha(f"heads/{branch}")
        if ref_sha(f"pull/{pr_number}/head") != head_sha:
            raise ValueError("Canonical PR head ref does not match strict PR head")
        merge = ""
        if checkout != head_sha:
            merge = ref_sha(f"pull/{pr_number}/merge")
            if merge != checkout or pr.get("merge_commit_sha") != merge:
                raise ValueError("Canonical merge ref and strict PR merge identity do not match checkout")
        # base.sha in /pulls can be cached behind the actual branch tip.
        return head["sha"], branch, actual_base, merge

    identity = target()
    head, _branch, base, _merge = identity
    commit = _object(api(f"/repos/{repository}/git/commits/{checkout}", verb="GET"))
    if commit.get("sha") != checkout:
        raise ValueError("Native checkout commit identity mismatch")
    if checkout != head:
        parents = commit.get("parents")
        if not isinstance(parents, list) or len(parents) != 2 or [_object(parent).get("sha") for parent in parents] != [base, head]:
            raise ValueError("Checkout is neither exact PR head nor native synthetic merge of current base and head")
    if target() != identity:
        raise ValueError("Canonical PR refs changed during checkout verification")
    return base


def ordinary_checkout(native: dict[str, object], log: str, repository: str, head: str, merge_sha: object, pr_number: int) -> tuple[str, str]:
    kind, sha, _ = checkout_evidence(native, log, repository, head, merge_sha, pr_number)
    return kind, sha


def checkout_evidence(native: dict[str, object], log: str, repository: str, head: str, merge_sha: object, pr_number: int, *, strong: bool = False) -> tuple[str, str, str]:
    """The logged parent is a candidate only, never canonical ref authority."""
    unknown = ("unknown", "", "")
    evidence = _first_checkout(native, log, repository, allow_container=True)
    if evidence is None:
        return unknown
    sha, lines = evidence
    checkout_ref = re.search(rf"^\[command\][^\n]*[/ ]git checkout .*refs/remotes/pull/{pr_number}/merge$", lines, re.M)
    merge = re.search(rf"^HEAD is now at ([0-9a-f]{{7,40}}) Merge {head} into ([0-9a-f]{{40}})$", lines, re.M)
    if strong and len(re.findall(r"^HEAD is now at .* Merge ", lines, re.M)) > 1:
        return unknown
    if sha == head:
        if strong and (checkout_ref or merge):
            return unknown
        return "standalone_head", sha, ""
    if checkout_ref and merge and sha.startswith(merge[1]):
        return "synthetic_merge", sha, merge[2]
    if not strong and sha == merge_sha:
        return "synthetic_merge", sha, ""
    return "other", sha, ""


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


# These are native workflow/job selectors, independent of issue numbers.
_SCENARIO_STEPS = {
    (".github/workflows/native-ime-regression.yml", "ubuntu-firefox-fcitx5"): (
        ("Verify native selection observer and live controls", "fcitx5-mozc-reference"),
        ("Native Firefox/Fcitx5 placement regression", "firefox-native"),
    ),
    (".github/workflows/ci.yml", JOB_NAME): (("Exercise real isolated package acquisition", "nonroot-success"),),
}
_DIRECT_CASES = frozenset("""success observed-lookalike-rejected observed-total-failure-no-legacy observed-partial-fallback microsoft-only-no-ubuntu unavailable missing missing-unusable-browser nonroot-playwright-slow
    observed-layout-failover observed-unsafe-rejected microsoft-unrelated-403 install-failure slow prepared-inputs-missing prepared-inputs-mismatched nonroot-success
    observed-azure-layout-failover observed-azure-total-failure observed-azure-unsafe-rejected observed-azure-security-unavailable observed-base-only-fallback
    observed-west-primary-ready observed-west-failover observed-west-failed-candidate observed-west-missing-candidate observed-west-unsuitable-candidate""".split())
_DETAILS = {
    "fcitx5-mozc-reference": r"composition=active selected=[1-9]\d* changed=[1-9]\d* controls=passed",
    "firefox-native": r"browser=firefox engine=fcitx5-mozc scenarios=[1-9]\d* controls=passed",
    "nonroot-success": r"source=authenticated uid=([1-9]\d*) cache_owner=\1 firefox_revision=([1-9][0-9]*) locked_revision=\2 launched=true",
}


def scenario_profile(repository: str, path: str, name: str) -> tuple[tuple[str, str], ...] | None:
    return _SCENARIO_STEPS.get((path, name)) if repository.lower() == "outliner-online/outliner" else None


def hosted_scenarios(repository: str, path: str, name: str, native: dict, log: str, head: str) -> tuple[str, ...] | None:
    """None means unprofiled. Empty means required evidence is unavailable."""
    profile = scenario_profile(repository, path, name)
    if not profile:
        return None
    try:
        results = []
        if len(re.findall(r"(?m)^\S+ AC_TEST_", log)) != 2 * len(profile):
            return ()
        previous = native["steps"][1]
        for label, scenario in profile:
            step = _step(native, label)
            if step["conclusion"] != "success" or step["number"] <= previous["number"] or _time(step["started_at"]) < _time(previous["completed_at"]):
                return ()
            previous = step
            lines = _step_log(log, step)
            identity = f"{scenario} {head} {native['run_id']} {native['run_attempt']}"
            entry = f"AC_TEST_START {identity}"
            finish = f"AC_TEST_PASS {identity} "
            records = [line for line in lines.splitlines() if line.startswith("AC_TEST_")]
            if len(records) != 2 or records[0] != entry or not re.fullmatch(re.escape(finish) + _DETAILS[scenario], records[1]):
                return ()
            results.append(records[1])
            if scenario == "nonroot-success":
                body = lines.split(entry, 1)[1].split(finish, 1)[0]
                if len(re.findall(r"(?m)^[\w-]+: elapsed=", lines)) != len(_DIRECT_CASES):
                    return ()
                summaries = re.findall(r"(?m)^([\w-]+): elapsed=([0-9]+(?:\.[0-9]+)?)ms exit=(-?\d+)$", body)
                if len(summaries) != len(_DIRECT_CASES) or {case for case, _, _ in summaries} != _DIRECT_CASES:
                    return ()
                for case, elapsed, code in summaries:
                    if code != "0" or not 0 < float(elapsed) < 1800000 or len(elapsed) > 20:
                        return ()
                    results.append(f"{case}: elapsed={elapsed}ms exit={code}")
        return tuple(results)
    except (KeyError, IndexError, ValueError, TypeError, AttributeError, OverflowError):
        return ()


def standalone_checkout(native: dict, log: str, repository: str, head: str) -> bool:
    """Only the first native action may establish the checkout."""
    evidence = _first_checkout(native, log, repository, allow_container=False)
    return evidence is not None and evidence[0] == head
