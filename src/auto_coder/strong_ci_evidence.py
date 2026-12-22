"""Independent, read-only CI input for an admitted Strong audit."""

import json
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from typing import Any, Callable, Iterator

from .ci_observation import CIObservationSnapshot, ObservationAvailability
from .ci_review_evidence import CIReviewEvidenceLimits, StrongJobEvidence, collect_ci_review_evidence
from .github_ci_observer import ci_observation_merge_authority, ci_read_phase, is_current_ci_observation, observe_ci

_UNAVAILABLE = '{"availability":"unavailable","jobs":[]}'


def _collect(client: Any, repository: str, pr_number: int, head: str, base: str, requirements: str) -> tuple[str, CIObservationSnapshot | None]:
    if client is None:
        return _UNAVAILABLE, None
    permissions = {"actions": "read", "checks": "read"}
    api = client.api_for(repository, required_permissions=permissions, extra_headers={"Cache-Control": "no-cache"}, subsystem="github-ci-observer")
    authority = client.authority_key_for(repository, required_permissions=permissions)
    observation = observe_ci(api, authority, repository, pr_number, head)
    if observation.availability is not ObservationAvailability.KNOWN or not is_current_ci_observation(observation):
        return _UNAVAILABLE, None
    jobs: list[StrongJobEvidence] = []
    evidence = collect_ci_review_evidence(client, observation, repository, pr_number, head, strong_jobs=jobs, strong_base=base, retrieval_hints=requirements, limits=CIReviewEvidenceLimits(max_preview_logs=0, max_hosted_slices=0))
    if not jobs or evidence.disposition not in {"complete", "partial"}:
        return _UNAVAILABLE, None
    packet = _UNAVAILABLE
    selected = []
    for job in jobs:
        selected.append(asdict(job))
        candidate = json.dumps({"availability": "selected", "jobs": selected}, separators=(",", ":"))
        if len(candidate) > 16_000:
            break
        packet = candidate
    return packet, observation


@contextmanager
def strong_ci_evidence(client: Any, repository: str, pr_number: int, head: str, base: str, requirements: str) -> Iterator[tuple[str, Callable[[], str]]]:
    """Keep the private observation revocable until the rendered prompt is handed off."""
    with ExitStack() as phase:
        phase.enter_context(ci_read_phase("strong-audit-ci-evidence"))
        try:
            packet, observation = _collect(client, repository, pr_number, head, base, requirements)
        except Exception:
            # Collection is optional. Never swallow admission or execution failures.
            packet, observation = _UNAVAILABLE, None

        def finalize() -> str:
            if observation is None:
                phase.close()
                return _UNAVAILABLE
            # Serialize only the local handoff with durable delivery acceptance.
            # Neither rendering nor provider execution holds the authority barrier.
            with ci_observation_merge_authority(observation) as current:
                phase.close()
                return packet if current else _UNAVAILABLE

        yield packet, finalize
