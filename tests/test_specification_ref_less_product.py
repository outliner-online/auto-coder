"""Exercise the runtime producer's unborn object cache through private preparation."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from auto_coder import specification_candidate_assessment as candidate
from auto_coder.specification_merge_runtime import _object_checkout
from auto_coder.specification_product_source import ProductSourceUnavailable
from auto_coder.specification_repository import ResolvedRepositoryIdentity
from auto_coder.utils import CommandExecutor
from auto_coder.worktree_utils import isolated_local_llm_worktree
from tests.test_specification_candidate_assessment import subject  # noqa: F401
from tests.test_specification_candidate_assessment import CONTENT, DOC, HEAD, SRC, git, response
from tests.test_specification_partial_clone import partial  # noqa: F401

pytestmark = pytest.mark.usefixtures("_use_real_commands")


def seed_commit_trees(canonical, cache, pinned):
    """Populate only native commit/tree objects without ref or remote mutations."""
    objects = {pinned, git(canonical, "rev-parse", pinned + "^{tree}")}
    objects.update(git(canonical, "ls-tree", "-rd", "--format=%(objectname)", pinned).splitlines())
    pack = subprocess.run(["git", "pack-objects", "--stdout"], cwd=canonical, input=("\n".join(sorted(objects)) + "\n").encode(), capture_output=True, check=True).stdout
    subprocess.run(["git", "index-pack", "--stdin"], cwd=cache, input=pack, capture_output=True, check=True)


@pytest.fixture
def ref_less(partial, monkeypatch):
    args, canonical, blob = partial
    runtime = args["source_checkout"].parent / 'runtime space "quoted"'
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(runtime))
    cache = _object_checkout(ResolvedRepositoryIdentity("example/product", 73186, "main"))
    assert git(cache, "for-each-ref") == ""
    assert not (cache / ".git" / "index").exists()
    initial = source_state(cache)
    # Seed only the pinned commit/trees, exactly without refs or FETCH_HEAD.
    # The repository itself is initialized by the real runtime cache producer.
    seed_commit_trees(canonical, cache, args["source_revision"])
    assert source_state(cache) == initial
    assert git(cache, "for-each-ref") == ""
    assert not (cache / ".git" / "FETCH_HEAD").exists()
    assert not (cache / ".git" / "objects" / "info" / "alternates").exists()
    no_lazy = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    assert subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=cache, env=no_lazy, capture_output=True).returncode != 0
    assert subprocess.run(["git", "cat-file", "-e", args["source_revision"] + "^{commit}"], cwd=cache, env=no_lazy, capture_output=True).returncode == 0
    assert subprocess.run(["git", "cat-file", "-e", blob], cwd=cache, env=no_lazy, capture_output=True).returncode != 0
    return {**args, "source_checkout": cache}, canonical, blob


def source_state(cache):
    return ((cache / ".git" / "HEAD").read_bytes(), (cache / ".git" / "config").read_bytes(), git(cache, "for-each-ref"), tuple(path.name for path in cache.iterdir()), (cache / ".git" / "index").read_bytes() if (cache / ".git" / "index").exists() else None)


@pytest.mark.parametrize("partial", [0, 3288], indirect=True, ids=["nine-blobs", "3297-blobs"])
@pytest.mark.parametrize("operation", ["draft", "review", "repair"])
def test_ref_less_runtime_cache_reaches_exact_private_tree(ref_less, monkeypatch, record_property, operation):
    args, canonical, blob = ref_less
    cache = args["source_checkout"]
    pinned = args["source_revision"]
    tree = git(canonical, "rev-parse", pinned + "^{tree}")
    missing = subprocess.check_output(["git", "rev-list", "--objects", "--no-object-names", "--missing=print", tree], cwd=cache, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    missing_count = sum(line.startswith(b"?") for line in missing.splitlines())
    assert missing_count in (9, 3297)
    before = source_state(cache)
    trace = cache.parent / "ref-less-trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    calls = []

    def run(prompt):
        preflight = Path(CommandExecutor.run_command(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
        assert preflight != cache
        assert (preflight / ".git" / "objects" / "info" / "alternates").is_file()
        assert git(preflight, "rev-parse", "HEAD") == pinned
        with isolated_local_llm_worktree(preflight, is_noedit=True) as private_path:
            private = Path(private_path)
            assert private != preflight and private != cache
            assert git(private, "rev-parse", "HEAD") == pinned
            assert git(private, "write-tree") == tree
            assert git(private, "show", "HEAD:retry.py") == SRC.strip()
            assert (private / "retry.py").read_text() == SRC
            assert git(private, "diff", "--cached", "--binary", "--full-index") == ""
            assert git(private, "diff", "--binary", "--full-index") == ""
            assert git(private, "status", "--porcelain") == ""
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        assert data["operation"] == operation and data["source_revision"] == pinned
        calls.append(operation)
        return response("ready") if operation == "review" else response("written", documents={"42": CONTENT})

    options = dict(operation=operation, candidate_head=None if operation == "draft" else HEAD, documents={} if operation == "draft" else {42: DOC if operation == "review" else DOC.replace("at most three", "at most two")}, prompt_runner=run)
    result = candidate.evaluate_candidate(**options, **args)
    assert result.status == ("ready" if operation == "review" else "written")
    first = trace.read_text()
    assert first.count("fetch --no-tags --no-write-fetch-head ") == 1
    if missing_count > 512:
        assert "--depth=1" in first
        assert "index-pack --threads=1 --stdin" in first
    else:
        assert "--depth=1" not in first
    assert git(cache, "cat-file", "blob", blob) == SRC.strip()
    inventory = subprocess.check_output(["git", "rev-list", "--objects", "--no-object-names", "--missing=print", tree], cwd=cache, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    assert not any(line.startswith(b"?") for line in inventory.splitlines())
    # Record the native constructor behavior; environments differ on whether
    # an empty advertised ref set still establishes shared-clone alternates.
    legacy = cache.parent / "legacy-shared"
    git(cache.parent, "clone", "--shared", "--no-checkout", str(cache), str(legacy))
    legacy_reads_pin = subprocess.run(["git", "rev-parse", "--verify", pinned + "^{commit}"], cwd=legacy, capture_output=True).returncode == 0
    record_property("legacy_clone_reads_ref_less_pin", legacy_reads_pin)
    print(f"Native {git(cache, '--version')}: old shared clone reads ref-less pin={legacy_reads_pin}")
    trace.write_text("")
    offline = cache.parent / "offline-canonical"
    canonical.rename(offline)
    try:
        assert candidate.evaluate_candidate(**options, **args).status == result.status
    finally:
        offline.rename(canonical)
    assert calls == [operation, operation] and "fetch " not in trace.read_text()
    assert source_state(cache) == before
    assert not (cache / ".git" / "FETCH_HEAD").exists()
    assert not (cache / ".git" / "shallow").exists()
    assert not (cache / ".git" / "objects" / "info" / "alternates").exists()


@pytest.mark.parametrize("partial", [0, 3288], indirect=True, ids=["nine-blobs", "3297-blobs"])
@pytest.mark.parametrize("operation", ["draft", "review", "repair"])
def test_ref_less_unavailable_source_refuses_before_backend(ref_less, operation):
    args, canonical, _ = ref_less
    cache = args["source_checkout"]
    before = source_state(cache)
    canonical.rename(cache.parent / "unavailable")
    with pytest.raises(ProductSourceUnavailable, match="Product source unavailable at " + args["source_revision"]):
        candidate.evaluate_candidate(operation=operation, candidate_head=None if operation == "draft" else HEAD, documents={} if operation == "draft" else {42: DOC}, prompt_runner=lambda _: pytest.fail("partial ref-less source reached backend"), **args)
    assert source_state(cache) == before
    assert not (cache / ".git" / "FETCH_HEAD").exists()
    assert not (cache / ".git" / "shallow").exists()


def test_ref_less_service_defers_without_publication_and_recovers_same_attempt(tmp_path, monkeypatch):
    from tests.test_specification_candidates import ATTEMPT, CONTENT, PAIR, PRODUCT, Scenario

    env = Scenario(tmp_path)
    env.confirm()
    canonical = env.product_root
    git(canonical, "config", "uploadpack.allowFilter", "true")
    monkeypatch.setenv("AUTO_CODER_RUNTIME_ROOT", str(tmp_path / "runtime"))
    cache = _object_checkout(PAIR.implementation)
    seed_commit_trees(canonical, cache, env.source)
    env.service.product_checkout = cache
    before = source_state(cache)
    publication = (env.planning.creations, env.planning.cas_writes, list(env.planning.reviewer.history), git(env.spec_root, "show-ref"))
    real_run = subprocess.run
    available = [False]

    def transport(command, **kwargs):
        if "fetch" in command and f"https://github.com/{PRODUCT}.git" in command:
            target = canonical if available[0] else tmp_path / "unavailable"
            command = [target.as_uri() if arg == f"https://github.com/{PRODUCT}.git" else arg for arg in command]
        return real_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", transport)
    for _ in range(2):
        result = env.service.author((17,), ATTEMPT)
        assert result.status == "deferred" and "Product source unavailable at " + env.source in result.detail
        assert not env.prompts
        assert source_state(cache) == before
        assert publication == (env.planning.creations, env.planning.cas_writes, list(env.planning.reviewer.history), git(env.spec_root, "show-ref"))
    available[0] = True
    env.expect("draft", "written", documents={"17": CONTENT})
    recovered = env.service.author((17,), ATTEMPT)
    assert recovered.status == "submitted" and recovered.binding.publication_attempt == ATTEMPT
    assert len(env.prompts) == 1 and env.planning.creations == 1
    assert source_state(cache) == before
    assert not (cache / ".git" / "FETCH_HEAD").exists()
