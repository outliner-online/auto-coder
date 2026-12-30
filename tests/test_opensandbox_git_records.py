"""Exercise the stock producer and streaming Git reader with high-numbered pipes."""

import hashlib
import os
import signal
import stat
import subprocess
from contextlib import ExitStack, closing

import pytest
from scripts import prepare_outliner_stock as producer

from auto_coder import opensandbox_broker_payload as payload
from tests.test_outliner_stock import RUNTIME, fixture_revision, product

pytestmark = pytest.mark.usefixtures("_use_real_commands", "_use_real_sleep")


@pytest.fixture
def git_pipes(monkeypatch):
    """Keep low slots occupied and observe the actual Git pipes through cleanup."""
    children = []
    pipes = []
    popen = subprocess.Popen
    with ExitStack() as stack:

        def launch(argv, *args, **kwargs):
            if argv[:2] not in (["/usr/bin/git", "ls-tree"], ["/usr/bin/git", "cat-file"], ["/usr/bin/git", "hash-object"]):
                return popen(argv, *args, **kwargs)
            # Other users of the test process can release low slots between calls.
            while True:
                fd = os.open(os.devnull, os.O_RDONLY)
                stack.callback(os.close, fd)
                if fd >= 1023:
                    break
            child = popen(argv, *args, **kwargs)
            children.append(child)
            pipe = child.stdout.fileno()
            pipes.append((pipe, os.fstat(pipe).st_mode))
            return child

        monkeypatch.setattr(subprocess, "Popen", launch)
        yield children
        assert pipes and all(fd >= 1024 and stat.S_ISFIFO(mode) for fd, mode in pipes)
        for child in children:
            assert child.stdout.closed
            assert child.returncode is not None
            with pytest.raises(ChildProcessError):
                os.waitpid(child.pid, os.WNOHANG)


def test_stock_export_with_high_git_pipe(product, tmp_path, git_pipes):
    repo, revision, inputs = product
    key = producer.export_context(repo, revision, RUNTIME, "x86_64", tmp_path / "context")
    assert dict(key.manifests) == {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    assert git_pipes[0].args == ["/usr/bin/git", "ls-tree", "-r", "-t", "-l", "-z", revision]

    (repo / "client/.npmrc").write_bytes(b"unreviewed")
    with pytest.raises(ValueError, match=r"^Unreviewed stock input: client/\.npmrc$"):
        producer.export_context(repo, fixture_revision(repo), RUNTIME, "x86_64", tmp_path / "rejected")
    assert not (tmp_path / "rejected").exists()


def blob_records(repo, data):
    oid = subprocess.check_output(["git", "hash-object", "-w", "--stdin"], cwd=repo, input=data).decode().strip()
    return payload._git_records(repo, b"\0", "cat-file", "blob", oid)


def test_git_record_boundaries(product, git_pipes):
    repo, _, _ = product
    records = [b"x" * 8192, b"", b"last"] * 16
    assert list(blob_records(repo, b"\0".join(records) + b"\0")) == records
    for suffix in (b"", b"\0"):
        with pytest.raises(RuntimeError, match="^Pinned Git record is too long$"):
            list(blob_records(repo, b"x" * 8193 + suffix))
    with pytest.raises(RuntimeError, match="^Truncated Git object record$"):
        list(blob_records(repo, b"valid\0partial"))
    with pytest.raises(RuntimeError, match="^Could not enumerate the bounded Git tree$"):
        payload.tree_entries(repo, "0" * 40)
    assert git_pipes[-1].returncode != 0


@pytest.mark.parametrize("stop", ["timeout", "close"])
def test_git_yields_before_eof_and_reaps_blocked_writer(product, git_pipes, monkeypatch, stop):
    repo, _, _ = product
    # Git flushes the first blob ID, then blocks opening the unwritten FIFO.
    expected = subprocess.check_output(["git", "hash-object", "package.json"], cwd=repo).strip()
    os.mkfifo(repo / "blocked")
    monkeypatch.setattr(payload, "_GIT_RECORD_TIMEOUT", 0.5)
    with closing(payload._git_records(repo, b"\n", "hash-object", "--no-filters", "package.json", "blocked")) as records:
        assert next(records) == expected
        assert git_pipes[-1].poll() is None
        if stop == "timeout":
            with pytest.raises(RuntimeError, match="^Pinned Git object enumeration timed out$"):
                next(records)
    assert git_pipes[-1].returncode == -signal.SIGKILL
