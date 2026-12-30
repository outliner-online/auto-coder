"""Match verified dependency inputs to operator-prepared OpenSandbox images."""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass

_IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[0-9a-f]{64}")
OUTLINER = "outliner-online/outliner"

# Execd starts the model with env -i and a private HOME. Only verified
# Outliner stock provides these image-owned caches.
OUTLINER_EXECUTOR_ENV = ("PATH=/usr/local/bin:/usr/bin:/bin", "npm_config_offline=true", "PLAYWRIGHT_BROWSERS_PATH=/opt/auto-coder/browsers", "FIREBASE_EMULATORS_PATH=/opt/auto-coder/emulators")


# The reviewed Outliner recipe uses Node and npm. Include nested workspaces
# and alternate package-manager inputs so additions invalidate old stock.
_NODE_INPUTS = r"(?i:package\.json|package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|pnpm-workspace\.yaml|bun\.lockb?|\.npmrc|\.yarnrc(?:\.yml)?|\.pnpmfile\.c?js|\.nvmrc|\.node-version|\.tool-versions)"


def dependency_stock_policy(repository: str) -> str:
    if repository == OUTLINER:
        # A tracked node_modules directory would overlap a reset target.
        # Selecting the directory makes the regular-blob check reject it.
        return _NODE_INPUTS + r"|(?i:\.firebase-tools-version|.*\.patch|dprint\.json|node_modules)"
    if repository != "synthetic/fixture":
        raise ValueError("Prepared stock has no dependency policy for the admitted repository")
    return _NODE_INPUTS


@dataclass(frozen=True)
class DependencyStockKey:
    repository: str
    runtime_image: str
    context_digest: str
    architecture: str
    manifests: tuple[tuple[str, str], ...]

    @classmethod
    def from_verified_inputs(
        cls,
        repository: str,
        runtime_image: str,
        context_digest: str,
        architecture: str,
        manifests: Mapping[str, bytes],
    ) -> "DependencyStockKey":
        """Use the admitted repository, resolved runtime and complete verified manifest inventory."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("Missing canonical repository")
        if not _IMAGE.fullmatch(runtime_image) or not re.fullmatch(r"sha256:[0-9a-f]{64}", context_digest):
            raise ValueError("Missing pinned runtime image or preparation context")
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", architecture):
            raise ValueError("Missing runtime architecture")
        # Outliner tracks a zero-byte client/.npmrc. Its presence and
        # digest must still participate in the inventory.
        if not manifests or any((not data and (repository, path) != (OUTLINER, "client/.npmrc")) or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/")) for path, data in manifests.items()):
            raise ValueError("Missing or invalid dependency manifests")
        return cls(
            repository,
            runtime_image,
            context_digest,
            architecture,
            tuple(sorted((path, hashlib.sha256(data).hexdigest()) for path, data in manifests.items())),
        )


def prepared_stock_image(
    key: DependencyStockKey | None,
    verified_images: Mapping[DependencyStockKey, str],
) -> str | None:
    """Look up a digest in the current operator-verified image catalog.

    Callers supply a key only after admission verifies every input. The catalog
    carries independently verified build provenance and is inaccessible to jobs.
    The result identifies immutable material for a new writable sandbox layer.
    """
    image = verified_images.get(key) if key is not None else None
    return image if image is not None and _IMAGE.fullmatch(image) else None
