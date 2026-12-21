"""Shared by the runtime and lightweight prompt evaluations."""

from pathlib import Path

_PACKAGE = Path(__file__).resolve().parent
_NAME = "auto-coder-issue-decomposition-preflight-prompt.revised.md"
# Select by controller layout, never by resource availability or working directory.
_ROOT = _PACKAGE.parents[1]
_SOURCE = _PACKAGE.parent.name == "src" and (_ROOT / "build_backend/auto_coder_build_backend.py").is_file()
_PREFLIGHT = (_ROOT / "docs/prompts" if _SOURCE else _PACKAGE) / _NAME
_MAX_BYTES = 128 * 1024
_START = "### 5c. Bound external reads by the decision\n"
_END = "### 6. Build the dependency graph before creating Issues\n"
_ROLES = ("- **Author:**", "- **Specification reviewer:**", "- **PR reviewer:**")


class ControllerPolicyError(RuntimeError):
    """The controller cannot construct a governed request."""


def external_read_policy() -> str:
    """Read only the controller resource, never a path relative to the product."""
    try:
        with _PREFLIGHT.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            raise ValueError("oversized preflight")
        lines = raw.decode("utf-8").replace("\r\n", "\n").splitlines(keepends=True)
        if lines.count(_START) != 1 or lines.count(_END) != 1:
            raise ValueError("missing or ambiguous section boundaries")
        section = lines[lines.index(_START) : lines.index(_END)]
        if not section or any(line.startswith("#") or "\0" in line for line in section[1:]):
            raise ValueError("invalid section boundaries or content")
        roles = [role for line in section for role in _ROLES if line.startswith(role) and line[len(role) :].strip()]
        if tuple(roles) != _ROLES:
            raise ValueError("missing or ambiguous policy roles")
        return "".join(section).rstrip("\n")
    except (OSError, ValueError) as exc:
        raise ControllerPolicyError(f"Auto-Coder controller policy 5c unavailable: {exc}") from exc
