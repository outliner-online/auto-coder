"""Bounded object preparation for the exact read-only specification product tree."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from .specification_candidate_publication import _fetch_objects, _sha
from .util.gh_cache import GitHubClient


class ProductSourceUnavailable(ValueError):
    """The pinned product source cannot safely enter local model preparation."""


def prepare_product_source(checkout: Path, repository: str, revision: str, *, github: GitHubClient | None) -> None:
    """Read the pinned tree with deduplicated sparse reads or one full acquisition.

    Tree discovery can expose more missing descendants after a tree is acquired.
    Limit sparse acquisition to four rounds, 512 objects and 128 per fetch.
    Larger trees use one depth-one full acquisition in a disposable repository.
    All operations share one deadline; never lazily contact a promisor.
    """
    revision = _sha(revision)
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    deadline = time.monotonic() + 120

    def remaining() -> float:
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise ProductSourceUnavailable("Pinned product object preparation exceeded 120 seconds")
        return budget

    def run(*args: str, discard: bool = False, data: bytes | None = None, directory: Path = checkout) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(["git", "--no-replace-objects", *args], cwd=directory, env=env, input=data, stdout=subprocess.DEVNULL if discard else subprocess.PIPE, stderr=subprocess.PIPE, timeout=remaining())

    def hydrate_commit() -> None:
        # Do not shallow-fetch/refetch in the live cache: keep all history and
        # fetch bookkeeping disposable, and import only a self-contained pack.
        object_format = run("rev-parse", "--show-object-format")
        if object_format.returncode or object_format.stdout.strip() not in (b"sha1", b"sha256"):
            raise ProductSourceUnavailable("Pinned product object format is unavailable")
        with TemporaryDirectory(prefix="auto-coder-product-objects-") as directory:
            scratch = Path(directory)
            if run("init", "--bare", "--template=", "--object-format=" + object_format.stdout.decode().strip(), directory=scratch).returncode:
                raise ProductSourceUnavailable("Could not initialize disposable product acquisition")
            _fetch_objects(scratch, repository, (revision,), github=github, timeout=remaining(), full_commit=True)
            packs = tuple((scratch / "objects" / "pack").glob("*.pack"))
            if len(packs) != 1:
                raise ProductSourceUnavailable("Full product acquisition did not supply one self-contained pack")
            with packs[0].open("rb") as stream:
                imported = subprocess.run(["git", "--no-replace-objects", "index-pack", "--threads=1", "--stdin"], cwd=checkout, env=env, stdin=stream, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=remaining())
            if imported.returncode:
                raise ProductSourceUnavailable("Could not import the pinned product object pack")

    acquired: set[str] = set()
    full_acquired = False
    try:
        for round_number in range(6):
            commit = run("rev-parse", "--verify", revision + "^{commit}")
            if commit.returncode or commit.stdout.decode().strip() != revision:
                missing = {revision}
            else:
                header = run("cat-file", "-p", revision)
                if header.returncode or not header.stdout.startswith(b"tree "):
                    raise ProductSourceUnavailable("Pinned product commit is unreadable")
                tree = _sha(header.stdout.splitlines()[0][5:].decode())
                inventory = run("rev-list", "--objects", "--no-object-names", "--missing=print", tree)
                if inventory.returncode:
                    if run("cat-file", "-e", tree).returncode:
                        missing = {tree}
                    else:
                        raise ProductSourceUnavailable("Pinned product tree inventory is unreadable")
                else:
                    missing = {_sha(line[1:]) for line in inventory.stdout.decode().splitlines() if line.startswith("?")}
                if not missing:
                    # Verify actual bytes as well as object presence, including symlinks.
                    if run("cat-file", "--batch", data=inventory.stdout, discard=True).returncode:
                        raise ProductSourceUnavailable("Pinned product file contents are unreadable")
                    return
            if full_acquired:
                raise ProductSourceUnavailable("Full acquisition did not supply readable pinned product contents")
            if missing & acquired or len(acquired | missing) > 512 or round_number == 4:
                hydrate_commit()
                full_acquired = True
                continue
            ordered = sorted(missing)
            for start in range(0, len(ordered), 128):
                _fetch_objects(checkout, repository, tuple(ordered[start : start + 128]), github=github, timeout=remaining())
            acquired.update(missing)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as exc:
        raise ProductSourceUnavailable(f"Product source unavailable at {revision}: {exc}") from None
