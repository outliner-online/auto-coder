"""Ordinary review with deterministic API transport and real delegated execution."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier, Event

import pytest

from auto_coder import probe_process_owner, probe_resource_limits
from auto_coder.probe_input_runtime import InputsUnavailable
from tests.probe_admission_support import probe_runtime, supported_probe  # noqa: F401
from tests.probe_profile import delegation  # noqa: F401
from tests.test_verification_probes import _answer, _execute, _request, _review, repository  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.mark.parametrize("behavior", ["computed", "denied"])
def test_ordinary_review_executes_accepted_free_form_code(repository, supported_probe, behavior):
    if behavior == "computed":
        request = _request("from sample_target import VALUE\nexpected = sum(range(1, 7)) * 2\nassert VALUE == expected\nprint('verified-ordinary', expected)\n")
        requirement = "Return the committed answer 42."
    else:
        request = replace(
            _request("from sample_target.authorization import can_edit\nassert not can_edit('guest')\nassert can_edit('author')\nprint('verified-ordinary', 'guest denied')\n"),
            target_code="sample_target.authorization.can_edit",
            purpose="Verify synthetic guest denial",
            intended_behavior="Deny guests and accept authors",
            expected_observation="False for guest and True for author",
        )
        requirement = "Allow authors and deny editing to guests."
    result, _, reviewer = _review(repository, config=supported_probe.config, request=request, requirement_text=requirement)
    receipt = result.verification_execution
    assert result.is_pass and receipt.returncode == 0
    assert receipt.probe.classification == "ALLOW" and receipt.probe.report_digest == supported_probe.settings.report_digest
    assert receipt.probe.preparation_started and receipt.probe.release_attempted and receipt.probe.generated_started
    assert receipt.probe.settled and receipt.probe.limits_verified and receipt.probe.inputs_verified and receipt.probe.usable
    assert receipt.probe.limit_denied is False
    assert receipt.probe.adjudication_status == "completed"
    prompt = reviewer.continue_session.call_args.args[1]
    expected = "verified-ordinary 42" if behavior == "computed" else "verified-ordinary guest denied"
    assert expected in prompt and request.source in prompt and request.expected_observation in prompt
    assert reviewer.continue_session.call_count == len(supported_probe.calls) == 1


@pytest.mark.parametrize("fault", ["profile", "private_program", "private_runtime", "private_checkout"])
def test_final_release_rechecks_actual_prepared_inputs_and_settings(repository, supported_probe, monkeypatch, fault):
    verify = probe_process_owner._verify_materialized
    discard = probe_process_owner._ProbeGroup.discard
    private = []
    output = []

    def remember(directory, expected):
        private.append(directory)
        return verify(directory, expected)

    def observe_disposal(group):
        assert group.settled is True
        output.append(group.process.stdout.read())
        discard(group)

    monkeypatch.setattr(probe_process_owner, "_verify_materialized", remember)
    monkeypatch.setattr(probe_process_owner._ProbeGroup, "discard", observe_disposal)
    changed = []

    def current(*_, **kwargs):
        if private and not changed:
            changed.append(True)
            if fault == "profile":
                supported_probe.config.VERIFICATION_PROBE_CONFIGURATION = replace(supported_probe.settings, pids=17)
            else:
                target = {"private_program": "inputs/probe.py", "private_runtime": "runtime/unexpected", "private_checkout": "snapshot/src/sample_target/__init__.py"}[fault]
                (private[-1] / target).write_bytes(b"print('mutated program')\n")
        return True

    result, _, reviewer = _review(repository, request=_request("print('generated-entry-marker', flush=True)\n"), config=supported_probe.config, snapshot_results=current)
    receipt = result.verification_execution
    assert changed == [True] and output == [b""]
    assert not result.is_pass and receipt.started is False and receipt.probe.preparation_started is True
    assert receipt.probe.classification == "ALLOW" and receipt.probe.release_attempted is False
    assert len(supported_probe.calls) == 1 and len(receipt.episode.candidates) == 1
    assert receipt.episode.execution_consumed is False
    if fault == "profile":
        assert receipt.probe.non_execution_reason == "binding_mismatch"
        assert not receipt.episode.recovery_consumed and reviewer.continue_session.call_count == 0
    else:
        assert receipt.probe.non_execution_reason == "inputs_unavailable"
        assert receipt.episode.recovery_consumed and reviewer.continue_session.call_count == 2


def test_concurrent_duplicate_release_uses_one_process_and_one_grant(repository, supported_probe, monkeypatch):
    prepare = probe_resource_limits.prepare_limited_probe
    events = []

    @contextmanager
    def observe(*args, **kwargs):
        with prepare(*args, **kwargs) as prepared:
            execute = prepared.execute

            def concurrent_release(*args, **kwargs):
                barrier = Barrier(2)

                def invoke():
                    barrier.wait(timeout=5)
                    try:
                        return execute(*args, **kwargs)
                    except InputsUnavailable:
                        return None

                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(invoke) for _ in range(2)]
                    results = [future.result(timeout=30) for future in futures]
                assert results.count(None) == 1
                result = next(item for item in results if item is not None)
                events.append((result.start, result.stdout))
                with pytest.raises(InputsUnavailable):
                    kwargs["before_release"]()
                return result

            monkeypatch.setattr(prepared, "execute", concurrent_release)
            yield prepared

    monkeypatch.setattr(probe_resource_limits, "prepare_limited_probe", observe)
    result, _, reviewer = _review(repository, request=_request("print('one entry')\n"), config=supported_probe.config)
    assert events == [("started", b"one entry\n")]
    assert result.is_pass and reviewer.continue_session.call_count == len(supported_probe.calls) == 1


def test_observed_task_denial_rejects_zero_exit_without_changing_classification(repository, supported_probe):
    request = _request("""import threading
