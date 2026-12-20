"""Build a clean stdlib-only root from a trusted Debian/Ubuntu system Python."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def build_runtime(root: Path) -> None:
    root.mkdir(mode=0o700)
    for name in ("dev", "proc", "tmp", "repo", "input"):
        (root / name).mkdir()
    interpreter = Path("/usr/bin/python3").resolve(strict=True)
    if not re.fullmatch(r"/usr/bin/python3\.\d+", str(interpreter)):
        raise ValueError("requires distro CPython")
    library = Path("/usr/lib") / interpreter.name
    packages = [f"lib{interpreter.name}-{suffix}" for suffix in ("minimal", "stdlib")]
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
    listing = subprocess.check_output(["/usr/bin/dpkg-query", "-L", *packages], text=True, env=env)

    def copy(source: Path, destination: Path) -> None:
        path = root / destination.relative_to("/")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(source, path)

    copy(interpreter, Path("/usr/bin/python3"))
    binaries = [interpreter]
    for entry in listing.splitlines():
        source = Path(entry)
        if source.is_relative_to(library) and source.suffix in (".py", ".so") and not source.is_symlink() and source.is_file():
            copy(source, source)
            if source.suffix == ".so":
                binaries.append(source)
    # Inspect only distribution binaries, never repository or probe files.
    linked = subprocess.check_output(["/usr/bin/ldd", *map(str, binaries)], text=True, env=env)
    for line in linked.splitlines():
        match = re.search(r"(?:=> |^\s+)(/[^ ]+) \(0x", line)
        if match:
            dependency = Path(match.group(1))
            if not str(dependency).startswith(("/lib/", "/lib64/", "/usr/lib/")):
                raise ValueError("unexpected distro dependency")
            copy(dependency, dependency)
    if not os.access(root / "usr/bin/python3", os.X_OK):
        raise ValueError("missing interpreter")


if __name__ == "__main__":
    from auto_coder.probe_input_runtime import tree_digest

    destination = Path(sys.argv[1]).absolute()
    build_runtime(destination)
    print(tree_digest(destination))
