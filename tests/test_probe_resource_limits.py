"""Verify the actual aggregate controls on the owner's live cgroup."""

import os
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder import probe_process_owner
from auto_coder.probe_input_runtime import InputsUnavailable, ProbeInputs
from auto_coder.probe_resource_limits import LimitEvents, LimitsUnavailable, ProbeLimits, prepare_limited_probe
from tests.probe_profile import delegation
from tests.test_probe_input_runtime import admitted, runtime
from tests.test_probe_process_owner import population, stopped_process

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")

PROFILE = ProbeLimits(memory_bytes=96 * 1024**2, swap_bytes=0, pids=12, timeout_seconds=10.0, max_output_bytes=4096)


def execute(probe, **kwargs):
    return probe.execute(probe.receipt, probe.network, probe.ownership, probe.limits, **kwargs)


@pytest.mark.parametrize(
    "changes",
    [
        None,
        {"memory_bytes": 0},
        {"memory_bytes": True},
        {"memory_bytes": "max"},
        {"memory_bytes": 2**64},
        {"swap_bytes": -1},
        {"swap_bytes": None},
        {"swap_bytes": False},
        {"pids": 0},
        {"pids": 1.5},
        {"timeout_seconds": 0},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": 121},
        {"max_output_bytes": 0},
        {"max_output_bytes": 65537},
    ],
)
def test_invalid_profiles_refuse_before_preparation(tmp_path, monkeypatch, changes):
    from auto_coder import probe_resource_limits

    monkeypatch.setattr(probe_resource_limits, "prepare_owned_probe", lambda *_args, **_kwargs: pytest.fail("invalid profile started a helper"))
    inputs = ProbeInputs("invalid", "owner/repo", "0" * 40, b"print('unexpected')", "")
    with pytest.raises(LimitsUnavailable):
        with prepare_limited_probe(inputs, repository=tmp_path, runtime=tmp_path, delegation=tmp_path, limits=replace(PROFILE, **changes) if changes is not None else None):
            pytest.fail("invalid profile reached release")


def test_kernel_event_deltas_distinguish_reclaim_denial_and_unknown():
    baseline = LimitEvents(1, 0, 0, 0, 0, 1)
    reclaimed = replace(baseline, memory_max=3).since(baseline)
    assert reclaimed.memory_max == 2 and not reclaimed.denied
    assert replace(baseline, pids_max=2).since(baseline).denied
    with pytest.raises(LimitsUnavailable):
        replace(baseline, memory_max=0).since(baseline)


@pytest.mark.parametrize("swap", [0, 16 * 1024**2])
def test_actual_limits_precede_the_same_program_and_record_clear_execution(delegation, admitted, runtime, swap):
    repo, inputs = admitted
    profile = replace(PROFILE, swap_bytes=swap)
    source = b"""
import os,subject
assert not os.path.exists('/sys/fs/cgroup')
assert not any(os.path.exists('/proc/self/fd/'+fd) for fd in os.listdir('/proc/self/fd') if int(fd)>2)
assert subject.VALUE==42
print(subject.VALUE)
"""
    with prepare_limited_probe(replace(inputs, source=source), repository=repo, runtime=runtime[0], delegation=delegation, limits=profile) as prepared:
        group = prepared._group.path
        assert prepared.limits.ownership == prepared.ownership
        assert prepared.limits.ownership.inputs == prepared.receipt == prepared.network.inputs
        assert prepared.limits.effective == prepared.limits.configured == profile
        assert tuple(int((group / name).read_text()) for name in ("memory.max", "memory.swap.max", "pids.max")) == (profile.memory_bytes, profile.swap_bytes, profile.pids)
        assert population(group) == "1"
        observed = execute(prepared)
        assert observed.limits == prepared.limits and observed.limits_verified
        assert observed.events is not None and not observed.events.denied
        assert observed.usable and observed.returncode == 0 and observed.stdout == b"42\n"
        assert observed.settled and population(group) == "0"


