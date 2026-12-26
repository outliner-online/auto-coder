"""Use a real finite prepare command with native v1 invocation descriptions."""

import hashlib
import json
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from auto_coder import review_runtime_provider
from auto_coder.review_runtime_provider import CONFIG, LAUNCHER, Provider, run_provider
from auto_coder.review_test_workspace import bind_review_test_workspace
from auto_coder.worktree_utils import isolated_local_llm_worktree


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    cleaned = tmp_path / "cleaned"
    executable = Path(sys.executable).resolve()
    cleanup = tmp_path / "release.py"
    cleanup.write_text(f"""import json, os, shutil, sys, tempfile, time
from pathlib import Path
assert 'GITHUB_TOKEN' not in os.environ
assert 'GOOGLE_APPLICATION_CREDENTIALS' not in os.environ
entry = Path(__file__)
workspace = Path.cwd()
action, *args = sys.argv[1:]
if action == 'release':
    assert entry == Path({str(cleanup)!r})
    directory_arg = Path(args[0])
    assert str(directory_arg).startswith('/proc/self/fd/')
    directory = directory_arg.resolve(strict=True)
    if (workspace / 'wait-release').exists():
        (directory / 'release-started').touch()
        time.sleep(0.4)
    shutil.rmtree(directory)
    with Path({str(cleaned)!r}).open('a') as log:
        print(directory.name, file=log)
elif action == 'check':
    directory, report = map(Path, args)
    assert Path(os.environ['REVIEW_VALUE']) == directory
    assert directory == workspace
    assert (directory / 'private-data').read_text() == str(directory)
    if (directory.parent / 'wait-check').exists():
        (directory / 'check-started').touch()
        time.sleep(30)
    if (directory.parent / 'check-unrelated').exists():
        (directory.parent / '.runtime-check-unrelated').mkdir()
        sys.exit(7)
    if (directory.parent / 'swap').exists():
        directory.rename(directory.parent / '.runtime-moved')
        directory.mkdir()
    if (directory.parent / 'disappear').exists():
        shutil.rmtree(directory)
    if (directory.parent / 'swap').exists() or (directory.parent / 'disappear').exists():
        sys.exit(7)
    report.write_text('{{"tests":1,"passed":1}}')
elif action == 'bootstrap':
    (workspace / '.runtime-bootstrap-unrelated').mkdir()
else:
    assert action == 'prepare'
    directory = Path(tempfile.mkdtemp(prefix='.runtime-', dir=workspace))
    (directory / 'private-data').write_text(str(directory))
    if (workspace / 'invalid').exists():
        print('{{"version":1,"status":"ready"}}')
        shutil.rmtree(directory)
        sys.exit(7)
    if (workspace / 'wait').exists():
        def cleanup_interrupted(*unused):
            shutil.rmtree(directory)
            sys.exit(1)
        import signal
        signal.signal(signal.SIGTERM, cleanup_interrupted)
        time.sleep(30)
    report = str(directory / 'report.json')
    check_args = [str(entry), 'check', str(directory), report]
    if (workspace / 'bad-check').exists():
        check_args[1] = 'unexpected-action'
    if (workspace / 'bad-release').exists():
        release = [str(entry), 'unexpected-action', str(directory)]
    else:
        release = [str(entry), 'release', str(directory)]
    invoke = lambda cwd, args: dict(cwd=str(cwd), command=sys.executable, args=args)
    record = dict(version=1, status='ready', project='metadata', endpoints={{}},
        focused=dict(**invoke(directory, check_args), report=report,
            env={{'REVIEW_VALUE': str(directory)}}),
        release=invoke(workspace, release))
    if (workspace / 'bad-env').exists():
        record['focused']['env']['PATH'] = '/wrong'
    if (workspace / 'bad-ready').exists():
        record['status'] = 'failed'
    if (workspace / 'ambiguous').exists():
        unrelated = workspace / '.runtime-ambiguous'
        unrelated.mkdir()
        print(json.dumps(record) + json.dumps(record))
    elif (workspace / 'claim-existing').exists():
        record['release']['args'][-1] = str(workspace / '.runtime-bootstrap-unrelated')
        print(json.dumps(record))
    else:
        print(json.dumps(record))
""")

    def invocation(cwd, *args, **fields):
        return {"cwd": cwd, "command": str(executable), "args": list(args), **fields}

    config = {
        "entry": "entry.py",
        "sha256": hashlib.sha256(cleanup.read_bytes()).hexdigest(),
        "cleanup_entry": str(cleanup),
        "runtime_prefix": ".runtime-",
        "environment": ["REVIEW_VALUE"],
        "startup_timeout": 1,
        "check_timeout": 3,
        "prepare": invocation("{workspace}", "{entry}", "prepare"),
        "release": invocation("{workspace}", "{cleanup_entry}", "release", "{runtime}"),
        "checks": {"focused": invocation("{runtime}", "{entry}", "check", "{runtime}", "{runtime}/report.json", report="{runtime}/report.json")},
    }
    monkeypatch.setenv("GITHUB_TOKEN", "ambient")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "ambient")
    return config, cleanup, cleaned


