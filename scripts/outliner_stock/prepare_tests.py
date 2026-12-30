#!/usr/bin/python3 -IS
"""Image-owned offline reset. The broker has stopped all other workload writers."""

import os
import shutil
import stat
import subprocess
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECTS = (".", "client", "server", "functions", "scripts", "scripts/tests")


def prepare(archive: Path) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("Need descriptor-based dependency cleanup")
    with ExitStack() as stack:
        parents = {}
        for project in (*PROJECTS, "shared"):
            parent = None
            for part in project.split("/"):
                parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)
            parents[project] = parent

        # Extract only a trusted image archive, never into a pre-existing
        # workload directory. Rename on the checkout filesystem.
        with TemporaryDirectory(dir=".") as staging:
            subprocess.run(["/usr/bin/tar", "--extract", "--no-same-owner", "--file", archive, "--directory", staging], check=True)
            for project, parent in parents.items():
                name = "node_modules"
                try:
                    mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
                except FileNotFoundError:
                    pass
                else:
                    if stat.S_ISDIR(mode):
                        shutil.rmtree(name, dir_fd=parent)
                    else:
                        os.unlink(name, dir_fd=parent)
                if project == "shared":
                    os.symlink("../client/node_modules", name, dir_fd=parent)
                else:
                    os.rename(Path(staging) / project / name, name, dst_dir_fd=parent)


if __name__ == "__main__":
    prepare(Path("/opt/auto-coder/dependencies.tar"))
