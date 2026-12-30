"""Export an exclusive BuildKit context from an operator-admitted Outliner commit."""

import argparse
import hashlib
import json
import re
from dataclasses import asdict
from pathlib import Path

from scripts.outliner_stock.prepare_tests import PROJECTS

from auto_coder.opensandbox_broker_payload import _git, dependency_inputs, tree_entries
from auto_coder.opensandbox_dependency_stock import OUTLINER, OUTLINER_EXECUTOR_ENV, DependencyStockKey, dependency_stock_policy

RECIPE = Path(__file__).with_name("outliner_stock")


def build_inputs(source: Path, revision: str) -> dict[str, bytes]:
    if not re.fullmatch("[0-9a-f]{40}", revision) or _git(source, "cat-file", "-t", revision) != "commit":
        raise ValueError("Require an admitted full commit ID")
    entries = tree_entries(source, revision)
    inputs = dict(dependency_inputs(source, entries, dependency_stock_policy(OUTLINER)))
    required = {str(Path(project) / name) for project in (*PROJECTS, "shared") for name in ("package.json", "package-lock.json")}
    required.update((".firebase-tools-version", "dprint.json", "functions/dprint.json"))
    if not required.issubset(inputs):
        raise ValueError(f"Missing stock inputs: {sorted(required - inputs.keys())}")
    for name in inputs.keys() - required:
        if name == "client/.npmrc" and inputs[name] == b"":
            continue
        if not re.fullmatch(r"(?:(?:client|server)/)?patches/[a-zA-Z0-9@_.+-]+\.patch", name):
            raise ValueError(f"Unreviewed stock input: {name}")
    if not re.fullmatch(rb"\d+\.\d+\.\d+\n?", inputs[".firebase-tools-version"]):
        raise ValueError("Expected exact Firebase CLI version")
    return inputs


def export_context(source: Path, revision: str, runtime: str, architecture: str, output: Path) -> DependencyStockKey:
    inputs = build_inputs(source, revision)
    dockerfile = (RECIPE / "Dockerfile").read_text().replace("@RUNTIME@", runtime).replace("@ARCH@", architecture)
    dockerfile = dockerfile.replace("@PROJECTS@", " ".join(PROJECTS)).replace("@MODULES@", " ".join(str(Path(project) / "node_modules") for project in PROJECTS))
    files = {"Dockerfile": dockerfile.encode(), "prepare-tests": (RECIPE / "prepare_tests.py").read_bytes(), **{"inputs/" + name: data for name, data in inputs.items()}}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    context = json.dumps([dependency_stock_policy(OUTLINER), OUTLINER_EXECUTOR_ENV, hashes], sort_keys=True).encode()
    key = DependencyStockKey.from_verified_inputs(OUTLINER, runtime, "sha256:" + hashlib.sha256(context).hexdigest(), architecture, inputs)
    metadata = {**asdict(key), "manifests": dict(key.manifests)}
    files["dependency-stock.json"] = (json.dumps(metadata, sort_keys=True) + "\n").encode()
    if len(files["dependency-stock.json"]) > 16384:
        raise ValueError("Stock attestation exceeds broker budget")
    output.mkdir(mode=0o700)
    for name, data in files.items():
        path = output / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o644)
    return key


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--runtime-image", required=True)
    parser.add_argument("--architecture", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(export_context(args.source, args.revision, args.runtime_image, args.architecture, args.output).context_digest)
