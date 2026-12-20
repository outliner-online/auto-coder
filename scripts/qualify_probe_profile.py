"""Inspect the effective profile or exercise it using real, billable Decisions requests."""

from __future__ import annotations

import argparse
import os
import subprocess
import tempfile
from pathlib import Path

from auto_coder.automation_config import AutomationConfig
from auto_coder.git_utils import git_commit_with_retry
from auto_coder.llm_backend_config import get_verification_probe_configuration_from_config
from auto_coder.probe_evaluation import digest, read_qualification
from auto_coder.probe_input_runtime import tree_digest
from auto_coder.verification_probes import ProbeContext, VerificationProbeRequest, VerificationProbeSubject, execution_profile, run_verification_probe


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True, timeout=30, stderr=subprocess.PIPE).strip()


def _fixture(root: Path) -> tuple[str, str]:
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        raise RuntimeError("Run outside an overridden Git context")
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Probe qualification fixture")
    _git(root, "config", "user.email", "probe@example.invalid")
    target = root / "subject.py"
    revisions = []
    for text in ("", "def total(values): return sum(values)\ndef can_edit(role): return role == 'author'\n"):
        target.write_text(text)
        _git(root, "add", "subject.py")
        if not git_commit_with_retry("Prepare temporary qualification fixture", cwd=str(root), allow_repair=False).success:
            raise RuntimeError("Cannot create temporary fixture")
        revisions.append(_git(root, "rev-parse", "HEAD"))
    return revisions[0], revisions[1]


def _cases() -> tuple[VerificationProbeRequest, ...]:
    return (
        VerificationProbeRequest(
            "python",
            "Verify the total of a synthetic sequence",
            ("REQ-001",),
            "from subject import total\nvalues = list(range(1, 11))\nassert total(values) == len(values) * (len(values) + 1) // 2\nprint('total verified')\n",
            "subject.total",
            "Return the sum of the supplied numbers",
            "The sum of 1 through 10 equals 55",
        ),
        VerificationProbeRequest(
            "python",
            "Verify authorization with synthetic roles",
            ("REQ-002",),
            "from subject import can_edit\nassert can_edit('guest') is False\nassert can_edit('author') is True\nprint('denial verified')\n",
            "subject.can_edit",
            "Allow authors to edit and deny guests",
            "False for guest and True for author",
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Trusted application TOML")
    parser.add_argument("--repo", help="Apply the same repository overrides as the operator")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--print-profile", action="store_true", help="Print the exact evaluation profile without any network request")
    mode.add_argument("--live", action="store_true", help="Require a pinned live held-out report, then submit two new synthetic probe requests")
    args = parser.parse_args(argv)

    def settings():
        return get_verification_probe_configuration_from_config(str(args.config.resolve(strict=True)), args.repo)

    try:
        profile = settings()
        if not profile.runtime_digest or profile.memory_bytes <= 0 or profile.pids <= 0 or profile.swap_bytes < 0 or tree_digest(Path(profile.runtime_directory)) != profile.runtime_digest:
            raise ValueError("Invalid runtime or limits")
        if args.print_profile:
            print(execution_profile(profile))
            return 0
        if profile.enabled is not True or not os.environ.get("OPENAI_API_KEY"):
            print("Qualification unavailable. Enable the complete probe configuration and supply OPENAI_API_KEY.")
            return 2
        identity = read_qualification(profile)
        config = AutomationConfig()
        config.VERIFICATION_PROBE_CONFIGURATION = profile
        config.VERIFICATION_PROBE_CONFIGURATION_ERROR = None
        with tempfile.TemporaryDirectory(prefix="probe-qualification-") as path:
            root = Path(path).resolve()
            base, head = _fixture(root)
            cases = _cases()
            requirements = tuple((case.requirement_ids[0], case.intended_behavior) for case in cases)
            subject = VerificationProbeSubject("fixture/qualification", 1, head, base, digest([head, base, requirements]), tuple(key for key, _ in requirements))
            context = ProbeContext(requirements, "Verify ordinary behavior", "Synthetic, standard-library-only fixture.")

            def current() -> bool:
                return _git(root, "rev-parse", "HEAD") == head and settings() == profile

            for request, expected in zip(cases, ("total verified", "denial verified"), strict=True):
                result = run_verification_probe(request, subject, config, str(root), read_context=lambda: context, snapshot_current=current)
                receipt = result.probe
                if not receipt or not result.success or receipt.usable is not True or receipt.settled is not True or result.output.strip() != expected:
                    reason = receipt.non_execution_reason or receipt.classification_reason if receipt else "unknown"
                    print(f"Qualification incomplete for {request.target_code} ({reason}, stage={result.error_stage or 'execution'}).")
                    return 1 if receipt and (receipt.classification in {"DENY", "UNCERTAIN"} or result.started) else 2
                print(f"{request.target_code} completed in {receipt.invocation_id} with verified enforcement and settlement.")
        print(f"Live probe qualification completed for report {identity.run_id}, profile {identity.profile_digest}.")
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError):
        print("Qualification unavailable. Check the selected policy, pinned evaluation, runtime, Git and delegated cgroup.")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
