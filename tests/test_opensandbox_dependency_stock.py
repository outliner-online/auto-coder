from dataclasses import replace

import pytest

from auto_coder.opensandbox_dependency_stock import DependencyStockKey, prepared_stock_image

RUNTIME = "registry.example/runtime@sha256:" + "a" * 64
STOCK = "registry.example/stock@sha256:" + "b" * 64
CONTEXT = "sha256:" + "c" * 64
MANIFESTS = {"server/package.json": b"manifest", "server/package-lock.json": b"lock"}


def stock_key(manifests=MANIFESTS):
    return DependencyStockKey.from_verified_inputs("owner/repo", RUNTIME, CONTEXT, "amd64", manifests)


def test_stock_identity_is_independent_of_job_role_and_workspace(tmp_path):
    catalog = {stock_key(): STOCK}
    for role in ("implementation", "review"):
        workspace = tmp_path / role
        workspace.mkdir()
        (workspace / "scratch").write_text(role)
        inputs = dict(reversed(tuple(MANIFESTS.items())))
        assert prepared_stock_image(stock_key(inputs), catalog) == STOCK
    assert (tmp_path / "implementation/scratch").read_text() == "implementation"
    assert (tmp_path / "review/scratch").read_text() == "review"


def test_stock_rejects_mismatched_missing_or_unverified_evidence():
    key = stock_key()
    catalog = {key: STOCK}
    for mismatch in (
        replace(key, repository="other/repo"),
        replace(key, runtime_image=STOCK),
        replace(key, context_digest="sha256:" + "d" * 64),
        replace(key, architecture="arm64"),
        stock_key({"server/package.json": b"manifest"}),
        stock_key({**MANIFESTS, "server/package-lock.json": b"updated lock"}),
        None,
    ):
        assert prepared_stock_image(mismatch, catalog) is None
    assert prepared_stock_image(key, {}) is None
    assert prepared_stock_image(key, {key: "registry.example/stock:latest"}) is None
    with pytest.raises(ValueError, match="Missing or invalid dependency manifests"):
        stock_key({})
