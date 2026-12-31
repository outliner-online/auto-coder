"""Common real cgroup-v2 fixture. A missing positive profile is a failure."""

import fcntl
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from traceback import walk_tb

import pytest


@pytest.fixture
def delegation() -> Path:
    parent = os.environ.get("AUTO_CODER_TEST_PROBE_DELEGATION")
    assert parent, "Supply a delegated Linux subtree as documented in docs/client-features/probe-process-ownership.md"
    return Path(parent)


def raise_pipe_numbers(process):
    """Move only the controller's read ends, before any buffered reads."""
    for name in ("stdout", "stderr"):
        stream = getattr(process, name)
        fd = fcntl.fcntl(stream, fcntl.F_DUPFD_CLOEXEC, 1024)
        setattr(process, name, os.fdopen(fd, "rb"))
        stream.close()


def observe_probe(monkeypatch, *, high_pipes=False):
    """Keep bounded JUnit diagnostics without exception text, paths or locals."""
    from auto_coder import probe_resource_limits
    from auto_coder.probe_input_runtime import InputsUnavailable
    from auto_coder.probe_process_owner import OwnershipUnavailable, _ProbeGroup

    launch = _ProbeGroup.launch
    prepare = probe_resource_limits.prepare_limited_probe
    observations = []

    def observed_launch(group, *args):
        child = launch(group, *args)
        if high_pipes:
            raise_pipe_numbers(child)
            original = group.status
            group.status = fcntl.fcntl(original, fcntl.F_DUPFD_CLOEXEC, 1024)
            os.close(original)
        observations.append(f"high_stdout={child.stdout.fileno() >= 1024} high_stderr={child.stderr.fileno() >= 1024} high_status={group.status >= 1024}")
        return child

    @contextmanager
    def observed(*args, **kwargs):
        try:
            with prepare(*args, **kwargs) as probe:
                yield probe
        except InputsUnavailable as exc:
            cause = exc.__cause__ or exc
            site = "unknown"
            for frame, line in walk_tb(cause.__traceback__):
                module = frame.f_globals.get("__name__")
                if module in ("auto_coder.probe_input_runtime", "auto_coder.probe_process_owner", "auto_coder.probe_resource_limits"):
                    site = f"{module}:{line}"
            category = next((cls.__name__ for cls in (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, OwnershipUnavailable, InputsUnavailable) if isinstance(cause, cls)), "other")
            number = cause.errno if isinstance(cause, OSError) else None
            observations.append(f"site={site} cause={category} errno={number if type(number) is int and 0 < number < 4096 else 'absent'}")
            raise

    monkeypatch.setattr(_ProbeGroup, "launch", observed_launch)
    monkeypatch.setattr(probe_resource_limits, "prepare_limited_probe", observed)
    return observations
