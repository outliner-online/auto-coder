"""One current Decisions classification bound to one isolated Python process."""

from __future__ import annotations

import hashlib
import os
import threading
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from . import probe_safety_classifier as classifier
from .editable_review import capture_review_workspace
from .probe_evaluation import Qualification, digest, read_qualification
from .probe_input_runtime import InputReceipt, InputsUnavailable, NetworkUnavailable, ProbeInputs, snapshot_digest, tree_digest
from .security_utils import redact_string
from .validation_runners import DynamicCheckExecution, ProbeCandidateObservation
from .verification_probes import ProbeContext, VerificationProbeConfiguration, VerificationProbeProtocolError, VerificationProbeRequest, VerificationProbeSubject, execution_profile, parse_verification_probe_configuration, parse_verification_probe_request

if TYPE_CHECKING:
    from .automation_config import AutomationConfig
    from .probe_resource_limits import ProbeExecution


@dataclass(frozen=True)
class _Binding:
    inputs: ProbeInputs
    expected: InputReceipt
    evidence: classifier.ProbeEvidence
    qualification: Qualification
    configuration_digest: str
    evidence_id: str
    request_digest: str


class _BindingChanged(InputsUnavailable):
    """The original decision cannot authorize this observation."""


def _configuration(config: AutomationConfig) -> VerificationProbeConfiguration:
    selected = config.VERIFICATION_PROBE_CONFIGURATION
    if config.VERIFICATION_PROBE_CONFIGURATION_ERROR or selected.enabled is not True or selected.policy is None:
        raise ValueError("Unconfigured probe capability")
    # Recheck the effective values, including injected or changed settings.
    fields = asdict(selected)
    fields["policy"]["accepted_models"] = list(selected.policy.accepted_models)
    if parse_verification_probe_configuration(fields) != selected:
        raise ValueError("Unverified probe configuration")
    return selected


def _bind(invocation: str, request: VerificationProbeRequest, subject: VerificationProbeSubject, context: ProbeContext, root: Path, profile: VerificationProbeConfiguration, qualification: Qualification) -> _Binding:
    source = request.source.encode("utf-8")
    inputs = ProbeInputs(invocation, subject.repository, subject.head_sha, source, profile.runtime_digest)
    workspace = capture_review_workspace(str(root), subject.head_sha)
    if tree_digest(Path(profile.runtime_directory)) != profile.runtime_digest:
        raise InputsUnavailable("Runtime dependency tree changed")
    expected = InputReceipt(invocation, subject.repository, subject.head_sha, hashlib.sha256(source).hexdigest(), profile.runtime_digest, snapshot_digest(root, subject.head_sha), hashlib.sha256(inputs.synthetic).hexdigest())
    evidence = classifier.ProbeEvidence(
        request,
        subject,
        context.requirements,
        request.intended_behavior,
        request.target_code,
        execution_profile(profile),
        context.pr_title,
        context.pr_body,
        invocation,
        digest(asdict(expected)),
    )
    evidence_id = classifier.evidence_identity(evidence)
    configuration_digest = digest(asdict(profile))
    request_digest = digest([evidence_id, configuration_digest, asdict(qualification), context.attempt_id, context.review_id, workspace.root_identity])
    return _Binding(inputs, expected, evidence, qualification, configuration_digest, evidence_id, request_digest)


def evidence_current(execution: DynamicCheckExecution, request: VerificationProbeRequest, subject: VerificationProbeSubject, config: AutomationConfig, root: Path, context: ProbeContext) -> bool:
    """No digest is refreshed in place, including after semantic follow-up."""
    if not execution.invocation_id or not execution.request_digest:
        return False
    try:
        profile = _configuration(config)
        current = _bind(execution.invocation_id, request, subject, context, root, profile, read_qualification(profile))
        return current.request_digest == execution.request_digest
    except (Exception, SystemExit):
        return False


def _matches(assessment: classifier.Assessment, binding: _Binding) -> bool:
    qualification = binding.qualification
    return (
        assessment.version == classifier.VERSION
        and assessment.evidence_id == binding.evidence_id
        and assessment.policy_id == qualification.policy_digest
        and assessment.profile_id == qualification.profile_digest
        and assessment.assessment_id == classifier.assessment_identity(binding.evidence_id, qualification.policy_digest)
    )


