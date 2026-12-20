"""A single ordinary review's bounded alternative-verification episode.

Live authority exists only in a freshly constructed controller instance.
Observations contain identities and facts, never runnable recovery requests.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import uuid
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from .logger_config import get_logger
from .requirement_contract import is_explicit_test_deliverable
from .validation_runners import DynamicCheckExecution, ProbeCandidateRecord, ProbeEpisodeObservation, VerificationExecutionMetadata, original_probe_adjudicated, verification_execution_metadata
from .verification_probes import ProbeContext, VerificationProbeRequest, VerificationProbeSubject, parse_verification_probe_request

if TYPE_CHECKING:
    from .adversarial_validator import AdversarialValidationResult


logger = get_logger(__name__)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _id() -> str:
    return uuid.uuid4().hex


def _same_target(state: ProbeEpisodeObservation, receipt: DynamicCheckExecution | VerificationExecutionMetadata) -> bool:
    return (receipt.repository, receipt.pr_number, receipt.base_sha, receipt.validation_snapshot, receipt.requirement_ids) == (state.repository, state.pr_number, state.base_sha, state.validation_snapshot, state.requirement_ids)


def has_observed_recovery(state: ProbeEpisodeObservation) -> bool:
    """Check retained episode facts without creating an executable request."""
    if (
        state.disposition != "recovered"
        or not state.attempt_id
        or not state.episode_id
        or not state.alternative_id
        or not state.first_non_start_reason
        or state.evidence_accepted is not True
        or not isinstance(state.evidence_digest, str)
        or not re.fullmatch("[a-f0-9]{64}", state.evidence_digest)
        or not state.candidates
        or state.recovery_consumed is not True
        or state.adjudication_status != "completed"
    ):
        return False
    first = state.candidates[0]
    if (
        not first.candidate_id
        or first.parent_id != state.episode_id
        or first.candidate_id != state.alternative_parent
        or first.candidate_id == state.alternative_id
        or not first.admission
        or not first.admission.invocation_id
        or first.started is not False
        or first.completed is not False
        or first.returncode is not None
        or first.admission.generated_started is not False
        or first.admission.release_attempted is not False
        or (first.admission.attempt_id, first.admission.review_id, first.admission.head_sha) != (state.attempt_id, state.review_id, state.head_sha)
    ):
        return False
    if state.alternative_method == "static":
        return len(state.candidates) == 1 and state.alternative_outcome == "cited" and state.execution_consumed is False and state.started is state.completed is False and state.returncode is None
    if not (state.execution_consumed is True and state.started is state.completed is True and type(state.returncode) is int and state.returncode >= 0 and state.alternative_outcome == "completed"):
        return False
    if state.alternative_method == "native":
        return len(state.candidates) == 1 and isinstance(state.native_target_digest, str) and bool(re.fullmatch("[a-f0-9]{64}", state.native_target_digest))
    if state.alternative_method != "probe" or len(state.candidates) != 2:
        return False
    second = state.candidates[-1]
    return (
        second.candidate_id == state.alternative_id
        and second.parent_id == first.candidate_id
        and second.admission is not None
        and second.started is second.completed is True
        and second.returncode == state.returncode
        and second.admission.classification == "ALLOW"
        and second.admission.generated_started is True
        and second.admission.usable is True
        and (second.admission.attempt_id, second.admission.review_id, second.admission.head_sha) == (state.attempt_id, state.review_id, state.head_sha)
        and second.admission.invocation_id != first.admission.invocation_id
        and second.admission.source_digest != first.admission.source_digest
    )


def _corroborated_recovery(state: ProbeEpisodeObservation, receipt: VerificationExecutionMetadata) -> bool:
    """Restoration also requires the process receipt to match the linked episode."""
    if not has_observed_recovery(state) or receipt.adjudication_status != "completed" or receipt.verification_phase != "adjudication":
        return False
    if receipt.started is not state.started or receipt.completed is not state.completed or receipt.returncode != state.returncode:
        return False
    last = state.candidates[-1].admission
    if last is None:
        return False
    if state.alternative_method == "static":
        return receipt.execution_kind == "probe" and receipt.execution_outcome == "not_started" and receipt.invocation_id == last.invocation_id and receipt.probe == replace(last, adjudication_status="completed")
    if receipt.execution_outcome != "completed" or type(receipt.returncode) is not int:
        return False
    if state.alternative_method == "native":
        return (
            receipt.execution_kind == "test"
            and receipt.probe is None
            and bool(receipt.requested_target)
            and state.native_target_digest == _digest(receipt.requested_target)
            and receipt.error_stage is None
            and receipt.executed_sha == receipt.final_sha == state.head_sha
            and (receipt.preparation is None or receipt.preparation.status == "ready")
        )
    return receipt.probe == replace(last, adjudication_status="completed") and original_probe_adjudicated(receipt)


def _corroborated_original(state: ProbeEpisodeObservation, receipt: VerificationExecutionMetadata) -> bool:
    if state.recovery_consumed or not state.execution_consumed or len(state.candidates) != 1:
        return False
    first = state.candidates[0]
    return (
        bool(first.candidate_id)
        and first.parent_id == state.episode_id
        and first.admission is not None
        and bool(first.admission.invocation_id)
        and (first.admission.attempt_id, first.admission.review_id, first.admission.head_sha) == (state.attempt_id, state.review_id, state.head_sha)
        and first.started is first.completed is state.started is state.completed is True
        and first.returncode == state.returncode == receipt.returncode
        and state.adjudication_status == "completed"
        and not state.alternative_id
        and receipt.probe == replace(first.admission, adjudication_status="completed")
        and original_probe_adjudicated(receipt)
    )


def restored_episode(receipt: VerificationExecutionMetadata, attempt_id: str) -> ProbeEpisodeObservation:
    state = receipt.episode
    if not state:
        return ProbeEpisodeObservation(terminal_reason="legacy")
    incomplete = (
        state.disposition not in {"original", "recovered", "unrecovered", "unknown"}
        or not state.episode_id
        or not state.requirement_ids
        or not isinstance(state.behavior_digest, str)
        or not re.fullmatch("[a-f0-9]{64}", state.behavior_digest)
        or (state.disposition in {"original", "recovered"} and not _same_target(state, receipt))
        or receipt.probe_episode_id != state.episode_id
        or type(state.recovery_consumed) is not bool
        or type(state.execution_consumed) is not bool
        or bool(attempt_id and state.attempt_id and attempt_id != state.attempt_id)
    )
    if state.disposition == "recovered" and not _corroborated_recovery(state, receipt):
        incomplete = True
    if state.disposition == "original" and not _corroborated_original(state, receipt):
        incomplete = True
    if incomplete:
        return replace(state, disposition="unknown", evidence_accepted=None, terminal_reason="incomplete_observation")
    return state


def _citation(root: Path, head: str, entry: object, *, test: bool = False) -> str:
    """Corroborate a bounded, reviewer-supplied excerpt against a regular admitted blob."""
    from .adversarial_validator import is_test_file

    if not isinstance(entry, dict) or set(entry) != {"path", "line", "quote"}:
        raise ValueError("missing_citation")
    path, line, quote = entry["path"], entry["line"], entry["quote"]
    if not isinstance(path, str) or not 0 < len(path) <= 512 or not path.isprintable() or path.startswith(("/", "-")) or ".." in PurePosixPath(path).parts or str(PurePosixPath(path)) != path:
        raise ValueError("invalid_path")
    if test:
        item = PurePosixPath(path)
        test_path = any(part.lower() in {"test", "tests"} for part in item.parts[:-1]) or re.search(r"(?:^test_|[._-](?:test|spec)\.)", item.name.lower())
        if not (is_test_file(path) and test_path) or item.suffix.lower() in {"", ".md", ".rst", ".txt", ".adoc", ".json", ".html"}:
            raise ValueError("unbound_test")
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head):
        raise ValueError("unbound_citation")
    if type(line) is not int or line < 1 or not isinstance(quote, str) or not 4 <= len(quote.strip()) <= 512:
        raise ValueError("invalid_excerpt")

    def git(*args: str) -> bytes:
        return subprocess.run(["git", "--no-replace-objects", "--literal-pathspecs", *args], cwd=root, timeout=5, capture_output=True, check=True).stdout

    tree = git("ls-tree", "-z", head, "--", path)
    header, _, name = tree.partition(b"\t")
    if name != path.encode() + b"\0" or not re.fullmatch(rb"100(?:644|755) blob [0-9a-f]{40,64}", header):
        raise ValueError("untracked_citation")
    blob = header.split()[-1].decode("ascii")
    if not 0 < int(git("cat-file", "-s", blob)) <= 1024 * 1024:
        raise ValueError("oversized_blob")
    lines = git("cat-file", "blob", blob).decode().splitlines()
    if line > len(lines) or quote not in lines[line - 1]:
        raise ValueError("unverified_excerpt")
    return quote


def _requires_test(requirement: str) -> bool:
    # A claimed production observation cannot by itself discharge an explicit
    # committed-test obligation. Existing gap and manifest checks still apply.
    if is_explicit_test_deliverable(requirement):
        return True
    deliverable = r"\b(?:committed|permanent|checked[- ]in) (?:regression )?(?:tests?|coverage)\b"
    return bool(re.search(rf"(?:\b(?:must|shall|requires?)\b(?:(?!\b(?:not|without|never)\b)[^.\n]){{0,80}}{deliverable}|{deliverable}\s+(?:are|is)\s+(?:required|mandatory))", requirement, re.I))


class ProbeVerificationEpisode:
    """Own both local budgets, including the point of uncertainty on each call."""

    def __init__(self, subject: VerificationProbeSubject, original: VerificationProbeRequest, context: ProbeContext, root: Path) -> None:
        self.original = original
        self.root = root
        self.requirements = dict(context.requirements)
        self.static_evidence: dict[str, str] = {}
        self.observation = ProbeEpisodeObservation(
            episode_id=_id(),
            repository=subject.repository,
            pr_number=subject.pr_number,
            attempt_id=context.attempt_id,
            review_id=context.review_id,
            head_sha=subject.head_sha,
            base_sha=subject.base_sha,
            validation_snapshot=subject.validation_snapshot,
            requirement_ids=original.requirement_ids,
            behavior_digest=_digest((original.requirement_ids, original.intended_behavior, original.target_code)),
            recovery_consumed=False,
            execution_consumed=False,
            disposition="open",
        )

    def _observe_submission(self, kind: str) -> None:
        """An interrupted invocation can be visible before any result exists."""
        from .review_capture import validation_evidence

        state = self.observation
        pending = DynamicCheckExecution(
            execution_kind=kind,
            repository=state.repository,
            pr_number=state.pr_number,
            base_sha=state.base_sha,
            validation_snapshot=state.validation_snapshot,
            requirement_ids=state.requirement_ids,
            episode=state,
        )
        try:
            validation_evidence.observe_verification_execution(verification_execution_metadata(pending, phase="admission"))
        except Exception as exc:
            logger.warning("Unable to record pending verification ({})", type(exc).__name__)

    @property
    def may_recover(self) -> bool:
        state = self.observation
        return bool(state.disposition == "open" and state.first_non_start_reason and state.recovery_consumed is False and state.execution_consumed is False and len(state.candidates) == 1)

    def _record_execution(self, execution: DynamicCheckExecution, *, proven_non_start: bool, outcome: str) -> None:
        state = self.observation
        self.observation = replace(
            state,
            execution_consumed=not proven_non_start,
            started=execution.started,
            completed=execution.completed,
            returncode=execution.returncode,
            alternative_outcome=outcome if state.recovery_consumed else "",
        )

    def submit(self, request: VerificationProbeRequest, execute: Callable[[VerificationProbeRequest], DynamicCheckExecution]) -> DynamicCheckExecution:
        state = self.observation
        replacement = bool(state.candidates)
        if state.disposition != "open" or state.execution_consumed is not False or len(state.candidates) >= 2:
            raise ValueError("candidate_budget_exhausted")
        if replacement:
            if state.alternative_method != "probe" or not state.recovery_consumed or not state.first_non_start_reason or state.alternative_outcome != "selected":
                raise ValueError("no_replacement_authority")
            if request.source == self.original.source or (request.requirement_ids, request.intended_behavior, request.target_code) != (self.original.requirement_ids, self.original.intended_behavior, self.original.target_code):
                raise ValueError("duplicate_or_different_behavior")
        elif request != self.original:
            raise ValueError("wrong_initial_candidate")
        entry = ProbeCandidateRecord(state.alternative_id if replacement else _id(), state.alternative_parent if replacement else state.episode_id)
        # Charge before handing off. Only the admission controller can establish
        # an authoritative non-start, including when the transport fails.
        self.observation = replace(state, candidates=(*state.candidates, entry), execution_consumed=True, started=None, completed=None)
        self._observe_submission("probe")
        execution = execute(request)
        admission = execution.probe
        entry = replace(entry, admission=admission, started=execution.started, completed=execution.completed, returncode=execution.returncode)
        self.observation = replace(self.observation, candidates=(*state.candidates, entry))
        identity_matches = (
            admission is not None
            and bool(admission.invocation_id)
            and (admission.invocation_id, admission.attempt_id, admission.review_id, admission.head_sha) == (execution.invocation_id, state.attempt_id, state.review_id, state.head_sha)
            and _same_target(state, execution)
            and admission.source_digest == hashlib.sha256(request.source.encode()).hexdigest()
        )
        non_start = identity_matches and execution.started is False and admission is not None and admission.generated_started is False and admission.release_attempted is False
        reason = ""
        if non_start and admission:
            reason = (admission.classification_reason if admission.classification in {"DENY", "UNCERTAIN", "ERROR"} else admission.non_execution_reason) or ""
            reason = reason or admission.classification or "preparation_unavailable"
            if not replacement and not execution.target_selection_error and reason not in {"cancelled", "binding_mismatch", "start_unknown"}:
                self.observation = replace(self.observation, first_non_start_reason=reason)
        self._record_execution(execution, proven_non_start=non_start, outcome=reason or execution.execution_outcome)
        return execution

    def reserve_recovery(self) -> None:
        if not self.may_recover:
            raise ValueError("recovery_unavailable")
        state = self.observation
        self.observation = replace(state, recovery_consumed=True, alternative_id=_id(), alternative_parent=state.candidates[0].candidate_id, alternative_outcome="awaiting_response")

    def refuse_alternative(self, reason: str) -> None:
        self.observation = replace(self.observation, alternative_outcome=reason)

    def select(self, answer: Mapping) -> VerificationProbeRequest | str | None:
        state = self.observation
        if state.disposition != "open" or state.alternative_outcome != "awaiting_response" or set(answer) != {"episode_id", "alternative_id", "method", "proposal"} or (answer["episode_id"], answer["alternative_id"]) != (state.episode_id, state.alternative_id):
            raise ValueError("unexpected_recovery_response")
        method, proposal = answer["method"], answer["proposal"]
        if method not in ("probe", "native", "static"):
            raise ValueError("invalid_method")
        self.observation = replace(state, alternative_method=method, alternative_outcome="selected")
        if method == "probe":
            request = parse_verification_probe_request(proposal)
            if request.source == self.original.source:
                self.refuse_alternative("duplicate")
                return None
            if (request.requirement_ids, request.intended_behavior, request.target_code) != (self.original.requirement_ids, self.original.intended_behavior, self.original.target_code):
                raise ValueError("changed_request")
            return request
        if method == "native":
            if not isinstance(proposal, str) or not 0 < len(proposal) <= 512 or proposal != proposal.strip() or not proposal.isprintable():
                raise ValueError("invalid_native_target")
            self.observation = replace(self.observation, native_target_digest=_digest(proposal))
            return proposal
        if not isinstance(proposal, dict) or set(proposal) != set(state.requirement_ids):
            raise ValueError("missing_evidence")
        self.static_evidence = {rid: _citation(self.root, state.head_sha, entry) for rid, entry in proposal.items()}
        self.observation = replace(self.observation, alternative_outcome="cited")
        return None

    def run_native(self, target: str, execute: Callable[[str], DynamicCheckExecution]) -> DynamicCheckExecution:
        state = self.observation
        if state.disposition != "open" or state.execution_consumed is not False or state.alternative_method != "native" or state.alternative_outcome != "selected" or state.native_target_digest != _digest(target):
            raise ValueError("native_budget_exhausted")
        self.observation = replace(state, execution_consumed=True, started=None, completed=None)
        self._observe_submission("test")
        result = execute(target)
        # The ordinary native runner owns the executable and head evidence.
        # Bind its receipt to the same request as the initial non-start.
        result = replace(
            result,
            repository=state.repository if result.repository is None else result.repository,
            pr_number=state.pr_number if result.pr_number is None else result.pr_number,
            base_sha=state.base_sha if result.base_sha is None else result.base_sha,
            validation_snapshot=state.validation_snapshot if result.validation_snapshot is None else result.validation_snapshot,
            requirement_ids=result.requirement_ids or state.requirement_ids,
        )
        self._record_execution(result, proven_non_start=result.started is False, outcome=result.error_stage or result.execution_outcome)
        return result

    def usable_alternative(self, execution: DynamicCheckExecution) -> bool:
        state = self.observation
        if not state.execution_consumed or not execution.started or not execution.completed or execution.execution_outcome != "completed" or type(execution.returncode) is not int or execution.returncode < 0 or not _same_target(state, execution):
            return False
        if execution.verification_error or execution.target_selection_error or execution.capability_error:
            return False
        if state.alternative_method == "native":
            return execution.execution_kind == "test" and state.native_target_digest == _digest(execution.requested_target) and not execution.error_stage and execution.executed_sha == execution.final_sha == state.head_sha and (execution.preparation is None or execution.preparation.status == "ready")
        return bool(state.alternative_method == "probe" and len(state.candidates) == 2 and execution.probe and execution.probe.usable is True)

    def invalidate_generated_evidence(self) -> None:
        state = self.observation
        last = state.candidates[-1]
        if last.admission:
            rejected = replace(last, admission=replace(last.admission, usable=False))
            self.observation = replace(state, candidates=(*state.candidates[:-1], rejected))

    def withhold_unresolved(self, result: AdversarialValidationResult) -> None:
        # The ordinary checks can independently accept findings and other
        # coverage. An unanswered request cannot provide affirmative evidence.
        for entry in result.requirement_coverage:
            if entry.requirement_id in self.observation.requirement_ids and entry.status == "VERIFIED":
                entry.status = "UNVERIFIED"
                entry.evidence = "The requested behavior lacks accepted alternative evidence."
        result.closure_assessment = None
        result.thread_dispositions = []
        if result.result == "PASS":
            result.raw_model_result = result.raw_model_result or result.result
            result.result = "INCONCLUSIVE"
            result.summary = "Alternative verification did not resolve the original request."
            result.diagnostic_category = "verification_probe_unrecovered"
            result.diagnostic_reason = self.observation.alternative_outcome

    def _accepted(self, resolution: object, result: AdversarialValidationResult, execution: DynamicCheckExecution | None) -> bool:
        state = self.observation
        if not isinstance(resolution, dict) or set(resolution) != {"episode_id", "alternative_id", "evidence"} or (resolution["episode_id"], resolution["alternative_id"]) != (state.episode_id, state.alternative_id):
            return False
        evidence = resolution["evidence"]
        if not isinstance(evidence, dict) or set(evidence) != set(state.requirement_ids) or result.result in {"ERROR", "EXHAUSTED"}:
            return False
        for rid, claim in evidence.items():
            if not isinstance(claim, dict) or set(claim) != {"quote", "committed_test"}:
                return False
            quote = claim["quote"]
            if not isinstance(quote, str) or not 4 <= len(quote.strip()) <= 512 or quote.strip().lower() in {"[redacted]", "[truncated]"}:
                return False
            if state.alternative_method == "static":
                if self.static_evidence.get(rid) != quote:
                    return False
            elif not execution or not self.usable_alternative(execution) or (quote not in execution.output and quote not in execution.errors):
                return False
            findings = [finding for finding in result.findings if rid in finding.all_requirement_ids]
            if findings:
                if not any(quote in finding.evidence or quote in finding.counterexample or quote in finding.actual_behavior for finding in findings):
                    return False
                continue
            coverage = [entry for entry in result.requirement_coverage if entry.requirement_id == rid]
            if len(coverage) != 1 or coverage[0].status != "VERIFIED" or quote not in coverage[0].evidence:
                return False
            requires_test = _requires_test(self.requirements[rid]) or any(gap.requirement_id == rid and gap.status == "RESOLVED" for gap in result.test_oracle_gaps)
            if requires_test or claim["committed_test"] is not None:
                corroboration = _citation(self.root, state.head_sha, claim["committed_test"], test=True)
                if corroboration not in coverage[0].evidence:
                    return False
        return True

    def adjudicate(self, resolution: object, result: AdversarialValidationResult, execution: DynamicCheckExecution | None) -> bool:
        """No verdict or exit code counts as evidence of a linked recovery."""
        if self.observation.disposition != "open" or not self.observation.recovery_consumed:
            raise ValueError("no_recovery_to_adjudicate")
        if self.observation.execution_consumed and self.observation.started is None:
            self.observation = replace(self.observation, disposition="unknown", adjudication_status="completed", terminal_reason="start_unknown")
            return False
        try:
            accepted = self._accepted(resolution, result, execution)
        except (KeyError, ValueError, OSError, subprocess.SubprocessError):
            accepted = False
        self.observation = replace(
            self.observation,
            evidence_accepted=accepted,
            evidence_digest=_digest(resolution) if accepted else "",
            adjudication_status="completed",
            disposition="recovered" if accepted else "unrecovered",
            terminal_reason="accepted_alternative" if accepted else "unresolved_request",
        )
        return accepted

    def finish(self, status: str, reason: str) -> None:
        state = self.observation
        if state.disposition == "open":
            known = status == "completed" and state.started is not None
            disposition = "original" if known and not state.recovery_consumed else "unrecovered" if known else "unknown"
            self.observation = replace(state, disposition=disposition, adjudication_status=status, terminal_reason=reason)
