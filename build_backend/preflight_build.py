"""Package the controller document without modifying the source checkout."""

import shutil
from pathlib import Path

from setuptools.command.build_py import build_py


class BuildPy(build_py):
    """Keep source editable and include the canonical preflight in built wheels."""

    def run(self):
        super().run()
        if not self.editable_mode:
            source = Path(__file__).resolve().parents[1] / "docs/prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md"
            shutil.copyfile(source, Path(self.build_lib) / "auto_coder" / source.name)
