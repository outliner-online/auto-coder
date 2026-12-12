"""Private, bounded local-development evidence files; never CI gate authority."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path

LOCAL_EVIDENCE_ENV = "AUTO_CODER_LOCAL_CI_EVIDENCE_DIR"


@dataclass(frozen=True)
class LocalCIFileReference:
    manifest: str
    log: str
    sha256: str
    bytes: int
    complete: bool
    scope: str
    source_url: str = ""
    authority: str = "Diagnostic log observations only; no automatic verification"


def private_collection_directory(root: str) -> Path:
    """Require an owned private opt-in root, with at most 16 retained packets."""
    import fcntl

    path = Path(root).absolute()
    if path.resolve() != path:
        raise ValueError("Evidence root must not contain symlinks")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Evidence root must be an owned mode-0700 directory")
    # Serialize the bounded reservation across local collector processes.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if len(list(islice(path.iterdir(), 16))) >= 16:
            raise ValueError("Evidence root retention limit reached; remove old local packets")
        return Path(tempfile.mkdtemp(prefix="ci-", dir=path))
    finally:
        os.close(fd)


def write_reference(directory: Path, *, run_id: str, attempt: int | None, job_id: int, text: str, complete: bool, scope: str, identity: dict[str, object]) -> LocalCIFileReference:
    """Use numeric native identity keys, never provider-controlled filenames."""
    if not run_id.isascii() or not run_id.isdecimal() or int(run_id) <= 0 or type(attempt) is not int or attempt <= 0 or job_id <= 0:
        raise ValueError("Invalid local evidence identity")
    key = f"run-{int(run_id)}-attempt-{attempt}-job-{job_id}"
    log_path = directory / f"{key}.log"
    manifest_path = directory / f"{key}.json"
    data = text.encode("utf-8")
    repository = str(identity.get("repository") or "")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        raise ValueError("Invalid local evidence repository")
    source_url = f"https://github.com/{repository}/actions/runs/{int(run_id)}/job/{job_id}"
    reference = LocalCIFileReference(str(manifest_path), str(log_path), hashlib.sha256(data).hexdigest(), len(data), complete, scope, source_url)
    manifest = {"identity": identity, "reference": asdict(reference), "checkout_provenance": "unknown: inspect execution evidence independently; no checkout inference"}
    for path, payload in [(log_path, data), (manifest_path, json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8"))]:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
    return reference


def discard_collection(directory: Path) -> None:
    shutil.rmtree(directory)