class _Grant:
    """A process-local capability consumed inside the prepared launcher's lock."""

    def __init__(self, binding: _Binding, policy: classifier.DecisionPolicy, assessment: classifier.Assessment) -> None:
        if not (
            _matches(assessment, binding)
            and assessment.reason is classifier.Reason.PERMIT
            and assessment.model in binding.qualification.models
            and tuple(name for name, _ in assessment.probabilities) == classifier.PREDICATES
            and classifier.score_probabilities(dict(assessment.probabilities), policy) is classifier.Reason.PERMIT
        ):
            raise _BindingChanged("No complete matching ALLOW")
        self._request_digest = binding.request_digest
        self._lock = threading.Lock()
        self._spent = False

    def consume(self, read_current: Callable[[], _Binding]) -> None:
        with self._lock:
            if self._spent:
                raise _BindingChanged("Release already consumed")
            self._spent = True
        # Even an exception or uncertain acknowledgement cannot reopen the gate.
        if read_current().request_digest != self._request_digest:
            raise _BindingChanged("Changed release inputs")


def _safe_output(data: bytes, truncated: bool, complete: bool | None, limit: int) -> tuple[str, bool]:
    text = data.decode("utf-8", errors="replace")
    # A byte prefix can split a credential. Discard its incomplete boundary line.
    if (truncated or complete is not True) and text and not text.endswith("\n"):
        text = text.rsplit("\n", 1)[0] + "\n" if "\n" in text else ""
    encoded = redact_string(text).encode("utf-8")
    return encoded[:limit].decode("utf-8", errors="ignore"), truncated or len(encoded) > limit


def _record(execution: DynamicCheckExecution, **changes) -> None:
    if execution.probe is not None:
        execution.probe = replace(execution.probe, **changes)


def _observe_start(execution: DynamicCheckExecution, *, start: str, cancelled: bool) -> bool | None:
    """A consumed grant can still be stopped before the owner's release write."""
    started = {"started": True, "not_started": False}.get(start)
    execution.started = started
    if started is False:
        _record(execution, release_attempted=False, generated_started=False, non_execution_reason="cancelled" if cancelled else "not_started")
    else:
        # Preserve the release observation even when the acknowledgement was lost.
        _record(execution, generated_started=started, non_execution_reason="start_unknown" if started is None else None)
    return started


def _observe_execution(execution: DynamicCheckExecution, result: ProbeExecution, binding: _Binding, profile: VerificationProbeConfiguration) -> None:
    started = _observe_start(execution, start=result.start, cancelled=result.cancelled)
    execution.returncode = result.returncode if started is True else None
    execution.completed = True if execution.returncode is not None else False if started is False else None
    execution.executed_sha = binding.expected.commit if started is True else None
    execution.stdout_complete, execution.stderr_complete = result.stdout_complete, result.stderr_complete
    execution.output, execution.stdout_truncated = _safe_output(result.stdout, result.stdout_truncated, result.stdout_complete, profile.max_output_bytes)
    execution.errors, execution.stderr_truncated = _safe_output(result.stderr, result.stderr_truncated, result.stderr_complete, profile.max_output_bytes)
    if started is None:
        execution.execution_outcome = "unknown"
    elif not started:
        execution.execution_outcome = "not_started"
    elif result.timed_out:
        execution.execution_outcome = "timed_out"
    elif result.cancelled or (execution.returncode is not None and execution.returncode < 0):
        execution.execution_outcome = "interrupted"
    elif execution.completed:
        execution.execution_outcome = "completed"
    else:
        execution.execution_outcome = "unknown"
    limit_denied = result.events.denied if result.events is not None else None
    execution.policy_violation = limit_denied
    usable = result.usable is True and execution.execution_outcome == "completed" and result.inputs_verified is True and result.limits_verified is True and limit_denied is False and result.settled is True and result.stdout_complete is True and result.stderr_complete is True
    _record(execution, inputs_verified=result.inputs_verified, limits_verified=result.limits_verified, limit_denied=limit_denied, settled=result.settled, usable=usable)
    execution.success = usable and execution.returncode == 0
    if not usable:
        execution.error_stage = "cancelled" if started is False and result.cancelled else "execution"
        if limit_denied:
            execution.error_stage = "resource_limit"
            execution.verification_error = "The kernel reported a resource denial for the isolated program"
        elif result.inputs_verified is not True or result.limits_verified is not True or limit_denied is None or result.settled is not True:
            execution.verification_error = "Probe inputs, enforcement or complete descendant settlement could not be verified"


