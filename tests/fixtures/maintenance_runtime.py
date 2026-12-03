"""Synthetic non-editable installed runtime consumed by the unchanged READY verifier."""

import hashlib
import json
import shutil
import sys
import venv
from dataclasses import asdict
from pathlib import Path

from auto_coder.worker_versions import InstalledProvenance, ReadyReceipt, WorkerVersionPreparer


def stage_runtime(root: Path) -> tuple[str, Path]:
    runtime_id = "d" * 32
    attempt = root / "versions" / "revisions" / ("e" * 64) / "fixture"
    environment = attempt / "venv"
    venv.EnvBuilder(with_pip=False).create(environment)
    site = environment / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    source = Path(__file__).resolve().parents[2] / "src" / "auto_coder"
    shutil.copytree(source, site / "auto_coder", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # Dependencies may be shared; the application and its metadata are installed
    # inside this environment. No PYTHONPATH/CWD source import is accepted.
    dependencies = [entry for entry in sys.path if "site-packages" in entry and Path(entry).is_dir()]
    (site / "fixture-dependencies.pth").write_text("\n".join(dependencies) + "\n")
    metadata = site / "auto_coder-0.0.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: auto-coder\nVersion: 0.0.0\n")
    source_sha = "f" * 40
    (site / "auto_coder" / "build_provenance.json").write_text(json.dumps({"schema_version": 1, "source_revision": source_sha}))
    WorkerVersionPreparer._write_runtime_id(environment, runtime_id)
    checkout = attempt / "source"
    checkout.mkdir()
    lock = b"credential-free synthetic installed fixture\n"
    (checkout / "uv.lock").write_bytes(lock)
    provenance = InstalledProvenance(source_sha, "0.0.0")
    receipt = ReadyReceipt(1, source_sha, source_sha, str(environment), str(environment / "bin" / "python"), "0.0.0", hashlib.sha256(lock).hexdigest(), "fixture", "python-3.12", runtime_id, "0" * 64, provenance, "2026-01-01T00:00:00+00:00")
    # The fixture's receipt follows the public READY content binding schema;
    # test assertions rely on the production reader, not a copied validator.
    bindings = {key: asdict(receipt)[key] for key in ("attempt_id", "runtime_profile", "environment_path", "interpreter_path", "source_sha", "distribution_version", "lock_sha256", "installed_runtime_id")}
    from dataclasses import replace

    receipt = replace(receipt, content_identity=hashlib.sha256(json.dumps(bindings, sort_keys=True, separators=(",", ":")).encode()).hexdigest())
    WorkerVersionPreparer._publish(attempt / "READY.json", receipt)
    return runtime_id, attempt / "READY.json"
