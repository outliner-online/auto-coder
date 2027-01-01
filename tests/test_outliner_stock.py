"""Exercise the real Git inventory and image reset with disposable fixture data."""

import asyncio
import hashlib
import json
import shutil
import subprocess
from contextlib import asynccontextmanager, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path

import pytest
from scripts import prepare_outliner_stock as producer
from scripts.outliner_stock.prepare_tests import prepare

from auto_coder.opensandbox_broker_payload import tree_entries, verify_dependency_inventory
from auto_coder.opensandbox_dependency_stock import dependency_stock_policy, prepared_stock_image

pytestmark = pytest.mark.usefixtures("_use_real_commands")
RUNTIME = "fixture/runtime@sha256:" + "1" * 64
IMAGE = "fixture/stock@sha256:" + "2" * 64
PROJECTS = ("", "server/", "client/", "functions/", "scripts/", "scripts/tests/")
REPO = "outliner-online/outliner"


def fixture_revision(repo, parent=None):
    git = ["git", "-C", str(repo)]
    subprocess.run([*git, "add", "--all"], check=True)
    tree = subprocess.check_output([*git, "write-tree"], text=True).strip()
    identity = "Fixture <fixture@example.invalid> 1730000000 +0000"
    ancestry = f"parent {parent}\n" if parent else ""
    commit = f"tree {tree}\n{ancestry}author {identity}\ncommitter {identity}\n\nfixture\n"
    return subprocess.check_output([*git, "hash-object", "-t", "commit", "-w", "--stdin"], input=commit, text=True).strip()


@pytest.fixture
def product(tmp_path):
    repo = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    inputs = {prefix + file: b"{}" for prefix in (*PROJECTS, "shared/") for file in ("package.json", "package-lock.json")}
    inputs.update({".firebase-tools-version": b"15.22.1\n", "client/.npmrc": b"", "dprint.json": b"{}", "functions/dprint.json": b"{}", "client/patches/module+1.0.0.patch": b"patch"})
    for name, data in {**inputs, "scripts/test.sh": b"fixture", "tests/case.py": b"initial", "tests/repair.py": b"repair", "server/.env": b"excluded", "client/src/main.ts": b"source"}.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return repo, fixture_revision(repo), inputs


def test_clean_context_and_independent_verification(product, tmp_path, monkeypatch):
    repo, revision, inputs = product
    (repo / "client/.npmrc").write_text("ignored working copy")
    output = tmp_path / "context"
    key = producer.export_context(repo, revision, RUNTIME, "x86_64", output)
    assert {p.relative_to(output).as_posix() for p in output.rglob("*") if p.is_file()} == {"Dockerfile", "prepare-tests", "dependency-stock.json", *("inputs/" + name for name in inputs)}
    metadata = json.loads((output / "dependency-stock.json").read_bytes())
    assert metadata == {
        "repository": REPO,
        "runtime_image": RUNTIME,
        "architecture": "x86_64",
        "context_digest": key.context_digest,
        "manifests": {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()},
    }
    assert (output / "inputs/client/.npmrc").read_bytes() == b""
    verify_dependency_inventory(repo, tree_entries(repo, revision), dependency_stock_policy(REPO), metadata["manifests"])
    recipe = (output / "Dockerfile").read_text()
    assert recipe.count(f"FROM {RUNTIME}") == 2
    assert "npm ci --ignore-scripts --include=dev --include=optional" in recipe
    assert "node client/node_modules/playwright/cli.js install chromium" in recipe
    assert "firebase setup:emulators:firestore; firebase setup:emulators:storage" in recipe
    for probe in ("dotenvx --version", "paraglide-js --version", "tsc --version", "@types/node/index.d.ts", "@playwright/test/index.d.ts", "vitest/dist/index.d.ts", "dprint output-resolved-config", "patch-package --error-on-fail", "chromium.launch({headless:true})"):
        assert probe in recipe
    assert "tar -cf /tmp/payload/dependencies.tar node_modules client/node_modules server/node_modules functions/node_modules scripts/node_modules scripts/tests/node_modules" in recipe
    assert (output / "prepare-tests").read_bytes() == (producer.RECIPE / "prepare_tests.py").read_bytes()
    with pytest.raises(FileExistsError):
        producer.export_context(repo, revision, RUNTIME, "x86_64", output)

    (repo / "client/.npmrc").write_bytes(b"")
    (repo / "client/src/main.ts").write_text("another assignment")
    new_revision = fixture_revision(repo)
    assert new_revision != revision
    assert producer.export_context(repo, new_revision, RUNTIME, "x86_64", tmp_path / "same") == key
    recipe_copy = shutil.copytree(producer.RECIPE, tmp_path / "recipe")
    monkeypatch.setattr(producer, "RECIPE", recipe_copy)
    (recipe_copy / "prepare_tests.py").write_text("# different reset")
    changed = producer.export_context(repo, revision, RUNTIME, "x86_64", tmp_path / "different")
    assert changed.context_digest != key.context_digest
    assert prepared_stock_image(changed, {key: IMAGE}) is None


