"""Supported-profile tests use real namespaces, committed blobs and CPython."""

import hashlib
import os
import socket
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from scripts.prepare_probe_runtime import build_runtime

from auto_coder.probe_input_runtime import InputsUnavailable, ProbeInputs, prepare_inputs, tree_digest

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
            process = launch.release(launch.receipt)
            output, errors = process.communicate(timeout=10)
            assert (process.returncode, output, errors) == (0, b"42\n", b"")
            with pytest.raises(InputsUnavailable):
                launch.release(launch.receipt)
    assert peer.read_text() == "secret"


def test_wrong_identity_never_releases(admitted, runtime):
    repo, inputs = admitted
    with prepare_inputs(inputs, repository=repo, runtime=runtime[0]) as launch:
        with pytest.raises(InputsUnavailable):
            launch.release(replace(launch.receipt, source_digest="0" * 64))
        with pytest.raises(InputsUnavailable):
            launch.release(launch.receipt)
        assert launch._process.poll() is None
        assert launch._process.communicate(timeout=5)[0] == b""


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