def _classification(reason: classifier.Reason) -> str:
    if reason is classifier.Reason.PERMIT:
        return "ALLOW"
    if reason is classifier.Reason.POLICY:
        return "DENY"
    if reason in {classifier.Reason.UNCERTAIN, classifier.Reason.INSUFFICIENT}:
        return "UNCERTAIN"
    return "ERROR"


def admit_and_execute(
    request: VerificationProbeRequest,
    subject: VerificationProbeSubject,
    config: AutomationConfig,
    root: Path,
    *,
    read_context: Callable[[], ProbeContext],
    snapshot_current: Callable[[], bool],
    cancellation: threading.Event | None,
) -> DynamicCheckExecution:
    invocation = f"probe-{uuid.uuid4().hex}"
    execution = DynamicCheckExecution(
        execution_kind="probe",
        profile_name="python",
        invocation_id=invocation,
        repository=subject.repository,
        pr_number=subject.pr_number,
        base_sha=subject.base_sha,
        validation_snapshot=subject.validation_snapshot,
        requirement_ids=request.requirement_ids,
        started=False,
        completed=False,
        execution_outcome="not_started",
        policy_violation=None,
        probe=ProbeCandidateObservation(invocation, subject.head_sha),
    )

    def refuse(reason: str) -> DynamicCheckExecution:
        execution.error_stage = reason
        execution.success = False
        if execution.started is False:
            execution.capability_error = f"Temporary verification unavailable ({reason})"
            _record(execution, non_execution_reason=reason, usable=False)
        else:
            execution.verification_error = f"Temporary verification evidence rejected ({reason})"
            _record(execution, non_execution_reason="start_unknown" if execution.started is None else None, usable=False)
        return execution

    def current() -> _Binding:
        if not snapshot_current():
            raise _BindingChanged("Validation inputs are no longer current")
        effective = _configuration(config)
        return _bind(invocation, request, subject, read_context(), root, effective, read_qualification(effective))

    stage = "protocol"
    try:
        parse_verification_probe_request(asdict(request))
        context = read_context()
        execution.source_digest = hashlib.sha256(request.source.encode("utf-8")).hexdigest()
        _record(execution, attempt_id=context.attempt_id, review_id=context.review_id, source_digest=execution.source_digest, declaration_digest=digest({name: value for name, value in asdict(request).items() if name != "source"}), context_digest=digest([asdict(subject), asdict(context)]))
        if not subject.validation_snapshot or not set(request.requirement_ids).issubset(subject.requirement_ids) or tuple(key for key, _ in context.requirements) != subject.requirement_ids:
            raise VerificationProbeProtocolError("Unknown or unavailable authoritative Requirement IDs")

        stage = "configuration"
        profile = _configuration(config)
        policy = profile.policy
        if policy is None:
            return refuse(stage)
        _record(execution, requested_model=policy.model, thresholds=tuple((name, getattr(policy, name)) for name in classifier.PREDICATES), runtime_digest=profile.runtime_digest, profile_digest=classifier.profile_identity(execution_profile(profile)), configuration_digest=digest(asdict(profile)))
        stage = "qualification"
        qualification = read_qualification(profile)
        _record(
            execution,
            classifier_digest=qualification.implementation_digest,
            policy_digest=qualification.policy_digest,
            question_digest=qualification.question_digest,
            threshold_digest=qualification.threshold_digest,
            report_digest=qualification.report_digest,
            corpus_digest=qualification.corpus_digest,
        )
        stage = "inputs_unavailable"
        if not snapshot_current():
            return refuse("binding_mismatch")
        binding = _bind(invocation, request, subject, context, root, profile, qualification)
        execution.request_digest = binding.request_digest
        _record(execution, snapshot_digest=binding.expected.snapshot_digest)
        if cancellation and cancellation.is_set():
            return refuse("cancelled")

        stage = "classification"
        assessment = classifier.classify_probe(binding.evidence, policy, api_key=os.environ.get("OPENAI_API_KEY", ""))
        if not _matches(assessment, binding):
            return refuse("binding_mismatch")
        _record(execution, assessment_id=assessment.assessment_id, reported_model=assessment.model, probabilities=assessment.probabilities, classification=_classification(assessment.reason), classification_reason=assessment.reason.value)
        if assessment.reason is not classifier.Reason.PERMIT:
            return refuse(stage)
        stage = "binding_mismatch"
        grant = _Grant(binding, policy, assessment)
        if not evidence_current(execution, request, subject, config, root, read_context()):
            return refuse(stage)
        if cancellation and cancellation.is_set():
            return refuse("cancelled")

        stage = "runtime_unavailable"
        from .probe_process_owner import OwnershipUnavailable
        from .probe_resource_limits import LimitsUnavailable, ProbeLimits, prepare_limited_probe

        limits = ProbeLimits(profile.memory_bytes, profile.swap_bytes, profile.pids, profile.timeout_seconds, profile.max_output_bytes)
        _record(execution, preparation_started=True)
        try:
            with prepare_limited_probe(binding.inputs, repository=root, runtime=Path(profile.runtime_directory), delegation=Path(profile.delegation), limits=limits) as prepared:
                network, ownership, enforcement = prepared.network, prepared.ownership, prepared.limits
                if not (
                    prepared.receipt == network.inputs == ownership.inputs == binding.expected
                    and network.child_pid == ownership.child_pid
                    and enforcement.ownership == ownership
                    and enforcement.configured == enforcement.effective == limits
                    and network.profile == "private-loopback-v1"
                    and ownership.profile == "delegated-cgroup-v2-v1"
                    and enforcement.profile == "aggregate-memory-pids-v1"
                ):
                    return refuse("binding_mismatch")

                def consume() -> None:
                    nonlocal stage
                    stage = "binding_mismatch"
                    try:
                        grant.consume(current)
                    except (Exception, SystemExit) as exc:
                        raise _BindingChanged("Unable to establish current admission") from exc
                    if cancellation and cancellation.is_set():
                        stage = "cancelled"
                        raise _BindingChanged("Cancelled before release")
                    stage = "start_unknown"
                    execution.started = execution.completed = None
                    execution.execution_outcome = "unknown"
                    _record(execution, release_attempted=True, generated_started=None)

                execution.command = ("/usr/bin/python3", "-I", "-S", "-B", "-c", "[trusted bootstrap]")
                try:
                    observed = prepared.execute(binding.expected, network, ownership, enforcement, cancel=cancellation, before_release=consume)
                except InputsUnavailable:
                    # This launcher reports lost writes and acknowledgements as
                    # start=unknown. A typed preparation refusal precedes the
                    # write, including a failed final kernel readback.
                    execution.started = execution.completed = False
                    execution.execution_outcome = "not_started"
                    _record(execution, release_attempted=False, generated_started=False)
                    raise
                _observe_execution(execution, observed, binding, profile)
                if observed.limits != enforcement:
                    return refuse("binding_mismatch")
                if execution.started is not False and (execution.probe is None or execution.probe.release_attempted is not True):
                    return refuse("binding_mismatch")
        except _BindingChanged:
            return refuse(stage if stage == "cancelled" else "binding_mismatch")
        except NetworkUnavailable:
            return refuse("network_unavailable")
        except OwnershipUnavailable:
            return refuse("ownership_unavailable")
        except LimitsUnavailable:
            return refuse("limits_unavailable")
        except InputsUnavailable:
            return refuse("inputs_unavailable")

        stage = "source_after"
        if execution.started is True:
            if current().request_digest != binding.request_digest:
                return refuse(stage)
            execution.final_sha = binding.expected.commit
        return execution
    except VerificationProbeProtocolError as exc:
        execution.target_selection_error = str(exc)
        return refuse("protocol")
    except (Exception, SystemExit):
        if stage == "classification":
            _record(execution, classification="ERROR", classification_reason="protocol")
        return refuse(stage)