@pytest.mark.parametrize("name", ["client/package-lock.json", ".firebase-tools-version", "client/.npmrc", "client/patches/module+1.0.0.patch", "dprint.json", "server/patches/new.patch", "another/package.json"])
def test_rejects_stale_inventory(product, tmp_path, name):
    repo, revision, _ = product
    key = producer.export_context(repo, revision, RUNTIME, "x86_64", tmp_path / "stock")
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("changed")
    with pytest.raises(RuntimeError, match="does not match|do not match"):
        verify_dependency_inventory(repo, tree_entries(repo, fixture_revision(repo)), dependency_stock_policy(REPO), dict(key.manifests))


@pytest.mark.parametrize("name", ["client/.npmrc", "server/package-lock.json", "node_modules/tracked", "client/patches/alias.patch"])
def test_no_partial_context_for_unreviewed_input(product, tmp_path, name):
    repo, _, _ = product
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if name.endswith(".patch"):
        path.symlink_to("../../server/.env")
    elif name.endswith(".json"):
        path.unlink()
    else:
        path.write_text("not a stock input")
    output = tmp_path / "stock"
    with pytest.raises((RuntimeError, ValueError), match="Unreviewed|Missing stock|Unsupported pinned"):
        producer.export_context(repo, fixture_revision(repo), RUNTIME, "x86_64", output)
    assert not output.exists()


def test_private_reset_resists_symlink_redirection(tmp_path, monkeypatch):
    stock = tmp_path / "payload"
    archive = tmp_path / "dependencies.tar"
    for prefix in PROJECTS:
        modules = stock / prefix / "node_modules"
        modules.mkdir(parents=True)
        (modules / "tool").write_text(prefix + "clean")
        (modules / "cli").symlink_to("tool")
    subprocess.run(["tar", "-cf", archive, "."], cwd=stock, check=True)

    first, second = tmp_path / "one", tmp_path / "two"
    for job in (first, second):
        for prefix in (*PROJECTS, "shared/"):
            (job / prefix).mkdir(parents=True, exist_ok=True)
        monkeypatch.chdir(job)
        prepare(archive)
        assert (job / "shared/node_modules").readlink() == Path("../client/node_modules")
        assert (job / "shared/node_modules/cli").read_text() == "client/clean"
    monkeypatch.chdir(first)
    for prefix in PROJECTS:
        (first / prefix / "node_modules/tool").write_text("dirty")
        assert (second / prefix / "node_modules/tool").read_text() == prefix + "clean"
    (first / "client/node_modules/link").symlink_to(second)
    (first / "shared/node_modules").unlink()
    (first / "shared/node_modules").symlink_to(second / "node_modules")
    (first / "unrelated").write_text("preserved")
    prepare(archive)
    assert (first / "unrelated").read_text() == "preserved"
    assert not (first / "client/node_modules/link").exists()
    assert (first / "shared/node_modules/cli").read_text() == "client/clean"
    for prefix in PROJECTS:
        assert (first / prefix / "node_modules/tool").read_text() == prefix + "clean"
        assert (second / prefix / "node_modules/tool").read_text() == prefix + "clean"

    (first / "scripts/tests").rename(first / "original")
    (first / "scripts/tests").symlink_to(second / "scripts/tests")
    (second / "scripts/tests/node_modules/marker").touch()
    with pytest.raises(NotADirectoryError):
        prepare(archive)
    assert (second / "scripts/tests/node_modules/marker").is_file()


