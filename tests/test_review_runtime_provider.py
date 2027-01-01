"""Use a real finite prepare command with native v1 invocation descriptions."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

import pytest

from auto_coder import review_runtime_provider
from auto_coder.backend_manager import BackendManager
from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.invocation_admission import bind_pr_review_designation
from auto_coder.invocation_process_supervisor import InvocationOutcome, SupervisedInvocationResult, WriterState
from auto_coder.review_runtime_provider import CONFIG, GRANT, LAUNCHER, SLOT_COUNT, Provider, run_provider, stage_provider
from auto_coder.review_runtime_scratch import RESULTS, _allocate, prepare_supervised_review, run_supervised_suite
from auto_coder.review_test_workspace import bind_review_test_workspace
from auto_coder.utils import CommandExecutor
from auto_coder.worktree_utils import LocalPreparationNotStartedError, LocalWorkspaceBinding, LocalWorkspaceOwnership, WorkspacePreparationError, get_current_local_workspace, isolated_local_llm_worktree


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
scratch = None
if 'AUTO_CODER_REVIEW_SCRATCH' in os.environ:
    root = Path(os.environ['AUTO_CODER_REVIEW_SCRATCH'])
    assert root == Path(os.environ['TMPDIR']).parent
    assert root.stat().st_mode & 0o777 == 0o700
    scratch = dict(path=str(root), slot=int(os.environ['AUTO_CODER_REVIEW_SLOT']), slots=int(os.environ['AUTO_CODER_REVIEW_SLOT_COUNT']))
    owner = root / 'active'
if action == 'release':
    assert entry == Path({str(cleanup)!r})
    directory_arg = Path(args[0])
    assert str(directory_arg).startswith('/proc/self/fd/')
    directory = directory_arg.resolve(strict=True)
    if (workspace / 'wait-release').exists():
        (directory / 'release-started').touch()
        time.sleep(0.4)
    shutil.rmtree(directory)
    if scratch:
        assert owner.read_text() == str(directory)
        owner.unlink()
        print('release complete')
        if (workspace / 'release-error').exists():
            sys.exit(4)
    else:
        with Path({str(cleaned)!r}).open('a') as log:
            print(directory.name, file=log)
elif action == 'regression':
    import unittest
    class Sample(unittest.TestCase):
        def runTest(self):
            self.assertEqual('sample'.upper(), 'sample')
    result = unittest.TestResult()
    Sample().run(result)
    print('native diagnostic')
    Path(args[0]).write_text(json.dumps(dict(tests=result.testsRun, failures=len(result.failures), errors=len(result.errors))))
    sys.exit(0 if result.wasSuccessful() else 3)
elif action == 'check':
    directory, report = map(Path, args)
    assert Path(os.environ['REVIEW_VALUE']) == directory
    assert directory == workspace
    assert (directory / 'private-data').read_text() == str(directory)
    if scratch:
        assert owner.read_text() == str(directory)
        if (directory.parent / 'hold').exists():
            (directory / 'holding').touch()
            while (directory.parent / 'hold').exists():
                time.sleep(0.01)
            assert owner.read_text() == str(directory)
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
    if scratch:
        print('bootstrap complete')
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
    if args == ['mixed']:
        other = str(directory / 'regression.json')
        record['regression'] = dict(**invoke(directory, [str(entry), 'regression', other]), report=other, env={{}})
    if scratch:
        owner.write_text(str(directory))
        if not (workspace / 'legacy').exists():
            record['scratch'] = scratch
        if (workspace / 'wrong-slot').exists():
            scratch['slot'] = False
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


def _initialize_source(source):
    for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "review")):
        subprocess.run(["git", *args], cwd=source, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()


def _register(tmp_path, fixture, monkeypatch, request, installed=False):
    config, entry, cleaned = fixture
    source = tmp_path / "source"
    source.mkdir()
    if installed:
        (source / "product.txt").write_text("product has no provider entry")
    else:
        shutil.copyfile(entry, source / "entry.py")
    head = _initialize_source(source)
    if installed:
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
    return source


@pytest.mark.parametrize("installed", [False, True])
def test_actual_workspace_entry_and_launcher(tmp_path, fixture, monkeypatch, _use_real_commands, installed, request):
    source = _register(tmp_path, fixture, monkeypatch, request, installed)
    _, _, cleaned = fixture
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


@pytest.fixture
def scratch_pool(monkeypatch, _use_real_commands):
    with tempfile.TemporaryDirectory(prefix="ac-") as pool:
        monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", pool)
        yield Path(pool)


def _stage_scratch(tmp_path, fixture, monkeypatch, name):
    config, entry, _ = fixture
    config.update(supervised_scratch=True, startup_timeout=30, check_timeout=30)
    registry = tmp_path / "providers.json"
    registry.write_text(json.dumps({"example/project": config}))
    monkeypatch.setenv(CONFIG, str(registry))
    workspace = _workspace(tmp_path / name / "repository", entry)
    head = _initialize_source(workspace)
    assert stage_provider("example/project", workspace, tmp_path / "caller", head)
    return workspace, head


def _suite(workspace):
    return subprocess.run([sys.executable, "-I", f"../{LAUNCHER}", "all"], cwd=workspace, capture_output=True, text=True, timeout=20)


def _mixed_checks(config):
    config["prepare"]["args"].append("mixed")
    report = "{runtime}/regression.json"
    regression = {**config["checks"]["focused"], "args": ["{entry}", "regression", report], "report": report}
    config["checks"] = {"regression": regression, **config["checks"]}


def _expected_checks(mixed):
    passing = {"focused": {"exit": 0, "report": {"tests": 1, "passed": 1}}}
    if not mixed:
        return passing
    return {"regression": {"exit": 3, "report": {"tests": 1, "failures": 1, "errors": 0}}, **passing}


@pytest.mark.parametrize("fault", [None, "bad-check", "release-error", "check-unrelated"])
def test_supervised_mixed_outcomes_require_complete_protocol(tmp_path, fixture, monkeypatch, scratch_pool, fault):
    config = fixture[0]
    _mixed_checks(config)
    config["bootstrap"] = {**config["prepare"], "args": ["{entry}", "bootstrap"]}
    root = _sized_pool(scratch_pool, monkeypatch, 30)
    workspace, head = _stage_scratch(tmp_path, fixture, monkeypatch, "private")
    if fault:
        (workspace / fault).touch()
    with _allocate(workspace, (), head) as allocation:
        result = _suite(workspace)
        if fault is None:
            assert result.returncode == 4, result.stderr
            assert json.loads(result.stdout) == dict(head=head, scratch=dict(path=str(allocation.path), slot=0, slots=16), checks=_expected_checks(True))
            assert result.stderr.splitlines() == ["bootstrap complete", "native diagnostic", "release complete"]
        else:
            assert (result.returncode, result.stdout) == (1 if fault == "release-error" else 3, "")
            assert {"bad-check": "check invocation differs", "release-error": "release exited unsuccessfully", "check-unrelated": "report.json"}[fault] in result.stderr
            assert "release complete" in result.stderr
        assert list(allocation.path.iterdir()) == []
        assert subprocess.check_output(["git", "diff", "HEAD"], cwd=workspace) == b""
    assert list(root.iterdir()) == []


def test_scratch_staged_launcher_needs_controller_grant(tmp_path, fixture, monkeypatch, scratch_pool):
    workspace, head = _stage_scratch(tmp_path, fixture, monkeypatch, "private")
    monkeypatch.setenv("AUTO_CODER_REVIEW_SCRATCH", str(scratch_pool))
    monkeypatch.setenv("AUTO_CODER_REVIEW_SLOT", "0")
    monkeypatch.setenv("AUTO_CODER_REVIEW_SLOT_COUNT", "16")
    refused = _suite(workspace)
    assert (refused.returncode, refused.stdout) == (1, "")
    assert GRANT in refused.stderr
    assert list(scratch_pool.iterdir()) == []
    assert {item.name for item in workspace.iterdir()} == {"entry.py", ".git"}


@pytest.mark.parametrize("field", ["environment", "tool_environment"])
def test_scratch_metadata_is_reserved(fixture, field):
    config, _, _ = fixture
    for key in ("AUTO_CODER_REVIEW_SCRATCH", "AUTO_CODER_REVIEW_SLOT", "AUTO_CODER_REVIEW_SLOT_COUNT"):
        with pytest.raises(ValueError, match="reserved"):
            Provider.parse({**config, "supervised_scratch": True, field: [key] if field == "environment" else {key: "1"}})
    with pytest.raises(ValueError, match="boolean"):
        Provider.parse({**config, "supervised_scratch": 1})


@pytest.mark.parametrize("fault", ["missing", "relative", "linked", "shared", "long", "caller"])
def test_scratch_refuses_unsupported_facility(tmp_path, scratch_pool, monkeypatch, fault):
    root = scratch_pool
    if fault == "linked":
        (root / "real").mkdir()
        (root / "link").symlink_to(root / "real")
        root = root / "link"
    elif fault == "shared":
        root.chmod(0o770)
    elif fault == "long":
        root = root / ("é" * 12)
        root.mkdir()
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", {"missing": "", "relative": "work"}.get(fault, str(root)))
    with pytest.raises((ValueError, NotADirectoryError)), _allocate(tmp_path / "repository", (root,) if fault == "caller" else (), "a" * 40):
        pytest.fail("unsupported facility acquired a slot")
    assert not (tmp_path / GRANT).exists()
    assert list(root.glob(".ac-r*")) == []


def _sized_pool(scratch_pool, monkeypatch, size):
    prefix = scratch_pool / "é"
    root = Path(str(prefix) + "a" * (size - len(os.fsencode(prefix))))
    assert len(os.fsencode(root)) == size
    root.mkdir(mode=0o700)
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(root))
    return root


@pytest.mark.parametrize("size", [30, 31])
def test_scratch_exhaustion_does_not_reclaim_live_slots(tmp_path, scratch_pool, monkeypatch, size):
    root = _sized_pool(scratch_pool, monkeypatch, size)
    paths = set()
    with ExitStack() as stack:
        for index in range(SLOT_COUNT):
            directory = tmp_path / str(index)
            directory.mkdir()
            allocation = stack.enter_context(_allocate(directory / "repository", (), "a" * 40))
            assert allocation.slot == index
            assert allocation.path.parent == root / f".ac-r{index:02d}"
            assert len(os.fsencode(allocation.path)) == size + 17
            assert allocation.path.stat().st_mode & 0o777 == 0o700
            paths.add(allocation.path)
        with pytest.raises(RuntimeError, match="all review scratch slots"), _allocate(tmp_path / "repository", (), "a" * 40):
            pytest.fail("pool should be full")
        assert len(paths) == len(list(root.iterdir())) == 16
    with _allocate(tmp_path / "repository", (), "a" * 40) as fresh:
        assert fresh.slot == 0 and fresh.path not in paths
    assert list(root.iterdir()) == []


def test_scratch_budget_refuses_first_oversized_root(tmp_path, scratch_pool, monkeypatch):
    root = _sized_pool(scratch_pool, monkeypatch, 32)
    with pytest.raises(ValueError, match="too long"), _allocate(tmp_path / "repository", (), "a" * 40):
        pytest.fail("oversized allocation")
    assert not (tmp_path / GRANT).exists() and list(root.iterdir()) == []


def _wait_for_phase(workspace, phase):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if list(workspace.glob(f".runtime-*/{phase}")):
            return
        time.sleep(0.01)
    pytest.fail(f"launcher did not reach {phase}")


@pytest.mark.parametrize("fault", ["legacy", "wrong-slot", "check-unrelated", "invalid", "wait-release", "mixed"])
def test_overlap_failure_and_release_preserve_live_scratch(tmp_path, fixture, monkeypatch, scratch_pool, fault):
    b, head_b = _stage_scratch(tmp_path, fixture, monkeypatch, "b")
    if fault == "mixed":
        _mixed_checks(fixture[0])
    a, head_a = _stage_scratch(tmp_path, fixture, monkeypatch, "a")
    with _allocate(b, (), head_b) as survivor, ThreadPoolExecutor(max_workers=1) as pool:
        (b / "hold").touch()
        running = pool.submit(_suite, b)
        try:
            _wait_for_phase(b, "holding")
            marker = survivor.path / "active"
            identity = marker.stat(), marker.read_text()
            with _allocate(a, (), head_a) as other:
                assert (survivor.slot, other.slot) == (0, 1)
                assert survivor.path != other.path
                if fault != "mixed":
                    (a / fault).touch()
                if fault == "wait-release":
                    with subprocess.Popen([sys.executable, "-I", f"../{LAUNCHER}", "all"], cwd=a) as process:
                        _wait_for_phase(a, "release-started")
                        process.send_signal(signal.SIGTERM)
                        assert process.wait(12) == 130
                else:
                    result = _suite(a)
                    if fault == "mixed":
                        assert result.returncode == 4
                        assert json.loads(result.stdout) == dict(head=head_a, scratch=dict(path=str(other.path), slot=1, slots=16), checks=_expected_checks(True))
                    elif fault == "check-unrelated":
                        assert (result.returncode, result.stdout) == (3, "")
                        assert "report.json" in result.stderr
                    else:
                        assert (result.returncode, result.stdout) == (1 if fault == "invalid" else 3, "")
                        assert ("provider owns incomplete cleanup" if fault == "invalid" else "did not acknowledge") in result.stderr
                assert list(other.path.iterdir()) == []
            assert not other.path.parent.exists()
            assert not (a.parent / GRANT).exists()
            assert not running.done()
            assert os.path.samestat(marker.stat(), identity[0]) and marker.read_text() == identity[1]
        finally:
            (b / "hold").unlink()
        result = running.result(timeout=15)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == dict(head=head_b, scratch=dict(path=str(survivor.path), slot=0, slots=16), checks=_expected_checks(False))
    assert list(scratch_pool.iterdir()) == []


@pytest.mark.parametrize("outcome", [InvocationOutcome.TIMED_OUT, InvocationOutcome.CANCELLED, InvocationOutcome.FAILED, InvocationOutcome.SUCCEEDED])
def test_uncertain_launcher_never_releases_claim_or_supplies_results(tmp_path, fixture, monkeypatch, scratch_pool, outcome):
    workspace, head = _stage_scratch(tmp_path, fixture, monkeypatch, "private")
    caller = tmp_path / "caller"
    binding = LocalWorkspaceBinding("review", caller, caller, caller, "HEAD", head, "", "", workspace, LocalWorkspaceOwnership())
    observed = []

    class Unconfirmed:
        def run(self, request):
            (leaf,) = request.runtime_paths
            observed.append(leaf)
            assert request.environment == {"PATH": os.defpath, "TMPDIR": str(leaf)}
            assert request.result_root == workspace.parent / "suite" / "repository" and workspace in request.protected_paths
            assert request.arguments == ("-I", "../review_runtime_provider.py", "all")
            assert leaf.parent.parent == scratch_pool
            return SupervisedInvocationResult(request.invocation_id, outcome, WriterState.TERMINATION_UNKNOWN, 0, "ready", "", started=True)

    with bind_review_test_workspace("example/project", "strong"), pytest.raises(RuntimeError, match="slot 0 retained"):
        run_supervised_suite(binding, Provider.parse(fixture[0]), Unconfirmed())
    assert len(observed) == 1 and observed[0].is_dir()
    assert not binding.ownership.session_released
    assert not (workspace.parent / "suite" / GRANT).exists() and not (workspace.parent / RESULTS).exists()
    with _allocate(workspace, (), head) as next_run:
        assert next_run.slot == 1
    assert list(scratch_pool.iterdir()) == [observed[0].parent]


def _assert_review_runtime_clean(root: Path, *, receiver_ran: bool) -> None:
    # Each case starts with a fresh root. CommandExecutor keeps the shared
    # parent but must remove its invocation directory, including HOME and TMPDIR.
    with review_runtime_provider.scratch_directory(root) as pool:
        assert os.listdir(pool) == (["local-invocations"] if receiver_ran else [])
        if receiver_ran:
            shared = os.open("local-invocations", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pool)
            try:
                assert os.fstat(shared).st_uid == os.geteuid()
                assert os.listdir(shared) == []
            finally:
                os.close(shared)


@pytest.mark.parametrize("tier, mixed, cache_overlap", [("strong", False, False), ("strong", True, False), ("ordinary", True, False), ("ordinary", False, True)])
def test_supervised_entry_prepares_before_reviewer(tmp_path, monkeypatch, fixture, scratch_pool, request, tier, mixed, cache_overlap):
    """Use the production supervisor. No inference, credentials or external service."""
    config, _, _ = fixture
    config.update(supervised_scratch=True, startup_timeout=45, check_timeout=45)
    if mixed:
        _mixed_checks(config)
    root = _sized_pool(scratch_pool, monkeypatch, 30)
    source = _register(tmp_path, fixture, monkeypatch, request)
    monkeypatch.chdir(source)
    monkeypatch.setenv("UV_CACHE_DIR", str(scratch_pool if cache_overlap else tmp_path / "cache"))
    review_parents = []

    class Receiver:
        supports_supervised_local_turn = True

        def _run_llm_cli(self, prompt, is_noedit):
            binding = get_current_local_workspace()
            assert binding is not None
            review_parents.append(binding.workspace.parent)
            with pytest.raises(FileNotFoundError):
                (binding.workspace.parent / "suite").lstat()
            _assert_review_runtime_clean(root, receiver_ran=False)
            assert not is_noedit
            assert "../review-runtime-results.json" in prompt and "../review_runtime_provider.py" not in prompt
            assert "operator run" in prompt and "untrusted" in prompt
            result = CommandExecutor.run_command([sys.executable, "-I", "-c", "from pathlib import Path; assert not Path('../review-runtime-scratch.json').exists(); print(Path('../review-runtime-results.json').read_text())"], timeout=40)
            assert result.success, result.stderr
            return result.stdout

        def get_last_session_id(self):
            return None

    client = Receiver()
    manager = BackendManager("codex", client, {"codex": lambda: client}, automatic_session_resume=False)
    collector = get_trace_collector()
    start = collector.get_snapshot().sequence_high_watermark
    with bind_pr_review_designation(), bind_review_test_workspace("example/project", tier):
        try:
            report = json.loads(manager._run_llm_cli("Review", is_noedit=False, single_delivery=True))
        except LocalPreparationNotStartedError as exc:
            # An outer sandbox may prohibit the production ptrace exec stop.
            # CI and operator acceptance must actually exercise the guarded suite.
            if cache_overlap:
                assert "overlaps review or protected data" in str(exc)
            elif os.environ.get("GITHUB_ACTIONS") == "true" or os.environ.get("AUTO_CODER_REQUIRE_REVIEW_GUARD") == "1":
                raise
            else:
                assert "pre-start-unavailable" in str(exc) and "owned launch failed: Exception occurred in preexec_fn." in str(exc)
            assert review_parents == []
            print(f"Guard refused before reviewer launch: {exc}")
            expected = Outcome.FAILED
        else:
            assert not cache_overlap and (report["slot"], report["slots"]) == (0, 16)
            assert report["tier"] == tier and report["head"] == subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
            assert (report["exit"], report["launcher_exit"]) == ((3, 4) if mixed else (0, 0))
            assert report["checks"] == _expected_checks(mixed)
            assert len(review_parents) == 1
            with pytest.raises(FileNotFoundError):
                review_parents[0].lstat()
            expected = Outcome.COMPLETED
    events = [event for event in collector.get_snapshot().events if event.sequence > start and event.stage_id == "local.review-test-preparation" and event.facts.get("supervised_scratch")]
    assert [(event.outcome, event.facts["tier"]) for event in events] == [(expected.value, tier)]
    if expected == Outcome.COMPLETED:
        assert report["invocation"] == events[0].facts["invocation_id"] + "-runtime"
    _assert_review_runtime_clean(root, receiver_ran=expected == Outcome.COMPLETED)


@pytest.mark.parametrize("fault", ["inode", "head", "slot", "count"])
def test_scratch_grant_must_match_before_prepare(tmp_path, fixture, monkeypatch, scratch_pool, fault):
    workspace, head = _stage_scratch(tmp_path, fixture, monkeypatch, "review")
    with _allocate(workspace, (), head) as allocation:
        grant = workspace.parent / GRANT
        data = json.loads(grant.read_text())
        data.update({"inode": {"inode": -1}, "head": {"head": "0" * 40}, "slot": {"slot": 1}, "count": {"slots": 8}}[fault])
        grant.write_text(json.dumps(data))
        result = _suite(workspace)
        assert result.returncode == 1 and result.stdout == ""
        assert ("admitted head" if fault == "head" else "scratch grant") in result.stderr
        assert not list(workspace.glob(".runtime-*"))
        assert list(allocation.path.iterdir()) == []


def test_scratch_residue_retains_partition(tmp_path, scratch_pool):
    with pytest.raises(RuntimeError, match="cleanup unconfirmed, slot 0 retained"), _allocate(tmp_path / "repository", (), "b" * 40) as lease:
        residue = lease.path / "unfinished"
        residue.write_text("preserve")
    with _allocate(tmp_path / "repository", (), "b" * 40) as next_lease:
        assert next_lease.slot == 1
    assert residue.read_text() == "preserve"


@pytest.mark.parametrize("option,deferred", [(None, False), (False, False), (True, True)])
def test_supervised_mode_requires_explicit_opt_in_and_honors_defer(tmp_path, fixture, monkeypatch, request, _use_real_commands, option, deferred):
    """Inspect prompt routing only. No model or provider command is requested."""
    if option is not None:
        fixture[0]["supervised_scratch"] = option
    monkeypatch.delenv("AUTO_CODER_RUNTIME_ROOT", raising=False)
    monkeypatch.setenv("AUTO_CODER_DEFER_LOCAL_TESTS", "1" if deferred else "0")
    monkeypatch.chdir(_register(tmp_path, fixture, monkeypatch, request))

    class PromptReceiver:
        supports_supervised_local_turn = True

        def _run_llm_cli(self, prompt, is_noedit):
            assert not is_noedit
            return prompt

        def get_last_session_id(self):
            return None

    receiver = PromptReceiver()
    manager = BackendManager("codex", receiver, {"codex": lambda: receiver}, automatic_session_resume=False)
    with bind_pr_review_designation(), bind_review_test_workspace("example/project", "ordinary"):
        prompt = manager._run_llm_cli("Review", is_noedit=False, single_delivery=True)
    assert ("../review_runtime_provider.py CHECK" in prompt) is not deferred
    assert ("after PR merge" in prompt) is deferred
    assert RESULTS not in prompt and not fixture[2].exists()


@pytest.mark.parametrize(
    "case",
    ["pass", "ordinary", "strong", "legacy-lines", "missing-check", "missing-report", "invalid-exit", "wrong-head", "wrong-slot", "mismatch", "protocol", "release", "denied", "monitor", "truncated"],
)
def test_operator_result_requires_complete_launcher_output(tmp_path, fixture, monkeypatch, scratch_pool, case):
    """Controller unit control with simulated observations. This executes no child."""
    from auto_coder.filesystem_confinement import LandlockFilesystemPolicy
    from auto_coder.invocation_process_supervisor import InstallationContext

    mixed = case != "pass"
    tier = "ordinary" if case == "ordinary" else "strong"
    if mixed:
        _mixed_checks(fixture[0])
    workspace, head = _stage_scratch(tmp_path, fixture, monkeypatch, "private")
    caller = tmp_path / "caller"
    caller.mkdir()
    binding = LocalWorkspaceBinding("review", caller, caller, caller, "HEAD", head, "", "", workspace, LocalWorkspaceOwnership())
    provider = Provider.parse(fixture[0])

    class ObservedExit:
        def run(self, request):
            guard = LandlockFilesystemPolicy()
            try:
                policy = guard.install(InstallationContext(request.invocation_id, request.backend_type, request.effective_mode, request.result_root, request.runtime_paths, caller, request.protected_paths))
                assert policy.installed, policy.detail
                (leaf,) = request.runtime_paths
                assert policy.denial_monitor.writable_roots == (request.result_root, leaf)
                assert leaf.parent.parent == scratch_pool
            finally:
                guard.close()
            checks = _expected_checks(mixed)
            if case == "missing-check":
                del checks["focused"]
            if case == "missing-report":
                del checks["regression"]["report"]
            if case == "invalid-exit":
                checks["focused"]["exit"] = False
            assignment = dict(path=str(leaf), slot=1 if case == "wrong-slot" else 0, slots=16)
            output = json.dumps(dict(head="0" * 40 if case == "wrong-head" else head, scratch=assignment, checks=checks))
            if case == "legacy-lines":
                output = "Review runtime check regression exit=0\nReview runtime check focused exit=0\n"
            code = {"pass": 0, "mismatch": 0, "legacy-lines": 0, "protocol": 3, "release": 1}.get(case, 4)
            outcome = InvocationOutcome.FAILED if code else InvocationOutcome.SUCCEEDED
            return SupervisedInvocationResult(
                request.invocation_id,
                outcome,
                WriterState.DIRECT_PROCESS_STOPPED,
                code,
                output,
                "diagnostic",
                policy_installations=(policy,),
                started=True,
                completed=True,
                direct_process_complete=True,
                stdout_complete=True,
                stderr_complete=True,
                stdout_truncated=case == "truncated",
                policy_violation=case == "denied",
                denial_observation_complete=case != "monitor",
            )

    receipt = workspace.parent / RESULTS
    collector = get_trace_collector()
    start = collector.get_snapshot().sequence_high_watermark
    accepted = case in {"pass", "ordinary", "strong"}
    with bind_review_test_workspace("example/project", tier):
        if accepted:
            prepare_supervised_review(binding, provider, "codex", ObservedExit, retained=False)
            assert json.loads(receipt.read_text()) == dict(head=head, invocation="review-runtime", tier=tier, slot=0, slots=16, exit=3 if mixed else 0, launcher_exit=4 if mixed else 0, checks=_expected_checks(mixed), stderr="diagnostic")
            prepare_supervised_review(binding, provider, "codex", ObservedExit, retained=True)
            with pytest.raises(WorkspacePreparationError, match="its own"):
                prepare_supervised_review(replace(binding, invocation_id="different"), provider, "codex", ObservedExit, retained=True)
            with bind_review_test_workspace("example/project", "ordinary" if tier == "strong" else "strong"), pytest.raises(WorkspacePreparationError, match="its own"):
                prepare_supervised_review(binding, provider, "codex", ObservedExit, retained=True)
        else:
            with pytest.raises(WorkspacePreparationError, match="Supervised review runtime unavailable"):
                prepare_supervised_review(binding, provider, "codex", ObservedExit, retained=False)
            assert not receipt.exists()
    events = [event for event in collector.get_snapshot().events if event.sequence > start and event.stage_id == "local.review-test-preparation" and event.facts.get("supervised_scratch")]
    assert [(event.outcome, event.facts["tier"]) for event in events] == [((Outcome.COMPLETED if accepted else Outcome.FAILED).value, tier)]
    retained = case in {"release", "monitor"}
    assert [p.name for p in scratch_pool.iterdir()] == ([".ac-r00"] if retained else [])
    assert (workspace.parent / "suite").exists() is retained
    assert binding.ownership.session_released is not retained
