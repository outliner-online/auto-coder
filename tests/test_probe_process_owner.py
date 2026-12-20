"""Real delegated cgroup and rootless namespace regressions for probe ownership."""

import os
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder import probe_input_runtime, probe_process_owner
from auto_coder.probe_process_owner import OwnershipUnavailable, pending_probe_cleanup, prepare_owned_probe, retry_probe_cleanup
from tests.probe_profile import delegation
from tests.test_probe_input_runtime import admitted, runtime

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")


def execute(probe, **kwargs):
    return probe.execute(probe.receipt, probe.network, probe.ownership, **kwargs)


def population(path: Path) -> str:
    return dict(line.split() for line in (path / "cgroup.events").read_text().splitlines())["populated"]


def stopped_process(path, *, exclude=()):
    # The test process stops itself at a specific barrier. Use a pidfd to
    # resume that participant only. It is never used as settlement evidence.
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        for pid in map(int, (path / "cgroup.procs").read_text().split()):
            if pid in exclude:
                continue
            try:
                status = Path(f"/proc/{pid}/status").read_text().splitlines()
            except FileNotFoundError:
                continue
            if any(line.startswith("State:\tT") for line in status):
                return pid
        time.sleep(0.01)
    pytest.fail("generated participant did not reach its stop barrier")


def test_undelegated_directory_cannot_start_a_launcher(tmp_path, monkeypatch):
    monkeypatch.setattr(probe_process_owner, "_prepare", lambda *_args, **_kwargs: pytest.fail("launched without delegation"))
    request = probe_input_runtime.ProbeInputs("absent", "test/repo", "0" * 40, b"print('unexpected')", "")
    for path in (tmp_path, Path("/sys/fs/cgroup"), Path("/sys/fs/cgroup/absent-controller")):
        with pytest.raises(OwnershipUnavailable):
            with prepare_owned_probe(request, repository=tmp_path, runtime=tmp_path, delegation=path):
                pytest.fail("unsupported delegation was accepted")


def test_private_probe_executes_in_a_fresh_sibling_and_reaches_kernel_empty(delegation, admitted, runtime):
    repo, inputs = admitted
    source = b"""
import os, pathlib, subject
assert subject.VALUE==42
assert not pathlib.Path('/sys/fs/cgroup').exists()
assert ' - cgroup2 ' not in open('/proc/self/mountinfo').read()
assert not any(os.path.exists('/proc/self/fd/'+fd) for fd in os.listdir('/proc/self/fd') if int(fd)>2)
assert not os.access('/proc/'+str(os.getppid())+'/fd',os.R_OK)
print(subject.VALUE)
"""
    controller = Path("/proc/self/cgroup").read_text()
    with prepare_owned_probe(replace(inputs, source=source), repository=repo, runtime=runtime[0], delegation=delegation) as probe:
        group = probe._group.path
        directory = probe._group.directory
        assert probe.ownership.inputs == probe.receipt == probe.network.inputs
        assert probe.ownership.group_id == (group.stat().st_dev, group.stat().st_ino)
        assert group.parent == delegation and population(group) == "1"
        assert set(probe.ownership.members) == set(map(int, (group / "cgroup.procs").read_text().split()))
        assert os.getpid() not in probe.ownership.members
        result = execute(probe)
        assert result.usable and result.start == "started" and result.returncode == 0
        assert (result.stdout, result.stderr) == (b"42\n", b"")
        assert result.settled and population(group) == "0"
        assert directory.exists()
        with pytest.raises(OwnershipUnavailable, match="consumed"):
            execute(probe)
    assert not group.exists() and not directory.exists()
    assert Path("/proc/self/cgroup").read_text() == controller


def test_detached_orphan_survives_direct_exit_until_kernel_settlement(delegation, admitted, runtime, monkeypatch):
    repo, inputs = admitted
    source = b"""
import os, signal, time
r,w = os.pipe()
if os.fork():
    os.close(w)
    assert os.read(r, 1)==b'R'
    os._exit(7)
os.close(r)
os.setsid()
os.write(w,b'R')
while os.getppid()!=1:
    time.sleep(.005)
print('orphan',flush=True)
os.kill(os.getpid(),signal.SIGSTOP)
"""
    with prepare_owned_probe(replace(inputs, source=source), repository=repo, runtime=runtime[0], delegation=delegation) as probe:
        group = probe._group
        settle = group.settle
        observations = []

        def after_direct():
            try:
                orphan = stopped_process(group.path, exclude=probe.ownership.members)
                assert f"PPid:\t{probe.network.child_pid}\n" in Path(f"/proc/{orphan}/status").read_text()
                observations.append((group.settled, population(group.path)))
            finally:
                complete = settle()
            return complete

        monkeypatch.setattr(group, "settle", after_direct)
        result = execute(probe)
        assert observations == [(None, "1")]
        assert result.usable and result.returncode == 7 and result.stdout == b"orphan\n"
        assert result.settled and population(group.path) == "0"