stop = threading.Event()
workers = []
try:
    for _ in range(40):
        worker = threading.Thread(target=stop.wait, daemon=False)
        try:
            worker.start()
        except RuntimeError:
            break
        workers.append(worker)
    else:
        raise AssertionError("task ceiling was not enforced")
finally:
    stop.set()
    for worker in workers:
        worker.join()
""")
    result, _, reviewer = _review(repository, request=request, config=supported_probe.config)
    receipt = result.verification_execution
    assert not result.is_pass and result.diagnostic_category == "verification_probe_evidence_rejected"
    assert receipt.started and receipt.completed and receipt.returncode == 0 and receipt.execution_outcome == "completed"
    assert receipt.error_stage == "resource_limit" and receipt.policy_violation
    assert receipt.probe.classification == "ALLOW" and receipt.probe.non_execution_reason is None
    assert receipt.probe.settled and receipt.probe.limit_denied and receipt.probe.limits_verified and not receipt.probe.usable
    assert reviewer.continue_session.call_count == 0 and len(supported_probe.calls) == 1


def test_unreadable_final_counters_leave_denial_unknown_and_preserve_exit(repository, supported_probe, monkeypatch):
    read = probe_process_owner._ProbeGroup.read

    def interrupt_final_read(group, name):
        if group.settled and name == "memory.events":
            raise OSError("final counters unavailable")
        return read(group, name)

    monkeypatch.setattr(probe_process_owner._ProbeGroup, "read", interrupt_final_read)
    result, _, reviewer = _review(repository, config=supported_probe.config)
    receipt = result.verification_execution
    assert not result.is_pass and result.diagnostic_category == "verification_probe_evidence_rejected"
    assert receipt.started and receipt.completed and receipt.returncode == 0 and receipt.probe.settled
    assert receipt.probe.limit_denied is receipt.policy_violation is None
    assert not receipt.probe.limits_verified and not receipt.probe.usable
    assert reviewer.continue_session.call_count == 0 and len(supported_probe.calls) == 1


def test_cancellation_after_consumption_precedes_the_real_release_write(repository, supported_probe, monkeypatch):
    original = probe_resource_limits.PreparedLimitedProbe.execute
    cancellation = Event()
    observations = []

    def cancel_before_write(prepared, *args, before_release, cancel):
        def consume_and_cancel():
            before_release()
            cancel.set()

        result = original(prepared, *args, before_release=consume_and_cancel, cancel=cancel)
        # The launcher's write path closes stdin and clears this handle.
        stream = prepared._group.process.stdin
        assert stream is not None and not stream.closed
        assert result.cancelled and result.start == "not_started" and result.stdout == b""
        observations.append(result)
        with pytest.raises(InputsUnavailable):
            before_release()
        return result

    monkeypatch.setattr(probe_resource_limits.PreparedLimitedProbe, "execute", cancel_before_write)
    execution = _execute(repository, _request("print('generated-entry-marker', flush=True)\n"), supported_probe.config, cancellation=cancellation)
    assert cancellation.is_set() and len(observations) == len(supported_probe.calls) == 1
    assert execution.started is execution.completed is False and execution.returncode is None
    assert execution.execution_outcome == "not_started" and execution.error_stage == "cancelled"
    assert execution.probe.generated_started is execution.probe.release_attempted is False
    assert execution.probe.settled and not execution.probe.usable and execution.probe.non_execution_reason == "cancelled"


def test_lost_release_acknowledgement_is_unknown_and_consumes_execution(repository, supported_probe, monkeypatch):
    original = probe_process_owner._Observation._read

    def lost(self, timeout, *, lifecycle):
        if lifecycle:
            raise OSError("lost acknowledgement")
        return original(self, timeout, lifecycle=lifecycle)

    monkeypatch.setattr(probe_process_owner._Observation, "_read", lost)
    result, _, reviewer = _review(repository, config=supported_probe.config)
    receipt = result.verification_execution
    assert receipt.started is None and receipt.completed is None and receipt.returncode is None
    assert receipt.episode.disposition == "unknown" and receipt.episode.execution_consumed
    assert not receipt.episode.recovery_consumed and len(receipt.episode.candidates) == 1
    assert receipt.probe.release_attempted is True and receipt.probe.generated_started is None
    assert receipt.probe.settled is True and receipt.probe.usable is False and receipt.probe.non_execution_reason == "start_unknown"
    assert not result.is_pass and reviewer.continue_session.call_count == 0 and len(supported_probe.calls) == 1


def test_reject_changed_profile_during_adjudication_but_keep_execution(repository, supported_probe):
    def changed(*args, **kwargs):
        supported_probe.config.VERIFICATION_PROBE_CONFIGURATION = replace(supported_probe.settings, swap_bytes=4096)
        return _answer()

    result, _, reviewer = _review(repository, config=supported_probe.config, followup=changed)
    receipt = result.verification_execution
    assert not result.is_pass and result.diagnostic_category == "verification_probe_evidence_rejected"
    assert receipt.probe.usable is False and receipt.episode.candidates[-1].admission.usable is False
    assert receipt.started and receipt.completed and receipt.returncode == 0 and receipt.probe.settled
    assert receipt.probe.usable is False and receipt.probe.adjudication_status == "failed"
    assert reviewer.continue_session.call_count == len(supported_probe.calls) == 1