@pytest.mark.parametrize("installed", [False, True])
def test_actual_workspace_entry_and_launcher(tmp_path, fixture, monkeypatch, _use_real_commands, installed, request):
    config, entry, cleaned = fixture
    source = tmp_path / "source"
    source.mkdir()
    if installed:
        (source / "product.txt").write_text("product has no provider entry")
    else:
        shutil.copyfile(entry, source / "entry.py")
    for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "review")):
        subprocess.run(["git", *args], cwd=source, check=True)
    if installed:
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
        installation = tmp_path / "installed"
        installation.mkdir()
        installed_path = installation / "adapter.py"
        # The fixture's cleanup assertion also pins its real installed path.
        installed_path.write_text(entry.read_text().replace(str(entry), str(installed_path)))
        installed_path.chmod(0o444)
        installation.chmod(0o555)
        request.addfinalizer(lambda: installation.chmod(0o755))
        config.update(entry=str(installed_path), cleanup_entry=str(installed_path), sha256=hashlib.sha256(installed_path.read_bytes()).hexdigest(), entry_mode="installed", head=head)
    registry = tmp_path / "providers.json"
    registry.write_text(json.dumps({"example/project": config}))
    monkeypatch.setenv(CONFIG, str(registry))
    with bind_review_test_workspace("example/project", "strong"), isolated_local_llm_worktree(source) as private:
        workspace = Path(private)
        output = subprocess.run([sys.executable, "-I", f"../{LAUNCHER}", "all"], cwd=workspace, capture_output=True, text=True)
        assert output.returncode == 0, output.stderr
        assert subprocess.check_output(["git", "diff", "HEAD"], cwd=workspace) == b""
        assert output.stdout.splitlines() == [
            "Review runtime provider ready",
            '{"check": "focused", "report": {"tests": 1, "passed": 1}}',
            "Review runtime check focused exit=0",
        ]
    assert len(cleaned.read_text().splitlines()) == 1
    assert not workspace.parent.exists()


def _workspace(path, entry):
    path.mkdir(parents=True)
    shutil.copyfile(entry, path / "entry.py")
    return path


@pytest.mark.parametrize(
    "marker,error,diagnostic",
    [
        ("invalid", RuntimeError, "exited unsuccessfully"),
        ("bad-check", ValueError, "check invocation differs"),
        ("bad-release", ValueError, "release invocation differs"),
        ("bad-ready", ValueError, "invalid runtime readiness"),
        ("ambiguous", ValueError, "Extra data"),
        ("bad-env", ValueError, "outside the operator allowlist"),
        ("wait", subprocess.TimeoutExpired, "timed out"),
        ("wait-check", subprocess.TimeoutExpired, "timed out"),
    ],
)
def test_failures_release_through_configured_command(tmp_path, fixture, marker, error, diagnostic, capfd):
    config, entry, cleanup = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    (workspace / marker).touch()
    with pytest.raises(error, match=diagnostic):
        run_provider(workspace, "all", Provider.parse(config))
    assert '"passed"' not in capfd.readouterr().out
    if marker in {"bad-check", "bad-ready", "bad-env", "wait-check"}:
        assert len(cleanup.read_text().splitlines()) == 1
        assert not list(workspace.glob(".runtime-*"))
    else:
        assert not cleanup.exists()
        if marker in {"bad-release", "ambiguous"}:
            assert list(workspace.glob(".runtime-*"))
        else:
            assert not list(workspace.glob(".runtime-*"))