# Each fixture has a small outer bound even if an enforcement regression occurs.
PRESSURE = {
    "memory": b"""
held=[]
for i in range(20):
    data=bytearray(8*1024**2)
    for offset in range(0,len(data),4096):
        data[offset]=1
    held.append(data)
raise AssertionError('memory ceiling was not enforced')
""",
    "processes": b"""
import os, signal, errno
for i in range(16):
    try:
        if os.fork()==0:
            signal.pause()
            os._exit(0)
    except OSError as exc:
        assert exc.errno==errno.EAGAIN
        print('denied',flush=True)
        os._exit(17)
raise AssertionError('process ceiling was not enforced')
""",
    "threads": b"""
import os, threading
barrier=threading.Event()
for i in range(16):
    try:
        threading.Thread(target=barrier.wait,daemon=True).start()
    except RuntimeError:
        print('denied',flush=True)
        os._exit(17)
raise AssertionError('thread ceiling was not enforced')
""",
}


@pytest.mark.parametrize("pressure", PRESSURE)
def test_aggregate_kernel_denial_does_not_interrupt_the_controller_or_peer(delegation, admitted, runtime, pressure):
    repo, inputs = admitted
    controller = Path("/proc/self/cgroup").read_text()
    peer_inputs = replace(inputs, invocation="peer", source=b"import os,signal\nos.kill(os.getpid(),signal.SIGSTOP)\nprint('peer')")
    with (
        prepare_limited_probe(replace(inputs, source=PRESSURE[pressure]), repository=repo, runtime=runtime[0], delegation=delegation, limits=PROFILE) as probe,
        prepare_limited_probe(peer_inputs, repository=repo, runtime=runtime[0], delegation=delegation, limits=PROFILE) as peer,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        pending = executor.submit(execute, peer)
        peer_fd = os.pidfd_open(stopped_process(peer._group.path))
        try:
            observed = execute(probe)
            assert observed.start == "started" and observed.limits_verified
            assert not observed.usable and observed.events is not None and observed.events.denied
            assert not observed.timed_out and not observed.cancelled
            if pressure == "memory":
                assert observed.events.memory_max > 0 and observed.events.memory_oom_kill > 0
            else:
                assert observed.events.pids_max > 0
                assert observed.returncode == 17 and observed.stdout == b"denied\n"
            assert observed.settled and population(probe._group.path) == "0"
            assert not pending.done() and population(peer._group.path) == "1"
            assert Path("/proc/self/cgroup").read_text() == controller
        finally:
            signal.pidfd_send_signal(peer_fd, signal.SIGCONT)
            os.close(peer_fd)
        peer_result = pending.result(timeout=8)
        assert peer_result.usable and peer_result.stdout == b"peer\n"
        assert peer_result.events is not None and not peer_result.events.denied


def test_continuous_output_is_clipped_without_extending_the_execution_deadline(delegation, admitted, runtime):
    repo, inputs = admitted
    source = b"""
import os,time
limit=time.monotonic()+10
while time.monotonic()<limit:
    os.write(1, b'a'*8192)
    os.write(2, b'b'*8192)
"""
    with prepare_limited_probe(replace(inputs, source=source), repository=repo, runtime=runtime[0], delegation=delegation, limits=replace(PROFILE, timeout_seconds=0.5)) as probe:
        observed = execute(probe)
        assert observed.timed_out and not observed.cancelled and not observed.usable
        assert observed.stdout == b"a" * PROFILE.max_output_bytes and observed.stdout_truncated
        assert observed.stderr == b"b" * PROFILE.max_output_bytes and observed.stderr_truncated
        assert observed.stdout_complete and observed.stderr_complete
        assert observed.settled and population(probe._group.path) == "0"


@pytest.mark.parametrize("during_callback", [False, True])
def test_cancellation_before_release_settles_without_starting_source(delegation, admitted, runtime, during_callback):
    repo, inputs = admitted
    cancel = threading.Event()
    with prepare_limited_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation, limits=PROFILE) as probe:
        if not during_callback:
            cancel.set()
        calls = []

        def cancel_at_release():
            calls.append(1)
            cancel.set()

        observed = execute(probe, cancel=cancel, before_release=cancel_at_release)
        assert calls == ([1] if during_callback else [])
        assert observed.cancelled and not observed.timed_out
        assert observed.start == "not_started" and observed.stdout == b""
        assert observed.settled and not observed.usable and population(probe._group.path) == "0"
        with pytest.raises(InputsUnavailable, match="consumed"):
            execute(probe)


