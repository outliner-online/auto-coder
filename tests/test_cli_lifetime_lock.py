"""Production CLI process and filesystem coverage without a dashboard or provider."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner

from auto_coder.lock_manager import LockManager


@pytest.fixture
def cli_env(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    source = Path(__file__).resolve().parents[1] / "src"
    config = tmp_path / "held-config.toml"
    os.mkfifo(config, 0o600)
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": str(tmp_path.parent),
        "PYTHON_DOTENV_DISABLED": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "PYTHONPATH": str(source),
        "PYTHONDONTWRITEBYTECODE": "1",
        "AUTO_CODER_CONFIG_PATH": str(config),
        "AUTO_CODER_RUNTIME_ROOT": str(tmp_path / "runtime"),
        "AUTO_CODER_DISABLE_AUTO_UPDATE": "1",
    }


@pytest.mark.parametrize("command", ["process-issues", "serve", "fix-to-pass-tests", "create-feature-issues", "migrate-branches"])
def test_checkout_required_before_authentication(tmp_path, monkeypatch, command):
    from auto_coder.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    monkeypatch.setattr("auto_coder.auth_utils.verify_github_access", lambda: pytest.fail("unexpected authentication"))
    with patch("auto_coder.lock_manager.subprocess.run", side_effect=subprocess.CalledProcessError(128, "git")) as discovery:
        result = CliRunner().invoke(main, [command])
    discovery.assert_called_once()
    assert result.exit_code == 1
    assert result.output.strip() == "Error: Cannot verify the Git checkout and repository lock location."
    assert not (tmp_path / ".git").exists()


def test_repository_entry_refuses_unverified_workspace(tmp_path, cli_env, _use_real_commands):
    cli = [sys.executable, "-m", "auto_coder.cli"]
    args = ["process-issues", "--repo", "fixture/outliner", "--disable-webhook", "--github-token", "offline-fixture"]

    def run(*options):
        return subprocess.run([*cli, *options], cwd=tmp_path, env=cli_env, capture_output=True, text=True, timeout=15)

    assert run("process-issues", "--help").returncode == 0
    missing = run(*args)
    assert missing.returncode == 1 and "Cannot verify the Git checkout" in missing.stderr
    assert "Starting automation" not in missing.stdout + missing.stderr

    subprocess.run(["git", "init", "-q", "--template="], cwd=tmp_path, env=cli_env, check=True, timeout=10)
    cli_env["AUTO_CODER_WORKSPACE_ROOT"] = str(tmp_path / "home")
    mismatch = run("--force", *args)
    assert mismatch.returncode == 1 and "Cannot verify the Git checkout" in mismatch.stderr
    assert "Starting automation" not in mismatch.stdout + mismatch.stderr
    assert not (tmp_path / ".git/auto-coder.lock").exists()


def test_lock_acquisition_requires_the_checked_path(tmp_path, monkeypatch, _use_real_commands):
    from auto_coder.cli import lock_manager_context

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    expected = tmp_path / "unavailable" / "auto-coder.lock"
    manager = LockManager()
    assert manager.lock_file_path is None
    assert not manager.acquire_lock(force=True)
    for initialized in (False, True):
        if initialized:
            subprocess.run(["git", "init", "-q", "--template="], check=True, timeout=10)
        with pytest.raises(click.ClickException, match="Repository lock location changed or became unavailable"):
            with lock_manager_context(expected_path=expected):
                pytest.fail("unverified checkout admitted")
        assert not (tmp_path / ".git/auto-coder.lock").exists()


def test_checkout_lock_survives_interruption_and_excludes_linked_views(tmp_path, cli_env, _use_real_commands):
    repository, linked = tmp_path / "repo", tmp_path / "linked"
    env = cli_env
    cli = [sys.executable, "-m", "auto_coder.cli"]
    ordinary = ["process-issues", "--repo", "fixture/outliner", "--github-token", "offline-fixture"]

    def git(*args, cwd=tmp_path):
        subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, check=True, timeout=10)

    git("init", "-q", "-b", "main", str(repository))
    git("worktree", "add", "-q", "--orphan", "-b", "linked", str(linked), cwd=repository)
    lock = repository / ".git" / "auto-coder.lock"

    def run(*args, cwd=repository):
        return subprocess.run([*cli, *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=15)

    def start(cwd):
        return subprocess.Popen([*cli, *ordinary], cwd=cwd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)

    def wait_for_owner(child):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            assert child.poll() is None, child.stderr.read() if child.poll() is not None else ""
            if lock.exists():
                try:
                    owner = json.loads(lock.read_bytes().split(b"\n", 1)[1])
                except (IndexError, ValueError):
                    pass
                else:
                    if owner["pid"] == child.pid:
                        return
            time.sleep(0.025)
        pytest.fail("ordinary CLI did not publish its checkout owner diagnostics")

    # A pre-upgrade record cannot prove lifetime ownership, even when the PID
    # cannot exist. This removal models an offline, separately verified cutover.
    legacy = b'{"pid":2147483647,"hostname":"fixture","started_at":"2026-01-01T00:00:00"}'
    lock.write_bytes(legacy)
    outcome = run("--force", *ordinary)
    assert outcome.returncode == 1 and "Legacy or unreadable" in outcome.stderr
    assert run("unlock", "--force").returncode == 1
    assert lock.read_bytes() == legacy
    lock.unlink()
    old_view_lock = repository / ".git" / "worktrees" / linked.name / "auto-coder.lock"
    old_view_lock.write_bytes(legacy)
    outcome = run(*ordinary)
    assert outcome.returncode == 1 and "Legacy or unreadable" in outcome.stderr
    assert old_view_lock.read_bytes() == legacy and not lock.exists()
    old_view_lock.unlink()

    first, second = start(repository), start(linked)
    children = [first, second]
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and all(child.poll() is None for child in children):
            time.sleep(0.025)
        assert sorted((child.poll() for child in children), key=lambda code: code is None) == [1, None]
        owner = next(child for child in children if child.poll() is None)
        loser = next(child for child in children if child is not owner)
        diagnostic = loser.stderr.read()
        assert "Failed to acquire lock" in diagnostic or "Repository lifetime lock is held" in diagnostic
        wait_for_owner(owner)
        inode = lock.stat().st_ino
        active = lock.read_bytes()
        assert run("--force", *ordinary, cwd=linked).returncode == 1
        assert run("unlock", "--force", cwd=linked).returncode == 1
        # A help-shaped option value cannot skip root lifetime locking.
        assert run("process-issues", "--repo", "unlock", "--github-token", "--help").returncode == 1
        assert run("process-issues", "--help").returncode == 0
        assert lock.stat().st_ino == inode and lock.read_bytes() == active

        owner.kill()
        assert owner.wait(timeout=5) == -9
        assert lock.read_bytes() == active

        successor = start(linked)
        children.append(successor)
        wait_for_owner(successor)
        assert lock.stat().st_ino == inode
        successor.terminate()
        assert successor.wait(timeout=5) == -15
        # Interrupted diagnostic writes cannot corrupt the immutable header or
        # determine whether the inode is currently owned.
        header = lock.read_bytes().split(b"\n", 1)[0] + b"\n"
        with lock.open("r+b") as stream:
            stream.seek(len(header))
            stream.truncate()
            stream.write(b'{"pid":')

        # A real CLI parse error runs after acquisition but before the blocked
        # configuration loader. Click closes the resource on normal unwinding.
        invalid = run(*ordinary, "--fixture-invalid-option")
        assert invalid.returncode == 2 and "No such option" in invalid.stderr
        assert run("unlock").stdout.strip() == "No active repository lock. Nothing to unlock."
        assert lock.stat().st_ino == inode
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            child.stderr.close()


def test_lifetime_descriptor_not_inherited_by_exec(tmp_path, _use_real_commands):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=10)
    manager = LockManager(cwd=tmp_path)
    assert manager.acquire_lock()
    lock = manager.lock_file_path
    assert lock is not None
    try:
        # Leave normal close-fds disabled to verify the descriptor's own
        # close-on-exec flag. Read the child FD table only.
        subprocess.run(
            [sys.executable, "-c", "import os,sys,pathlib; assert all(os.path.realpath(p) != sys.argv[1] for p in pathlib.Path('/proc/self/fd').iterdir())", str(lock)],
            check=True,
            close_fds=False,
            timeout=10,
        )
    finally:
        manager.release_lock()
