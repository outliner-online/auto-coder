"""Native partial-clone regressions through candidate and private-launch preparation."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_coder import specification_candidate_assessment as candidate
from auto_coder.github_controller_auth import ControllerCredential
from auto_coder.specification_product_source import ProductSourceUnavailable
from auto_coder.util.gh_cache import GitHubClient
from auto_coder.utils import CommandExecutor
from auto_coder.worktree_utils import isolated_local_llm_worktree
from tests.test_specification_candidate_assessment import subject  # noqa: F401
from tests.test_specification_candidate_assessment import CONTENT, DOC, HEAD, SRC, git, response

pytestmark = pytest.mark.usefixtures("_use_real_commands")


@pytest.fixture
def partial(subject, tmp_path_factory, monkeypatch, request):
    canonical = subject["source_checkout"]
    (canonical / "retry.py").write_text(SRC)
    for number in range(8 + getattr(request, "param", 0)):
        (canonical / f"z-extra-{number}").write_text(f"pinned content {number}\n")
    git(canonical, "add", ".")
    git(canonical, "commit", "-qm", "Pinned tree larger than the source preview")
    subject["source_revision"] = git(canonical, "rev-parse", "HEAD")
    (canonical / "retry.py").write_text(SRC.replace("1", "99"))
    git(canonical, "commit", "-qam", "Later mutable source")
    git(canonical, "config", "uploadpack.allowFilter", "true")
    git(canonical, "config", "uploadpack.allowAnySHA1InWant", "true")
    root = tmp_path_factory.mktemp("partial-product")
    checkout = root / "clone"
    git(root, "clone", "--filter=blob:none", "--no-checkout", canonical.as_uri(), str(checkout))
    assert git(checkout, "config", "remote.origin.partialclonefilter") == "blob:none"
    git(checkout, "remote", "set-url", "origin", "https://github.com/example/product.git")
    real_run = subprocess.run
    token = "synthetic-product-read-grant"

    def credential(repository, permissions):
        assert repository == "example/product" and permissions == {"contents": "read"}
        return ControllerCredential(token, "app", repository=repository)

    client = GitHubClient(auth_provider=SimpleNamespace(credential_for=credential), repository="example/product")

    def transport(args, **kwargs):
        if "fetch" in args and "https://github.com/example/product.git" in args:
            assert "--config-env=http.https://github.com/example/product.git.extraHeader=AUTO_CODER_GIT_READ_HEADER" in args
            assert token not in " ".join(args)
            assert kwargs["env"]["GIT_NO_LAZY_FETCH"] == "1"
            args = [canonical.as_uri() if arg == "https://github.com/example/product.git" else arg for arg in args]
        return real_run(args, **kwargs)

    # Substitute only the HTTP transport with native file:// upload-pack; preparation
    # and all Git object reads, acquisition, checkout and patch capture remain real.
    monkeypatch.setattr(subprocess, "run", transport)
    sha = subject["source_revision"]
    blob = git(canonical, "rev-parse", sha + ":retry.py")
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    assert subprocess.run(["git", "cat-file", "-e", sha + "^{commit}"], cwd=checkout, env=env).returncode == 0
    assert subprocess.run(["git", "cat-file", "-e", blob], cwd=checkout, env=env, capture_output=True).returncode != 0
    return {**subject, "source_checkout": checkout, "product_client": client}, canonical, blob


@pytest.mark.parametrize("partial", [0, 3288], indirect=True, ids=["sparse", "cold-3297-blobs"])
@pytest.mark.parametrize("operation", ["draft", "review", "repair"])
def test_partial_clone_materializes_exact_tree_before_private_launch(partial, operation):
    args, canonical, blob = partial
    checkout = args["source_checkout"]
    expected_tree = git(canonical, "rev-parse", args["source_revision"] + "^{tree}")
    unpinned_blob = git(canonical, "rev-parse", "HEAD:retry.py")
    inventory = subprocess.check_output(["git", "rev-list", "--objects", "--no-object-names", "--missing=print", expected_tree], cwd=checkout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    missing_count = sum(line.startswith(b"?") for line in inventory.splitlines())
    assert missing_count in (9, 3297)
    config = (checkout / ".git/config").read_bytes()
    refs = git(checkout, "show-ref")
    if operation == "draft":
        legacy = checkout.parent / "legacy-shared"
        git(checkout.parent, "clone", "--shared", "--no-checkout", str(checkout), str(legacy))
        git(legacy, "checkout", "--detach", args["source_revision"])
        (legacy / "retry.py").write_text(SRC)
        broken = subprocess.run(["git", "diff", "--binary", "--full-index"], cwd=legacy, capture_output=True)
        assert broken.returncode == 128 and b"unable to read " + blob.encode() in broken.stderr
    before = (git(checkout, "rev-parse", "HEAD"), (checkout / ".git/index").read_bytes() if (checkout / ".git/index").exists() else None, git(checkout, "status", "--porcelain"))
    trace = checkout.parent / "trace"
    # trace records commands, including any implicit promisor acquisition.
    old_trace = os.environ.get("GIT_TRACE")
    os.environ["GIT_TRACE"] = str(trace)
    calls = []

    def run(prompt):
        root = Path(CommandExecutor.run_command(["git", "rev-parse", "--show-toplevel"]).stdout.strip())
        with isolated_local_llm_worktree(root, is_noedit=True) as private:
            private = Path(private)
            assert private != root and root != checkout
            assert git(private, "rev-parse", "HEAD") == args["source_revision"]
            assert git(private, "write-tree") == expected_tree
            assert (private / "retry.py").read_text() == SRC
            assert git(private, "status", "--porcelain") == ""
        data = json.loads(prompt.split("Exact candidate input:\n")[1])
        assert data["product_files"] == {}  # No small-tree preview can hydrate or mask this failure.
        calls.append(data["operation"])
        return response("ready") if operation == "review" else response("written", documents={"42": CONTENT})

    try:
        result = candidate.evaluate_candidate(operation=operation, candidate_head=None if operation == "draft" else HEAD, documents={} if operation == "draft" else {42: DOC if operation == "review" else DOC.replace("at most three", "at most two")}, prompt_runner=run, **args)
        assert result.status == ("ready" if operation == "review" else "written")
        assert calls == [operation]
        first = trace.read_text()
        assert first.count("fetch --no-tags --no-write-fetch-head ") == 1
        if missing_count > 512:
            assert "--depth=1 --no-filter --no-recurse-submodules --no-auto-maintenance --no-write-commit-graph -- " + canonical.as_uri() + " " + args["source_revision"] in first
            assert "index-pack --threads=1 --stdin" in first
        else:
            assert blob in first and "--depth=1" not in first
        trace.write_text("")
        # Make the real canonical transport unavailable, proving warm reuse needs no network.
        canonical.rename(checkout.parent / "offline-canonical")
        candidate.evaluate_candidate(operation=operation, candidate_head=None if operation == "draft" else HEAD, documents={} if operation == "draft" else {42: DOC if operation == "review" else DOC.replace("at most three", "at most two")}, prompt_runner=run, **args)
        assert "fetch " not in trace.read_text()
    finally:
        offline = checkout.parent / "offline-canonical"
        if offline.exists():
            offline.rename(canonical)
        if old_trace is None:
            os.environ.pop("GIT_TRACE", None)
        else:
            os.environ["GIT_TRACE"] = old_trace
    after = (git(checkout, "rev-parse", "HEAD"), (checkout / ".git/index").read_bytes() if (checkout / ".git/index").exists() else None, git(checkout, "status", "--porcelain"))
    assert after == before
    assert not (checkout / ".git/FETCH_HEAD").exists()
    assert not (checkout / ".git/shallow").exists()
    assert (checkout / ".git/config").read_bytes() == config
    assert git(checkout, "show-ref") == refs
    assert subprocess.run(["git", "cat-file", "-e", unpinned_blob], cwd=checkout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"}, capture_output=True).returncode != 0
    assert "synthetic-product-read-grant" not in (checkout / ".git/config").read_text()
    if operation == "draft":
        # The original shared checkout can now read the same previously absent blob.
        assert git(legacy, "cat-file", "blob", blob) == SRC.strip()
        git(legacy, "checkout-index", "-a", "-f")
        assert git(legacy, "diff", "--binary", "--full-index") == ""


@pytest.mark.parametrize("operation", ["draft", "review", "repair"])
def test_unavailable_partial_source_never_reaches_model(partial, operation):
    args, canonical, _ = partial
    canonical.rename(args["source_checkout"].parent / "unavailable")
    with pytest.raises(ProductSourceUnavailable, match="Product source unavailable at " + args["source_revision"]):
        candidate.evaluate_candidate(operation=operation, candidate_head=None if operation == "draft" else HEAD, documents={} if operation == "draft" else {42: DOC}, prompt_runner=lambda _: pytest.fail("partial source reached model"), **args)


@pytest.mark.parametrize("partial", [3288], indirect=True)
def test_unavailable_full_commit_refuses_without_model_or_cache_bookkeeping(partial, monkeypatch):
    args, canonical, _ = partial
    checkout = args["source_checkout"]
    refs = git(checkout, "show-ref")
    config = (checkout / ".git/config").read_bytes()
    canonical.rename(checkout.parent / "unavailable")
    trace = checkout.parent / "full-refusal-trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    with pytest.raises(ProductSourceUnavailable, match="Could not fetch the recorded Git objects"):
        candidate.evaluate_candidate(operation="draft", candidate_head=None, documents={}, prompt_runner=lambda _: pytest.fail("unavailable full tree reached model"), **args)
    commands = trace.read_text()
    assert commands.count("fetch --no-tags --no-write-fetch-head --depth=1") == 1
    assert "index-pack --threads=1 --stdin" not in commands
    assert not (checkout / ".git/shallow").exists()
    assert not (checkout / ".git/FETCH_HEAD").exists()
    assert git(checkout, "show-ref") == refs
    assert (checkout / ".git/config").read_bytes() == config


def test_mismatched_read_authority_refuses_before_acquisition(partial, monkeypatch):
    args, _, _ = partial
    trace = args["source_checkout"].parent / "authority-trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    client = GitHubClient(auth_provider=SimpleNamespace(credential_for=lambda *_: ControllerCredential("wrong-repository-grant", "app", repository="example/other")), repository="example/product")
    with pytest.raises(ProductSourceUnavailable, match="matching repository credential"):
        candidate.evaluate_candidate(operation="draft", candidate_head=None, documents={}, prompt_runner=lambda _: pytest.fail("wrong authority reached model"), **{**args, "product_client": client})
    assert "fetch " not in trace.read_text()


def test_preparation_time_budget_refuses_before_acquisition(partial, monkeypatch):
    from auto_coder import specification_product_source

    args, _, _ = partial
    times = iter((0, 121))
    monkeypatch.setattr(specification_product_source, "time", SimpleNamespace(monotonic=lambda: next(times)))
    with pytest.raises(ProductSourceUnavailable, match="exceeded 120 seconds"):
        candidate.evaluate_candidate(operation="draft", candidate_head=None, documents={}, prompt_runner=lambda _: pytest.fail("expired preparation reached model"), **args)


@pytest.mark.parametrize("partial", [3288], indirect=True)
def test_full_acquisition_shares_deadline_and_cannot_import_after_expiry(partial, monkeypatch):
    from auto_coder import specification_product_source

    args, _, _ = partial
    checkout = args["source_checkout"]
    elapsed = [0]
    fetched = []
    real_run = subprocess.run

    def transport(command, **kwargs):
        result = real_run(command, **kwargs)
        if "fetch" in command and "--depth=1" in command:
            assert result.returncode == 0
            fetched.append(kwargs["cwd"])
            elapsed[0] = 121
        return result

    monkeypatch.setattr(specification_product_source, "time", SimpleNamespace(monotonic=lambda: elapsed[0]))
    monkeypatch.setattr(subprocess, "run", transport)
    with pytest.raises(ProductSourceUnavailable, match="exceeded 120 seconds"):
        candidate.evaluate_candidate(operation="draft", candidate_head=None, documents={}, prompt_runner=lambda _: pytest.fail("expired full acquisition reached model"), **args)
    assert len(fetched) == 1 and fetched[0] != checkout and not fetched[0].exists()
    assert not (checkout / ".git/shallow").exists()
    assert not (checkout / ".git/FETCH_HEAD").exists()
    inventory = subprocess.check_output(["git", "rev-list", "--objects", "--no-object-names", "--missing=print", args["source_revision"] + "^{tree}"], cwd=checkout, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    assert sum(line.startswith(b"?") for line in inventory.splitlines()) == 3297


@pytest.mark.parametrize("operation", ["draft", "review", "repair"])
@pytest.mark.asyncio
async def test_service_defers_without_model_or_publication_on_missing_source(tmp_path, monkeypatch, operation):
    from tests.test_specification_candidates import ATTEMPT, PRODUCT, Scenario

    env = Scenario(tmp_path)
    if operation != "draft":
        env.author()
        observation = await env.current()
        if operation == "repair":
            env.expect("review", "repair", findings=["Change the retry limit."])
    else:
        env.confirm()
    canonical = env.product_root
    git(canonical, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "partial"
    git(tmp_path, "clone", "--filter=blob:none", "--no-checkout", canonical.as_uri(), str(clone))
    git(clone, "remote", "set-url", "origin", f"https://github.com/{PRODUCT}.git")
    real_run = subprocess.run

    def unavailable_transport(args, **kwargs):
        if "fetch" in args and f"https://github.com/{PRODUCT}.git" in args:
            args = [(tmp_path / "absent").as_uri() if arg == f"https://github.com/{PRODUCT}.git" else arg for arg in args]
        return real_run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", unavailable_transport)
    env.service.product_checkout = clone
    before = (env.planning.creations, env.planning.cas_writes, list(env.planning.reviewer.history), git(env.spec_root, "show-ref"))
    if operation == "repair":
        # Review succeeds with existing bytes, then the repair encounters absent source.
        answer = env.service.prompt_runner

        def reviewed(prompt):
            result = answer(prompt)
            env.service.product_checkout = clone
            return result

        env.service.prompt_runner = reviewed
    prompts = len(env.prompts)
    for _ in range(2):
        if operation == "repair":
            env.service.product_checkout = canonical
        if operation == "repair" and not env.responses:
            env.expect("review", "repair", findings=["Change the retry limit."])
        result = env.service.author((17,), ATTEMPT) if operation == "draft" else await env.service.assess(env.engine, observation)
        assert result.status == "deferred" and "Product source unavailable at " + env.source in result.detail
    assert len(env.prompts) == prompts + (2 if operation == "repair" else 0)
    assert before == (env.planning.creations, env.planning.cas_writes, list(env.planning.reviewer.history), git(env.spec_root, "show-ref"))