@pytest.mark.parametrize("fault", ["missing", "write", "rounding"])
def test_failed_kernel_install_or_readback_stops_before_the_trampoline(delegation, admitted, runtime, monkeypatch, fault):
    repo, inputs = admitted
    group = probe_process_owner._ProbeGroup
    read, write = group.read, group.write
    owners = []

    def observe(self, name):
        if fault == "missing" and name == "memory.swap.max":
            raise FileNotFoundError(name)
        return read(self, name)

    def install(self, name, value):
        if name == "memory.max":
            owners.append(self)
        if fault == "write" and name == "pids.max":
            raise PermissionError(name)
        return write(self, name, value)

    monkeypatch.setattr(group, "read", observe)
    monkeypatch.setattr(group, "write", install)
    # memory.max uses page granularity. A write alone cannot prove this value.
    requested = replace(PROFILE, memory_bytes=PROFILE.memory_bytes + 1) if fault == "rounding" else PROFILE
    with pytest.raises(LimitsUnavailable):
        with prepare_limited_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation, limits=requested):
            pytest.fail("invalid limits reached the release boundary")
    assert len(owners) == 1 and owners[0].process is None and owners[0].settled
    assert not owners[0].path.exists()


@pytest.mark.parametrize("fault", ["group", "profile", "changed_kernel", "source"])
def test_prepared_receipt_is_bound_and_last_kernel_observation_is_mandatory(delegation, admitted, runtime, fault):
    repo, inputs = admitted
    with prepare_limited_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation, limits=PROFILE) as probe:
        group = probe._group
        limits = probe.limits
        if fault == "group":
            limits = replace(limits, ownership=replace(probe.ownership, group_id=(0, 1)))
        elif fault == "profile":
            limits = replace(limits, configured=replace(PROFILE, pids=16))
        calls = []

        def change():
            calls.append(1)
            if fault == "changed_kernel":
                (group.path / "pids.max").write_text("11")
                assert int((group.path / "pids.max").read_text()) == 11
            elif fault == "source":
                (group.directory / "inputs/probe.py").write_bytes(b"print('substitution')")

        with pytest.raises(InputsUnavailable if fault == "source" else LimitsUnavailable):
            probe.execute(probe.receipt, probe.network, probe.ownership, limits, before_release=change)
        assert calls == ([1] if fault in {"source", "changed_kernel"} else [])
        assert group.settled and population(group.path) == "0"
        assert group.process.stdout.read() == b""
        with pytest.raises(InputsUnavailable, match="consumed"):
            execute(probe)


def test_lost_final_events_keep_real_exit_and_settlement_but_reject_success(delegation, admitted, runtime, monkeypatch):
    repo, inputs = admitted
    with prepare_limited_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation, limits=PROFILE) as probe:
        group = probe._group
        read = group.read

        def interrupted(name):
            if group.settled and name == "memory.events":
                raise OSError("observation lost")
            return read(name)

        monkeypatch.setattr(group, "read", interrupted)
        observed = execute(probe)
        assert observed.start == "started" and observed.returncode == 0 and observed.stdout == b"started\n"
        assert observed.events is None and not observed.limits_verified and not observed.usable
        assert observed.settled and population(group.path) == "0"
