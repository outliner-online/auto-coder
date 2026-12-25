"""Exercise the private local checkout used before review provider submission."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from auto_coder.execution_trace import Outcome, get_trace_collector
from auto_coder.review_test_workspace import _INSTALL_ARGS, _npm_install_environment, _runtime, bind_review_test_workspace, clear_idle_review_test_slots
from auto_coder.worktree_utils import LocalWorkspaceOwnership, WorkspacePreparationError, isolated_local_llm_worktree

REPOSITORY = "outliner-online/outliner"


def git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def test_real_npm_loads_isolated_review_install_configuration(tmp_path, monkeypatch, _use_real_commands):
    staging = tmp_path / "staging"
    staging.mkdir()
    ambient = tmp_path / "ambient.npmrc"
    ambient.write_text("registry=https://example.invalid/\n")
    monkeypatch.setenv("NPM_CONFIG_USERCONFIG", str(ambient))
    monkeypatch.setenv("NPM_CONFIG_GLOBALCONFIG", str(ambient))
    monkeypatch.setenv("NPM_CONFIG_IGNORE_SCRIPTS", "false")
    monkeypatch.setenv("NPM_TOKEN", "ambient-token")
    (staging / "package.json").write_text('{"name":"config-fixture","version":"1.0.0"}')

    node, npm, _ = _runtime(staging, staging)
    environment = _npm_install_environment(staging)
    config = subprocess.run(
        [str(node), str(npm), "config", "list", "--json", "--offline", *_INSTALL_ARGS[1:]],
        cwd=staging,
        env=environment,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert config.returncode == 0, config.stderr
    values = json.loads(config.stdout)
    user, system = (Path(values[key]) for key in ("userconfig", "globalconfig"))
    assert user != system
    assert user.parent == system.parent == staging
    assert user.read_bytes() == system.read_bytes() == b""
    assert values["registry"] == "https://registry.npmjs.org/"
    assert values["ignore-scripts"] is True
    assert values["offline"] is True
    assert "NPM_TOKEN" not in environment


@pytest.fixture
def repository(tmp_path, monkeypatch, _use_real_commands):
    clear_idle_review_test_slots()
    root = tmp_path / "source"
    root.mkdir()
    git(root, "init", "-q")
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Review test")
    (root / "server").mkdir()
    (root / "server/package.json").write_text('{"name":"fixture"}')
    (root / "server/package-lock.json").write_text('{"packages":{"":{}}}')
    (root / "shared").mkdir()
    (root / "shared/source.ts").write_text("export {};")
    (root / ".gitignore").write_text("node_modules/\ngenerated/\n")
    (root / "source.txt").write_text("original")
    git(root, "add", ".")
    git(root, "commit", "-qm", "initial snapshot")

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    # The fixed hook's process is real. This fixture provides a deterministic
    # installer instead of contacting the public package registry in unit tests.
    (runtime / "node").symlink_to(shutil.which("node") or "/usr/bin/node")
    npm = runtime / "npm"
    log = tmp_path / "installs"
    fail = tmp_path / "fail"
    npm.write_text(f"""
const fs = require('node:fs');
if (process.env.GITHUB_TOKEN || process.env.GOOGLE_APPLICATION_CREDENTIALS ||
    !process.argv.includes('--ignore-scripts')) process.exit(99);
