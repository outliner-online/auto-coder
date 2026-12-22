"""Independent, read-only CI input for an admitted Strong audit."""

import json
from dataclasses import asdict
from typing import Any

from .ci_observation import ObservationAvailability
from .ci_review_evidence import CIReviewEvidenceLimits, StrongJobEvidence, collect_ci_review_evidence
from .github_ci_observer import ci_read_phase, is_current_ci_observation, observe_ci

_UNAVAILABLE = '{"availability":"unavailable","jobs":[]}'


def strong_ci_evidence(client: Any, repository: str, pr_number: int, head: str, base: str, requirements: str) -> str:
    """Use a private read phase so evidence cannot replace any gate observation."""
    if client is None:
        return _UNAVAILABLE
    try:
        with ci_read_phase("strong-audit-ci-evidence"):
            permissions = {"actions": "read", "checks": "read"}
            api = client.api_for(repository, required_permissions=permissions, extra_headers={"Cache-Control": "no-cache"}, subsystem="github-ci-observer")
            authority = client.authority_key_for(repository, required_permissions=permissions)
            observation = observe_ci(api, authority, repository, pr_number, head)
            if observation.availability is not ObservationAvailability.KNOWN or not is_current_ci_observation(observation):
                return _UNAVAILABLE
            jobs: list[StrongJobEvidence] = []
            evidence = collect_ci_review_evidence(client, observation, repository, pr_number, head, strong_jobs=jobs, strong_base=base, retrieval_hints=requirements, limits=CIReviewEvidenceLimits(max_preview_logs=0, max_hosted_slices=0))
            if not jobs or evidence.disposition not in {"complete", "partial"}:
                return _UNAVAILABLE
            packet = _UNAVAILABLE
            selected = []
            for job in jobs:
                selected.append(asdict(job))
                candidate = json.dumps({"availability": "selected", "jobs": selected}, separators=(",", ":"))
                if len(candidate) > 16_000:
                    break
                packet = candidate
            return packet if is_current_ci_observation(observation) else _UNAVAILABLE
    except Exception:
        # Optional evidence must never supply provider diagnostics or block review.
        return _UNAVAILABLE