def test_bootstrap_and_check_directories_are_not_released(tmp_path, fixture):
    config, entry, cleaned = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    config["bootstrap"] = {**config["prepare"], "args": ["{entry}", "bootstrap"]}
    (workspace / "check-unrelated").touch()
    assert run_provider(workspace, "all", Provider.parse(config)) == 7
    assert len(cleaned.read_text().splitlines()) == 1
    assert sorted(path.name for path in workspace.glob(".runtime-*")) == [".runtime-bootstrap-unrelated", ".runtime-check-unrelated"]


def test_prepare_cannot_claim_bootstrap_directory(tmp_path, fixture):
    config, entry, cleaned = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    config["bootstrap"] = {**config["prepare"], "args": ["{entry}", "bootstrap"]}
    (workspace / "claim-existing").touch()
    with pytest.raises(ValueError, match="outside the new private runtime namespace"):
        run_provider(workspace, "all", Provider.parse(config))
    assert (workspace / ".runtime-bootstrap-unrelated").is_dir()
    assert not cleaned.exists()


@pytest.mark.parametrize("marker,diagnostic", [("swap", "was replaced"), ("disappear", "disappeared or moved")])
def test_lost_owner_fails_without_releasing_other_directories(tmp_path, fixture, marker, diagnostic, capfd):
    config, entry, cleaned = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    (workspace / marker).touch()
    assert run_provider(workspace, "all", Provider.parse(config)) == 7
    assert diagnostic in capfd.readouterr().err
    assert not cleaned.exists()
    if marker == "swap":
        assert (workspace / ".runtime-moved/private-data").is_file()
        assert len(list(workspace.glob(".runtime-*"))) == 2


def test_late_replacement_cannot_redirect_release(tmp_path, fixture, monkeypatch, capfd):
    config, entry, cleaned = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    original_run = review_runtime_provider._run

    def swap_at_dispatch(invocation, paths, env, timeout, stdout=None, *, runtime_fd=None):
        if runtime_fd is not None:
            original = paths.runtime
            original.rename(workspace / ".runtime-renamed")
            original.mkdir()
            (original / "unrelated-data").write_text("preserve")
        return original_run(invocation, paths, env, timeout, stdout, runtime_fd=runtime_fd)

    monkeypatch.setattr(review_runtime_provider, "_run", swap_at_dispatch)
    assert run_provider(workspace, "all", Provider.parse(config)) == 1
    assert "release left its runtime directory or a replacement" in capfd.readouterr().err
    assert cleaned.read_text().splitlines() == [".runtime-renamed"]
    assert [path.read_text() for path in workspace.glob(".runtime-*/unrelated-data")] == ["preserve"]


def test_concurrent_runtime_directories_and_cleanup_are_isolated(tmp_path, fixture):
    config, entry, cleaned = fixture
    roots = [_workspace(tmp_path / name / "repository", entry) for name in ("first", "second")]
    untouched = roots[0] / ".runtime-existing"
    untouched.mkdir()
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda path: run_provider(path, "all", Provider.parse(config)), roots)) == [0, 0]
    assert len(set(cleaned.read_text().splitlines())) == 2
    assert untouched.is_dir()
    assert not list(roots[1].glob(".runtime-*"))


@pytest.mark.parametrize("phase", ["check", "release"])
def test_signal_releases_active_runtime(tmp_path, fixture, phase):
    config, entry, cleaned = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    (workspace / f"wait-{phase}").touch()
    launcher = workspace.parent / LAUNCHER
    shutil.copyfile(Path(__file__).parents[1] / "src/auto_coder" / LAUNCHER, launcher)
    (workspace.parent / "review-runtime-provider.json").write_text(json.dumps(config))
    with subprocess.Popen([sys.executable, "-I", str(launcher), "all"], stdout=subprocess.PIPE, text=True) as process:
        try:
            deadline = time.monotonic() + 5
            while not list(workspace.glob(f".runtime-*/{phase}-started")) and time.monotonic() < deadline:
                time.sleep(0.02)
            assert list(workspace.glob(f".runtime-*/{phase}-started"))
            process.send_signal(signal.SIGTERM)
            assert process.wait(12) == 130
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    assert len(cleaned.read_text().splitlines()) == 1
    assert not list(workspace.glob(".runtime-*"))