@pytest.mark.parametrize("case", ["initial", "new-lock", "successor", "stale-lock", "added", "removed", "parent", "tree", "architecture", "repository", "runtime_image", "context_digest", "materialized"])
def test_ordinary_implementation_preflight_checks_prepared_stock(product, tmp_path, monkeypatch, case):
    """Run the broker's actual prepare-stock arguments through the isolated payload on a shallow pack."""
    from types import SimpleNamespace

    from auto_coder import opensandbox_broker_payload as payload
    from auto_coder.opensandbox_broker import Broker, ExecutionProgress, FixtureRequest, Lease, LeaseJournal, ProtectedHarnessChanged, Settings
    from auto_coder.opensandbox_broker_transport import BrokerError
    from auto_coder.opensandbox_issue import _source_pack
    from auto_coder.opensandbox_session_binding import RepairSource, SessionPublication
    from tests.test_opensandbox_broker import resource_profile

    repo, original, _ = product
    context = tmp_path / "context"
    key = producer.export_context(repo, original, RUNTIME, "x86_64", context)
    metadata = json.loads((context / "dependency-stock.json").read_bytes())
    if case in {"runtime_image", "context_digest", "repository"}:
        metadata[case] += "0"
    revision = original
    repair = None
    if case in {"successor", "stale-lock", "parent", "tree", "added", "removed"}:
        (repo / "client/src/main.ts").write_text("formatted")
        if case == "stale-lock":
            (repo / "client/package-lock.json").write_text("changed")
        elif case == "added":
            (repo / "server/npm-shrinkwrap.json").write_text("{}")
        elif case == "removed":
            (repo / "client/.npmrc").unlink()
        revision = fixture_revision(repo, parent=original)
        tree = subprocess.check_output(["git", "rev-parse", f"{revision}^{{tree}}"], cwd=repo, text=True).strip()
        publication = SessionPublication(REPO, 51, "c" * 64, "11111111-1111-4111-8111-111111111111", "b" * 40, 72, "issue-51-attempt-0", "e" * 40 if case == "parent" else original)
        repair = RepairSource(publication, revision, "f" * 40 if case == "tree" else tree)
    subprocess.run(["git", "update-ref", "HEAD", revision], cwd=repo, check=True)
    settings = Settings(
        tmp_path / "socket",
        1001,
        1001,
        tmp_path,
        "offline",
        tmp_path / "unused",
        IMAGE,
        REPO,
        51,
        original if not repair else repair.publication.source,
        tmp_path / "unused",
        tmp_path,
        "fixture",
        "tests/case.py",
        40000,
        60000,
        180,
        resource_profile(tmp_path, monkeypatch),
        test_script="scripts/test.sh",
        image_test_setup=True,
        retain_codex_session=bool(repair),
        repair_test_case="tests/repair.py" if repair else "",
        stock_runtime_image=RUNTIME,
        stock_context_digest=key.context_digest,
        controller_version="codex-cli 1.2.3",
    )
    broker = Broker(settings, None, None, LeaseJournal(tmp_path / "journal.sqlite", "fixture", settings.resources))
    sibling = tmp_path / "sibling"
    sibling.mkdir()
    checkout = sibling / "checkout"
    calls = []

    if case == "new-lock":

        async def offline_auth(*args):
            pass

        @asynccontextmanager
        async def offline_relay(port):
            yield "offline"

        async def add_lock(*args, turn_factory):
            (checkout / "client/src/package-lock.json").write_text("{}")
            return "ACTION_SUMMARY: Added client/src/package-lock.json."

        monkeypatch.setattr("auto_coder.opensandbox_broker.require_executor_auth", offline_auth)
        monkeypatch.setattr("auto_coder.opensandbox_broker.executor_relay", offline_relay)
        broker.turn_runner = add_lock

    class Ready(Exception):
        pass

    class Executor:
        async def command(self, argv, *, uid=1000, **kwargs):
            if argv[-1] == "--version":
                return settings.controller_version
            if argv[-1] == "--help":
                return "--listen <URL>\n--ws-auth <MODE>\n--ws-token-sha256 <HASH>"
            mode = argv[-4]
            assert argv[-2] == revision
            calls.append(mode)
            if mode == "resources":
                assert uid == 0
                return "[200000,100000,6442450944,0,0]"
            if mode == "dependency-stock":
                assert uid == 0
                return json.dumps({"architecture": "arm64" if case == "architecture" else "x86_64", "attestation": metadata})
            if mode == "codex-distribution":
                return json.dumps("/opt/full-package/bin/codex")
            assert mode in {"verify-instance", "init", "image-test-setup", "executor-home"}
            return ""

        async def upload_source(self, path, pack):
            (sibling / Path(path).name).write_bytes(pack.read())

        async def snapshot(self, argv, feed, *, uid):
            mode = argv[-4]
            calls.append(mode)
            assert (mode, uid) in {("prepare-stock", 1000), ("collect", 0)}
            assert argv[-2] == revision
            with redirect_stdout(StringIO()) as stream:
                if mode == "prepare-stock":
                    with monkeypatch.context() as isolated:
                        isolated.setattr(payload, "_verify_mounts", lambda: None)
                        isolated.setattr(payload.os, "geteuid", lambda: 1000)
                        isolated.setattr(payload.sys, "argv", ["payload", mode, str(sibling), revision, argv[-1]])
                        payload.main()
                else:
                    payload._emit_snapshot(payload._snapshot(checkout, revision, frozenset(), set(), set()))
            wire = stream.getvalue()
            if case == "materialized":
                wire = wire.replace(metadata["manifests"]["client/package-lock.json"], "0" * 64)
            feed(wire)

        async def start_background(self, argv, **kwargs):
            assert argv[:6] == ["/usr/bin/env", "-i", "PATH=/usr/local/bin:/usr/bin:/bin", "npm_config_offline=true", "PLAYWRIGHT_BROWSERS_PATH=/opt/auto-coder/browsers", "FIREBASE_EMULATORS_PATH=/opt/auto-coder/emulators"]
            if case == "new-lock":
                return "offline"
            raise Ready("prepared")

    with (tmp_path / "pack").open("w+b") as pack:
        size = _source_pack(SimpleNamespace(work_branch="main", source_commit=revision), repo, pack, detached=True)
        job = FixtureRequest("d" * 64, "22222222-2222-4222-8222-222222222222", "fixture", size, repair)
        lease = Lease("fixture", 0, "offline", "original" if repair else "")
        expected = ["verify-instance"] if repair else []
        expected += ["init", "dependency-stock"]
        if case in {"repository", "architecture", "runtime_image", "context_digest"}:
            failure, reason = BrokerError, "dependency or runtime identity changed"
        else:
            expected.append("prepare-stock")
            if case in {"parent", "tree"}:
                failure, reason = RuntimeError, "contradicts the native successor"
            elif case in {"added", "removed", "stale-lock"}:
                failure, reason = RuntimeError, "Pinned dependency (bytes|inventory)"
            elif case == "materialized":
                failure, reason = BrokerError, "Materialized dependency inputs"
            else:
                failure, reason = Ready, "prepared"
                expected.extend(["codex-distribution", "image-test-setup", "collect", "executor-home"])
        if case == "new-lock":
            failure, reason = ProtectedHarnessChanged, "changed the configured test harness"
            expected.append("collect")
        with pytest.raises(failure, match=reason) as exc:
            asyncio.run(broker._implement(Executor(), 40000, job, lease, BytesIO(), pack, ExecutionProgress()))
    assert calls == ["resources", *expected, "resources"]
    if case == "new-lock":
        assert exc.value.paths == ["client/src/package-lock.json"]
    elif case in {"initial", "successor", "materialized"}:
        assert (checkout / "client/src/main.ts").read_text() == ("formatted" if repair else "source")
    else:
        assert not (checkout / "client/src/main.ts").exists()