@pytest.mark.parametrize("reason", ["cancel", "timeout"])
def test_only_the_stopped_invocation_is_settled_while_peer_waits(delegation, admitted, runtime, reason):
    repo, inputs = admitted
    source = b"import os, signal\nprint('ready',flush=True)\nos.kill(os.getpid(),signal.SIGSTOP)\nprint('continued')"
    inputs = replace(inputs, source=source)
    with prepare_owned_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation) as probe, prepare_owned_probe(replace(inputs, invocation="sibling"), repository=repo, runtime=runtime[0], delegation=delegation) as peer:
        assert peer.ownership.group_id != probe.ownership.group_id
        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = executor.submit(execute, peer)
            peer_fd = os.pidfd_open(stopped_process(peer._group.path))
            try:
                cancel = threading.Event()
                operation = executor.submit(execute, probe, timeout_seconds=10 if reason == "cancel" else 0.5, cancel=cancel)
                if reason == "cancel":
                    stopped_process(probe._group.path)
                    cancel.set()
                result = operation.result(timeout=12)
                assert result.start == "started" and not result.usable and result.returncode is None
                assert result.timed_out == (reason == "timeout") and result.cancelled == (reason == "cancel")
                assert result.settled and population(probe._group.path) == "0"
                assert not pending.done() and population(peer._group.path) == "1"
            finally:
                signal.pidfd_send_signal(peer_fd, signal.SIGCONT)
                os.close(peer_fd)
            peer_result = pending.result(timeout=10)
            assert peer_result.usable and peer_result.stdout == b"ready\ncontinued\n"
            assert population(peer._group.path) == "0"


@pytest.mark.parametrize("fault", ["identity", "group", "member", "late_member", "input"])
def test_failed_preparation_cannot_release_source(delegation, admitted, runtime, fault):
    repo, inputs = admitted
    with prepare_owned_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation) as probe:
        receipt, ownership = probe.receipt, probe.ownership
        group = probe._group
        guest = None

        def add_member():
            nonlocal guest
            guest = subprocess.Popen([sys.executable, "-ISB", "-c", "import sys,time; open(sys.argv[1],'w').write('0'); print('joined',flush=True); time.sleep(20)", str(group.path / "cgroup.procs")], stdout=subprocess.PIPE)
            assert guest.stdout.readline() == b"joined\n"
            assert str(guest.pid) in (group.path / "cgroup.procs").read_text().split()

        if fault == "identity":
            receipt = replace(receipt, commit="0" * 40)
        elif fault == "group":
            ownership = replace(ownership, group_id=(0, 1))
        elif fault == "member":
            add_member()
        elif fault == "input":
            (group.directory / "inputs/probe.py").write_bytes(b"print('substitution')")
        try:
            with pytest.raises(probe_input_runtime.InputsUnavailable):
                probe.execute(receipt, probe.network, ownership, before_release=add_member if fault == "late_member" else None)
            assert (guest is not None) == (fault in {"member", "late_member"})
            assert group.settled and population(group.path) == "0"
            assert group.process.stdout.read() == b""
            with pytest.raises(OwnershipUnavailable, match="consumed"):
                execute(probe)
        finally:
            if guest:
                assert guest.wait(timeout=5) == -signal.SIGKILL
                guest.stdout.close()


def test_unobserved_acknowledgement_is_not_a_retry(delegation, admitted, runtime, monkeypatch):
    repo, inputs = admitted
    with prepare_owned_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation) as probe:

        def unavailable(*_args, **_kwargs):
            raise OSError("lost acknowledgement")

        monkeypatch.setattr(probe_process_owner._Observation, "_read", unavailable)
        outcome = execute(probe)
        assert outcome.start == "unknown" and outcome.returncode is None and not outcome.usable
        assert outcome.settled and population(probe._group.path) == "0"
        with pytest.raises(OwnershipUnavailable, match="consumed"):
            execute(probe)


def test_unknown_settlement_retains_inputs_for_bounded_cleanup(delegation, admitted, runtime, monkeypatch):
    repo, inputs = admitted
    with prepare_owned_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation) as probe:
        group = probe._group
        original = group.populated

        def interrupted():
            if group.settled is False:
                raise OSError("lost population observation")
            return original()

        monkeypatch.setattr(group, "populated", interrupted)
        result = execute(probe)
        assert result.start == "started" and result.returncode == 0
        assert not result.usable and not result.settled
    assert group.identity in pending_probe_cleanup()
    assert group.path.exists() and (group.directory / "inputs/probe.py").read_bytes() == inputs.source
    monkeypatch.setattr(group, "populated", original)
    assert retry_probe_cleanup(group.identity)
    assert not group.path.exists() and not group.directory.exists()
    assert group.identity not in pending_probe_cleanup() and not result.usable


def test_observed_launch_failure_owns_cleanup_before_removing_inputs(delegation, admitted, runtime, monkeypatch):
    repo, inputs = admitted
    original = probe_input_runtime._ready
    discard = probe_process_owner._ProbeGroup.discard
    cleanups = []

    def stop_after_ready(*args):
        original(*args)
        raise OSError("interrupted before release")

    def inspect(group):
        cleanups.append((group.settled, population(group.path), group.directory.exists(), group.process.stdout.read()))
        discard(group)

    monkeypatch.setattr(probe_input_runtime, "_ready", stop_after_ready)
    monkeypatch.setattr(probe_process_owner._ProbeGroup, "discard", inspect)
    with pytest.raises(OwnershipUnavailable):
        with prepare_owned_probe(inputs, repository=repo, runtime=runtime[0], delegation=delegation):
            pytest.fail("observed failed launch was released")
    assert cleanups == [(True, "0", True, b"")]