@pytest.mark.parametrize("fault", ["wrong-head", "dirty-source", "writable-entry", "writable-release", "foreign-entry", "foreign-release", "alternate-install"])
def test_installed_provider_refuses_untrusted_installation(tmp_path, fixture, fault, request, _use_real_commands):
    config, entry, _ = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "entry.py"], cwd=workspace, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "head"], cwd=workspace, check=True)
    if fault == "dirty-source":
        (workspace / "entry.py").write_text("changed tracked source")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=workspace, text=True).strip()
    install = tmp_path / "installation"
    install.mkdir()
    installed, release = install / "entry.py", install / "release.py"
    for path in (installed, release):
        shutil.copyfile(entry, path)
        path.chmod(0o444)
    if fault == "writable-entry":
        installed.chmod(0o644)
    if fault == "writable-release":
        release.chmod(0o644)
    if fault == "foreign-entry":
        installed = workspace / "entry.py"
    if fault == "foreign-release":
        release = workspace / "entry.py"
    if fault == "alternate-install":
        alternate = tmp_path / "alternate"
        alternate.mkdir()
        release = alternate / "release.py"
        shutil.copyfile(entry, release)
        release.chmod(0o444)
        alternate.chmod(0o555)
        request.addfinalizer(lambda: alternate.chmod(0o755))
    install.chmod(0o555)
    request.addfinalizer(lambda: install.chmod(0o755))
    config.update(entry=str(installed), cleanup_entry=str(release), entry_mode="installed", head="0" * 40 if fault == "wrong-head" else head)
    diagnostics = {"wrong-head": "admitted head", "dirty-source": "unmodified tracked files", "writable": "read-only", "foreign": "outside review sources", "alternate-install": "share the pinned installation"}
    diagnostic = diagnostics.get(fault, diagnostics.get(fault.split("-")[0]))
    with pytest.raises(ValueError, match=diagnostic):
        run_provider(workspace, "all", Provider.parse(config))
    assert not list(workspace.glob(".runtime-*"))


@pytest.mark.parametrize(
    ("phase", "diagnostic"),
    [("rev-parse", "exact HEAD"), ("diff", "tracked source"), ("after-check", "tracked source")],
)
def test_installed_verification_timeout_fails_closed(tmp_path, fixture, phase, diagnostic, request, monkeypatch, capfd):
    config, entry, cleaned = fixture
    workspace = _workspace(tmp_path / "private/repository", entry)
    installation = tmp_path / "installed"
    installation.mkdir()
    installed = installation / "adapter.py"
    installed.write_text(entry.read_text().replace(str(entry), str(installed)))
    installed.chmod(0o444)
    installation.chmod(0o555)
    request.addfinalizer(lambda: installation.chmod(0o755))
    head = "a" * 40
    config.update(
        entry=str(installed),
        cleanup_entry=str(installed),
        sha256=hashlib.sha256(installed.read_bytes()).hexdigest(),
        entry_mode="installed",
        head=head,
        startup_timeout=420,
    )

    calls = []

    def verify_command(argv, **kwargs):
        assert kwargs["timeout"] == 420
        assert kwargs["cwd"] == workspace
        calls.append(argv[2])
        if argv[2] == phase or (phase == "after-check" and calls == ["rev-parse", "diff", "rev-parse", "diff"]):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return argv[2]

    def head_output(argv, **kwargs):
        assert verify_command(argv, **kwargs) == "rev-parse"
        assert argv[3:] == ["--verify", "HEAD"]
        return head + "\n"

    def tracked_content(argv, **kwargs):
        assert verify_command(argv, **kwargs) == "diff"
        assert argv[3:] == ["--quiet", "--no-ext-diff", "--ignore-submodules=none", "HEAD", "--"]
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(review_runtime_provider.subprocess, "check_output", head_output)
    monkeypatch.setattr(review_runtime_provider.subprocess, "run", tracked_content)
    with pytest.raises(RuntimeError, match=rf"{diagnostic} verification timed out after 420s"):
        run_provider(workspace, "all", Provider.parse(config))
    if phase == "after-check":
        assert calls == ["rev-parse", "diff", "rev-parse", "diff"]
        assert len(cleaned.read_text().splitlines()) == 1
    else:
        assert calls == (["rev-parse"] if phase == "rev-parse" else ["rev-parse", "diff"])
        assert not cleaned.exists()
    assert not list(workspace.glob(".runtime-*"))
    assert '"passed"' not in capfd.readouterr().out