fs.appendFileSync({str(log)!r}, 'install\\n');
fs.mkdirSync('node_modules/.bin', {{recursive:true}});
if (fs.existsSync({str(fail)!r})) process.exit(17);
fs.mkdirSync('node_modules/ts-node');
fs.writeFileSync('node_modules/ts-node/esm.mjs', 'fixture');
fs.writeFileSync('node_modules/.bin/mocha', 'fixture', {{mode:0o755}});
""")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{runtime}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GITHUB_TOKEN", "sentinel")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "sentinel")
    yield root, npm, log, fail
    clear_idle_review_test_slots()


@pytest.mark.parametrize("tier", ["ordinary", "strong"])
def test_review_entry_reuses_sealed_dependencies_on_a_new_exact_head(repository, tier):
    root, _, installs, _ = repository
    collector = get_trace_collector()
    start = collector.get_snapshot().sequence_high_watermark
    with bind_review_test_workspace(REPOSITORY, tier):
        with isolated_local_llm_worktree(root, is_noedit=False) as private:
            workspace = Path(private)
            assert git(workspace, "rev-parse", "HEAD") == git(root, "rev-parse", "HEAD")
            dependency = workspace / "server/node_modules/.bin/mocha"
            inode = dependency.stat().st_ino
            assert dependency.read_text() == "fixture"
            assert (workspace / "shared/node_modules").resolve() == dependency.parents[1]
            (workspace / "source.txt").write_text("experiment")
            (workspace / "generated").mkdir()
            (workspace / "generated/test-data").write_text("discard")
        assert (root / "source.txt").read_text() == "experiment"
        (root / "source.txt").write_text("new exact head")
        git(root, "add", "source.txt")
        git(root, "commit", "-qm", "source only")
        with isolated_local_llm_worktree(root, is_noedit=False) as private:
            assert Path(private) == workspace
            assert git(workspace, "rev-parse", "HEAD") == git(root, "rev-parse", "HEAD")
            assert (workspace / "source.txt").read_text() == "new exact head"
            assert not (workspace / "generated").exists()
            assert dependency.stat().st_ino == inode
            assert (workspace / "shared/node_modules").resolve() == dependency.parents[1]
    assert installs.read_text() == "install\n"
    events = [event for event in collector.get_snapshot().events if event.sequence > start and event.stage_id == "local.review-test-preparation"]
    assert [(event.outcome, event.facts["reused"]) for event in events] == [(Outcome.COMPLETED.value, False), (Outcome.COMPLETED.value, True)]


def test_review_entry_uses_distinct_slots_until_all_owners_release(repository):
    root, _, installs, _ = repository
    ownership = LocalWorkspaceOwnership()
    ownership.retain_session()
    with bind_review_test_workspace(REPOSITORY, "ordinary"):
        with isolated_local_llm_worktree(root, ownership=ownership) as first:
            with isolated_local_llm_worktree(root) as concurrent, bind_review_test_workspace(REPOSITORY, "strong"):
                with isolated_local_llm_worktree(root) as strong:
                    assert len({first, concurrent, strong}) == 3
        assert Path(first).is_dir()
        ownership.release_execution()
        assert Path(first).is_dir()
        ownership.release_session()
        assert not Path(first).exists()
    assert installs.read_text() == "install\n" * 3


def test_review_entry_reprepares_and_discards_failed_and_contaminated_runtime(repository):
    root, npm, installs, fail = repository
    collector = get_trace_collector()
    start = collector.get_snapshot().sequence_high_watermark
    with bind_review_test_workspace(REPOSITORY, "strong"):
        with isolated_local_llm_worktree(root):
            pass
        (root / "server/package-lock.json").write_text('{"packages":{"":{}},"changed":true}')
        git(root, "add", ".")
        git(root, "commit", "-qm", "dependency change")
        with isolated_local_llm_worktree(root):
            assert installs.read_text() == "install\n" * 2
        npm.write_text(npm.read_text() + "\n// changed runtime")
        with isolated_local_llm_worktree(root) as private:
            assert installs.read_text() == "install\n" * 3
            (Path(private) / "server/node_modules/ts-node/esm.mjs").write_text("untrusted result")
        fail.touch()
        with pytest.raises(WorkspacePreparationError, match="Review test workspace preparation failed: npm ci exit=17"):
            with isolated_local_llm_worktree(root):
                pytest.fail("provider reached after failed preparation")
        fail.unlink()
        with isolated_local_llm_worktree(root) as private:
            assert (Path(private) / "server/node_modules/ts-node/esm.mjs").read_text() == "fixture"
    assert installs.read_text() == "install\n" * 5
    events = [event for event in collector.get_snapshot().events if event.sequence > start and event.stage_id == "local.review-test-preparation"]
    assert [event.outcome for event in events] == [Outcome.COMPLETED.value, Outcome.COMPLETED.value, Outcome.COMPLETED.value, Outcome.FAILED.value, Outcome.COMPLETED.value]
    assert all(event.facts["tier"] == "strong" and event.facts["duration_seconds"] > 0 for event in events)
    assert events[3].facts["reason"].startswith("npm ci exit=17")


def test_readonly_and_other_repositories_do_not_acquire_runtime(repository):
    root, _, installs, _ = repository
    with bind_review_test_workspace(REPOSITORY, "ordinary", editable=False), isolated_local_llm_worktree(root) as private:
        assert not (Path(private) / "server/node_modules").exists()
    with bind_review_test_workspace("owner/other", "strong"), isolated_local_llm_worktree(root) as private:
        assert not (Path(private) / "server/node_modules").exists()
    assert not installs.exists()


def test_review_entry_rejects_shared_directory_outside_checkout(repository):
    root, _, installs, _ = repository
    external = root.parent / "external"
    external.mkdir()
    git(root, "rm", "-r", "shared")
    (root / "shared").symlink_to(external, target_is_directory=True)
    git(root, "add", "shared")
    git(root, "commit", "-qm", "unsafe shared link")
    with bind_review_test_workspace(REPOSITORY, "ordinary"):
        with pytest.raises(WorkspacePreparationError, match="shared workspace layout does not permit isolated preparation"):
            with isolated_local_llm_worktree(root):
                pytest.fail("provider reached with an external shared directory")
    assert list(external.iterdir()) == []
    assert not installs.exists()
