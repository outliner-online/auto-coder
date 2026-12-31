"""Supported-profile tests use real namespaces, committed blobs and CPython."""

import hashlib
import os
import select
import socket
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from scripts.prepare_probe_runtime import build_runtime

from auto_coder.probe_input_runtime import InputReceipt, InputsUnavailable, NetworkUnavailable, ProbeInputs, _readable_pipes, _ready, prepare_inputs, snapshot_digest, tree_digest
from tests.probe_profile import raise_pipe_numbers

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.fixture(scope="module")
def runtime(tmp_path_factory):
    root = tmp_path_factory.mktemp("distro") / "runtime"
    build_runtime(root)
    return root, tree_digest(root)


@pytest.fixture
def admitted(tmp_path, runtime):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    git("init", "-q")
    (repo / "subject.py").write_text("VALUE=42\n")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "fixture")
    (repo / "subject.py").write_text("raise AssertionError('dirty checkout')\n")
    return repo, ProbeInputs("probe-1", "fixture/repository", git("rev-parse", "HEAD"), b"print('started')", runtime[1], b"fixture")


def test_high_pipes_distinguish_idle_data_and_eof():
    with subprocess.Popen([sys.executable, "-ISB", "-c", "import sys; print('ready', flush=True); sys.stdin.read()"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        raise_pipe_numbers(child)
        out, err = child.stdout.fileno(), child.stderr.fileno()
        assert min(out, err) >= 1024
        assert _readable_pipes([out, err], 5) == [out]
        assert os.read(out, 32) == b"ready\n"
        assert _readable_pipes([out, err], 0.01) == []
        child.stdin.close()
        assert child.wait(timeout=5) == 0
        assert set(_readable_pipes([out, err], 0)) == {out, err}
        assert os.read(out, 32) == os.read(err, 32) == b""


def test_high_pipe_setup_failure_preserves_readiness_refusal(admitted):
    repo, inputs = admitted
    receipt = InputReceipt(inputs.invocation, inputs.repository, inputs.commit, hashlib.sha256(inputs.source).hexdigest(), inputs.runtime_digest, snapshot_digest(repo, inputs.commit), hashlib.sha256(inputs.synthetic).hexdigest())
    with subprocess.Popen([sys.executable, "-ISB", "-c", "import sys; sys.exit('setup failed')"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
        raise_pipe_numbers(child)
        assert min(child.stdout.fileno(), child.stderr.fileno()) >= 1024
        with pytest.raises(NetworkUnavailable, match="^private namespace launch unavailable: setup failed$"):
            _ready(child, receipt)
        assert child.wait(timeout=5) == 1


def test_private_import_and_release(admitted, runtime, tmp_path, monkeypatch):
    repo, inputs = admitted
    peer = tmp_path / "peer"
    peer.write_text("secret")
    monkeypatch.setenv("OPENAI_API_KEY", "controller-secret")
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(tmp_path / "control.sock"))
        sock.set_inheritable(True)
        source = f"""
import os, pathlib, subject, tempfile
assert subject.VALUE==42
assert not os.path.exists({str(tmp_path)!r})
assert not os.path.exists('/repo/.git')
assert open('/input/synthetic','rb').read()==b'fixture'
assert 'OPENAI_API_KEY' not in os.environ
assert os.environ['HOME']=='/tmp/home'
assert os.readlink('/proc/self/fd/0')=='/dev/null'
assert not any(os.path.exists('/proc/self/fd/'+fd) for fd in os.listdir('/proc/self/fd') if int(fd)>2)
for name in os.listdir('/proc'):
    if name.isdigit():
        assert b'controller-secret' not in open('/proc/'+name+'/environ','rb').read()
        assert b'pytest' not in open('/proc/'+name+'/cmdline','rb').read()
with tempfile.TemporaryFile() as output:
    output.write(b'ok')
for path in ('/repo/subject.py','/input/probe.py','/usr/bin/python3'):
    try:
        open(path,'wb')
    except OSError:
        continue
    raise AssertionError(path)
print(subject.VALUE)
""".encode()
        inputs = replace(inputs, source=source)
        with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as launch:
            assert launch.receipt.source_digest == hashlib.sha256(source).hexdigest()
            assert launch.receipt.commit == inputs.commit
            assert launch.receipt.snapshot_digest == snapshot_digest(repo, inputs.commit)
            process = launch.release(launch.receipt, launch.network)
            output, errors = process.communicate(timeout=10)
            assert (process.returncode, output, errors) == (0, b"42\n", b"")
            with pytest.raises(InputsUnavailable):
                launch.release(launch.receipt, launch.network)
    assert peer.read_text() == "secret"


def test_wrong_identity_never_releases(admitted, runtime):
    repo, inputs = admitted
    with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as launch:
        with pytest.raises(InputsUnavailable):
            launch.release(replace(launch.receipt, source_digest="0" * 64), launch.network)
        with pytest.raises(InputsUnavailable):
            launch.release(launch.receipt, launch.network)
        assert launch._process.poll() is None
        assert launch._process.communicate(timeout=5)[0] == b""


@pytest.mark.parametrize("family,address", [(socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")])
def test_private_services_overlap_host_and_peer_abort(admitted, runtime, family, address):
    repo, inputs = admitted
    with socket.socket(family) as host:
        host.settimeout(5)
        host.bind((address, 0))
        host.listen()
        host.set_inheritable(True)
        # A full output pipe is a barrier. Neither process can perform its
        # final exchange until the controller drains its output.
        source = f"""
import fcntl, os, socket, subject
assert subject.VALUE == 42
family, endpoint = {int(family)}, {host.getsockname()!r}
assert socket.if_nameindex() == [(1, 'lo')]
with socket.socket(family) as client:
    client.settimeout(2)
    assert client.connect_ex(endpoint) != 0
with socket.socket(family) as server:
    server.bind(endpoint)
    server.listen()
    print('private', flush=True)
    block = b'!' * (fcntl.fcntl(1, fcntl.F_GETPIPE_SZ) + 1)
    assert os.write(1, block) == len(block)
    with socket.socket(family) as client:
        client.settimeout(2)
        client.connect(endpoint)
        client.sendall(b'local')
        with server.accept()[0] as conn:
            assert conn.recv(5) == b'local'
print('done')
""".encode()

        def start(launch):
            process = launch.release(launch.receipt, launch.network)
            assert select.select([process.stdout], [], [], 10)[0]
            assert os.read(process.stdout.fileno(), 8) == b"private\n"
            return process

        def controller_exchange():
            with socket.socket(family) as client:
                client.settimeout(5)
                client.connect(host.getsockname())
                client.sendall(b"host")
                with host.accept()[0] as conn:
                    assert conn.recv(4) == b"host"

        inputs = replace(inputs, source=source)
        with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as first:
            peer = start(first)
            with prepare_inputs(replace(inputs, invocation="probe-2"), repository=repo, runtime=runtime[0]) as second:
                assert second.network.namespace != first.network.namespace
                aborted = start(second)
                controller_exchange()
                assert peer.poll() is aborted.poll() is None
            assert aborted.returncode != 0
            controller_exchange()
            assert peer.poll() is None
            output, errors = peer.communicate(timeout=10)
            assert (peer.returncode, output.lstrip(b"!"), errors) == (0, b"done\n", b"")


def test_network_receipt_cannot_be_replayed_or_downgraded(admitted, runtime):
    repo, inputs = admitted
    with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as first:
        with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as second:
            assert first.receipt == second.receipt
            assert first.network.namespace != second.network.namespace
            for launch, invalid in ((first, second.network), (second, replace(second.network, profile="shared"))):
                with pytest.raises(NetworkUnavailable):
                    launch.release(launch.receipt, invalid)
                with pytest.raises(InputsUnavailable, match="consumed"):
                    launch.release(launch.receipt, launch.network)
                assert launch._process.communicate(timeout=5)[0] == b""


def test_controller_loses_network_observation_before_release(admitted, runtime, monkeypatch):
    repo, inputs = admitted
    with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as launch:
        readlink = os.readlink

        def unavailable(path, *args, **kwargs):
            if str(path) == f"/proc/{launch.network.child_pid}/ns/net":
                raise PermissionError
            return readlink(path, *args, **kwargs)

        monkeypatch.setattr(os, "readlink", unavailable)
        with pytest.raises(NetworkUnavailable, match="observe"):
            launch.release(launch.receipt, launch.network)
        assert launch._process.communicate(timeout=5)[0] == b""


@pytest.mark.parametrize("fault", ["creation", "shared", "interpreter"])
def test_failed_network_preparation_stops_before_release(admitted, runtime, monkeypatch, fault):
    from auto_coder import probe_input_runtime

    repo, inputs = admitted
    launched = []
    popen = subprocess.Popen

    def inject_fault(argv, **kwargs):
        if argv[0] != "/usr/bin/bwrap":
            return popen(argv, **kwargs)
        assert "--unshare-net" in argv
        if fault == "creation":
            argv[argv.index("--unshare-net")] = "--invalid-namespace-option"
        elif fault == "shared":
            argv.remove("--unshare-net")
        else:
            argv[-1] = argv[-1].replace("print(json.dumps", "ready['namespaces'].pop('net')\nprint(json.dumps")
        launched.append(popen(argv, **kwargs))
        return launched[-1]

    monkeypatch.setattr(probe_input_runtime.subprocess, "Popen", inject_fault)
    with pytest.raises(NetworkUnavailable):
        with prepare_inputs(inputs, repository=repo, runtime=runtime[0]):
            pytest.fail("network failure reached release")
    assert len(launched) == 1
    assert launched[0].poll() is not None


@pytest.mark.parametrize("failure", ["runtime", "redirect", "missing", "launcher", "snapshot"])
def test_unavailable_before_release(admitted, runtime, monkeypatch, tmp_path, failure):
    repo, inputs = admitted
    if failure == "runtime":
        inputs = replace(inputs, runtime_digest="0" * 64)
    elif failure == "redirect":
        link = tmp_path / "redirect"
        link.symlink_to(repo)
        repo = link
    elif failure == "missing":
        inputs = replace(inputs, commit="0" * 40)
    elif failure == "launcher":
        monkeypatch.setattr("auto_coder.probe_input_runtime._BWRAP", Path("/usr/bin/false"))
    else:
        (repo / "link").symlink_to(tmp_path)
        subprocess.run(["git", "add", "link"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "invalid"], cwd=repo, check=True)
        inputs = replace(inputs, commit=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip())
    with pytest.raises(InputsUnavailable):
        with prepare_inputs(inputs, repository=repo, runtime=runtime[0]):
            pytest.fail("unavailable inputs reached readiness")
