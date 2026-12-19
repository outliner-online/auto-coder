"""Load the launch-staged receipt producer, then run the normal pytest command.

Keep the original plugin name so existing candidate shard adapters retain their
exact selector/configuration fingerprint. The producer file is adjacent to this
trusted launch-staged entry point, not resolved from the candidate's scripts.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def main(argv: list[str] | None = None) -> int:
    name = "scripts.source_ci_receipt_plugin"
    producer = Path(__file__).with_name("source_ci_receipt_plugin.py")
    spec = importlib.util.spec_from_file_location(name, producer)
    if spec is None or spec.loader is None:
        raise ValueError("launch-staged receipt producer is unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return int(pytest.main(sys.argv[1:] if argv is None else argv))


if __name__ == "__main__":
    raise SystemExit(main())
