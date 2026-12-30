"""Verified, durable implementation/specification repository bindings."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Optional

from .github_request_governor import GitHubRequestDeferred

if TYPE_CHECKING:
    from .github_controller_auth import ControllerAppReadSelection


@dataclass(frozen=True)
class ResolvedRepositoryIdentity:
    canonical_name: str
    repository_id: Optional[int]
    target_branch: str

    def matches_pr_head(self, registered_name: str, native: Mapping[str, object]) -> bool:
        """A same-repository head shares the product ID. A fork has its own ID."""
        if native.get("full_name") != registered_name:
            return False
        if registered_name.casefold() != self.canonical_name.casefold() or self.repository_id is None:
            return True
        head_id = native.get("id")
        return type(head_id) is int and head_id == self.repository_id


@dataclass(frozen=True)
class ResolvedSpecificationPair:
    implementation: ResolvedRepositoryIdentity
    specification: ResolvedRepositoryIdentity
    configured_specification_repository: str


@dataclass(frozen=True)
class PairResolution:
    pair: Optional[ResolvedSpecificationPair] = None
    diagnostic: str = ""

    @property
    def available(self) -> bool:
        return self.pair is not None


def specification_pair_identity(pair: Optional[ResolvedSpecificationPair]) -> str:
    """Serialize the exact admitted pair for durable downstream fencing."""
    if pair is None:
        return ""
    return json.dumps(
        {
            "implementation": [
                pair.implementation.canonical_name,
                pair.implementation.repository_id,
                pair.implementation.target_branch,
            ],
            "specification": [
                pair.specification.canonical_name,
                pair.specification.repository_id,
                pair.specification.target_branch,
            ],
            "configured_specification_repository": pair.configured_specification_repository,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def format_specification_repository_binding(pair: Optional[ResolvedSpecificationPair]) -> str:
    """Render a verified pair for downstream work without granting authority."""
    if pair is None:
        return ""
    return (
        "VERIFIED MANAGED-WORK REPOSITORY BINDING (identity only; this does not "
        "establish contract adoption, PR ownership, or merge authority):\n"
        f"Implementation repository: {pair.implementation.canonical_name}\n"
        f"Implementation target branch: {pair.implementation.target_branch}\n"
        f"Specification repository: {pair.specification.canonical_name}\n"
        f"Specification target branch: {pair.specification.target_branch}"
    )


def workflow_repository_client(client: Any, repository: str, *, read_selection: ControllerAppReadSelection | None = None) -> Any:
    """Resolve a controller scoped to the recorded remote through its own operator configuration."""
    from .util.gh_cache import GitHubClient, create_controller_client

    bound = getattr(client, "_auth_repository", None)
    if isinstance(client, GitHubClient) and isinstance(bound, str) and bound.casefold() != repository.casefold():
        if read_selection is not None:
            return create_controller_client(repository, disable_labels=client.disable_labels, auth_provider=read_selection.select(repository))
        return create_controller_client(repository, disable_labels=client.disable_labels)
    return client


_workflow_read_selections: ContextVar[tuple[threading.Lock, dict[str, ControllerAppReadSelection]] | None] = ContextVar("workflow_read_selections", default=None)


@contextmanager
def reuse_workflow_read_auth() -> Iterator[None]:
    """Retain read providers for one registered specification progression pass."""
    selections: dict[str, ControllerAppReadSelection] = {}
    token = _workflow_read_selections.set((threading.Lock(), selections))
    try:
        yield
    finally:
        selections.clear()
        _workflow_read_selections.reset(token)


@contextmanager
def workflow_repository_read_client(client: Any, repository: str) -> Iterator[Any]:
    """Select a client for fresh reads and discard failed selections without replaying reads."""
    scope = _workflow_read_selections.get()
    if scope is None:
        yield workflow_repository_client(client, repository)
        return
    from .github_controller_auth import ControllerAppReadSelection

    lock, selections = scope
    # Concurrent progression workers share mutable provider selection. Keep
    # selection atomic, then release the lock before any observation requests.
    with lock:
        selection = selections.setdefault(repository, ControllerAppReadSelection())
        try:
            reader = workflow_repository_client(client, repository, read_selection=selection)
        except GitHubRequestDeferred:
            raise
        except Exception:
            selections.pop(repository, None)
            raise
    try:
        yield reader
    except GitHubRequestDeferred:
        raise
    except Exception:
        with lock:
            if selections.get(repository) is selection:
                selections.pop(repository)
        raise


def _field(value: Any, name: str) -> Any:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _identity(metadata: Any, requested: str, branch: str) -> ResolvedRepositoryIdentity:
    canonical = _field(metadata, "full_name")
    if not isinstance(canonical, str) or canonical.count("/") != 1:
        raise ValueError(f"repository {requested!r} returned an ambiguous canonical identity")
    repository_id = _field(metadata, "id")
    if repository_id is not None and (not isinstance(repository_id, int) or isinstance(repository_id, bool)):
        raise ValueError(f"repository {requested!r} returned an invalid stable ID")
    return ResolvedRepositoryIdentity(canonical, repository_id, branch)


def resolve_specification_pair(
    github_client: Any,
    implementation_repository: str,
    implementation_branch: str,
    specification_repository: Optional[str],
    specification_branch: Optional[str] = None,
) -> PairResolution:
    """Resolve both canonical identities and prove both designated branches exist."""
    if not specification_repository:
        return PairResolution(diagnostic="specification repository is not configured")
    if not implementation_branch:
        return PairResolution(diagnostic="implementation target branch is not configured")
    try:
        implementation_metadata = github_client.get_repository(implementation_repository)
        planning_client = workflow_repository_client(github_client, specification_repository)
        specification_metadata = planning_client.get_repository(specification_repository)
        specification_default = _field(specification_metadata, "default_branch")
        selected_specification_branch = specification_branch or specification_default
        if not isinstance(selected_specification_branch, str) or not selected_specification_branch:
            raise ValueError("specification repository has no unambiguous target branch")
        implementation = _identity(implementation_metadata, implementation_repository, implementation_branch)
        specification = _identity(specification_metadata, specification_repository, selected_specification_branch)
        if implementation.canonical_name.casefold() == specification.canonical_name.casefold() or (implementation.repository_id is not None and implementation.repository_id == specification.repository_id):
            raise ValueError("implementation and specification repositories must be distinct")
        github_client.get_repository_branch(implementation.canonical_name, implementation_branch)
        planning_client.get_repository_branch(specification.canonical_name, selected_specification_branch)
        return PairResolution(ResolvedSpecificationPair(implementation, specification, specification_repository))
    except Exception as exc:
        return PairResolution(diagnostic=f"specification repository pair is unavailable: {exc}")


def resolve_configuration_ownership_conflict(github_client: Any, assignments: tuple[tuple[str, str], ...]) -> Optional[str]:
    """Resolve configured aliases and reject one specification identity with multiple owners."""
    owners: dict[tuple[str, object], ResolvedRepositoryIdentity] = {}
    try:
        for implementation_name, specification_name in assignments:
            implementation = _identity(workflow_repository_client(github_client, implementation_name).get_repository(implementation_name), implementation_name, "")
            specification = _identity(workflow_repository_client(github_client, specification_name).get_repository(specification_name), specification_name, "")
            specification_key: tuple[str, object]
            if specification.repository_id is not None:
                specification_key = ("id", specification.repository_id)
            else:
                specification_key = ("name", specification.canonical_name.casefold())
            previous = owners.get(specification_key)
            if previous is not None:
                same_implementation = (implementation.repository_id is not None and previous.repository_id is not None and implementation.repository_id == previous.repository_id) or implementation.canonical_name.casefold() == previous.canonical_name.casefold()
                if not same_implementation:
                    return f"specification repository {specification.canonical_name!r} is assigned to both " f"{previous.canonical_name!r} and {implementation.canonical_name!r}"
            owners[specification_key] = implementation
    except Exception as exc:
        return f"specification repository ownership is unavailable: {exc}"
    return None


def default_binding_db_path() -> Path:
    return Path.home() / ".auto-coder" / "specification_repository_bindings.sqlite3"


class SpecificationPairStore:
    """Immutable per-work bindings, keyed by the managed Issue identity."""

    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = path or default_binding_db_path()

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self.path))
        connection.row_factory = sqlite3.Row
        connection.execute("""CREATE TABLE IF NOT EXISTS specification_repository_bindings (
            implementation_repository TEXT NOT NULL, issue_number INTEGER NOT NULL, attempt_id TEXT NOT NULL,
            implementation_id INTEGER, implementation_branch TEXT NOT NULL,
            specification_repository TEXT NOT NULL, specification_id INTEGER, specification_branch TEXT NOT NULL,
            configured_repository TEXT NOT NULL,
            PRIMARY KEY (implementation_repository, issue_number, attempt_id))""")
        return connection

    def bind(self, issue_number: int, attempt_id: str, pair: ResolvedSpecificationPair) -> ResolvedSpecificationPair:
        with self._connect() as connection:
            # Serialize the ownership check with the insert.  Configured aliases
            # can only be compared after GitHub has supplied canonical identity.
            connection.execute("BEGIN IMMEDIATE")
            return self.bind_in_transaction(connection, issue_number, attempt_id, pair)

    def bind_in_transaction(self, connection: sqlite3.Connection, issue_number: int, attempt_id: str, pair: ResolvedSpecificationPair) -> ResolvedSpecificationPair:
        """Participate in an ordered local work transaction using the same ownership check as admission."""
        existing = self._read_connection(
            connection,
            pair.implementation.canonical_name,
            issue_number,
            pair.implementation.repository_id,
        )
        if existing is not None:
            return existing
        for row in connection.execute("SELECT * FROM specification_repository_bindings").fetchall():
            recorded = self._from_row(row)
            same_specification = (
                pair.specification.repository_id is not None and recorded.specification.repository_id is not None and pair.specification.repository_id == recorded.specification.repository_id
            ) or pair.specification.canonical_name.casefold() == recorded.specification.canonical_name.casefold()
            same_implementation = (
                pair.implementation.repository_id is not None and recorded.implementation.repository_id is not None and pair.implementation.repository_id == recorded.implementation.repository_id
            ) or pair.implementation.canonical_name.casefold() == recorded.implementation.canonical_name.casefold()
            if same_specification and not same_implementation:
                raise ValueError(f"specification repository {pair.specification.canonical_name!r} is already assigned " f"to implementation repository {recorded.implementation.canonical_name!r}")
        connection.execute(
            "INSERT INTO specification_repository_bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pair.implementation.canonical_name, issue_number, attempt_id, pair.implementation.repository_id, pair.implementation.target_branch, pair.specification.canonical_name, pair.specification.repository_id, pair.specification.target_branch, pair.configured_specification_repository),
        )
        return pair

    def read(
        self,
        implementation_repository: str,
        issue_number: int,
        attempt_id: str,
        implementation_repository_id: Optional[int] = None,
    ) -> Optional[ResolvedSpecificationPair]:
        with self._connect() as connection:
            return self._read_connection(
                connection,
                implementation_repository,
                issue_number,
                implementation_repository_id,
            )

    def list_for_implementation(self, implementation_repository: str) -> tuple[ResolvedSpecificationPair, ...]:
        """Return the distinct durable pairs retained for one controller.

        This is intentionally not a configuration lookup.  Reconciliation must
        continue to observe work published through an older recorded pair after
        an operator changes the current configuration.
        """
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM specification_repository_bindings " "WHERE implementation_repository=? COLLATE NOCASE",
                (implementation_repository,),
            ).fetchall()
        pairs = {self._from_row(row) for row in rows}
        return tuple(sorted(pairs, key=lambda pair: pair.specification.canonical_name.casefold()))

    @classmethod
    def _read_connection(
        cls,
        connection: sqlite3.Connection,
        implementation_repository: str,
        issue_number: int,
        implementation_repository_id: Optional[int] = None,
    ) -> Optional[ResolvedSpecificationPair]:
        if implementation_repository_id is None:
            rows = connection.execute(
                "SELECT * FROM specification_repository_bindings WHERE implementation_repository=? COLLATE NOCASE AND issue_number=?",
                (implementation_repository, issue_number),
            ).fetchall()
        else:
            rows_by_name = connection.execute(
                "SELECT * FROM specification_repository_bindings " "WHERE implementation_repository=? COLLATE NOCASE AND issue_number=?",
                (implementation_repository, issue_number),
            ).fetchall()
            if any(row["implementation_id"] not in (None, implementation_repository_id) for row in rows_by_name):
                raise ValueError(f"recorded implementation repository identity conflicts for " f"{implementation_repository}#{issue_number}")
            rows_by_id = connection.execute(
                "SELECT * FROM specification_repository_bindings WHERE issue_number=? AND implementation_id=?",
                (issue_number, implementation_repository_id),
            ).fetchall()
            rows = [*rows_by_name, *rows_by_id]
        if not rows:
            return None
        pairs = [cls._from_row(row) for row in rows]
        if any(pair != pairs[0] for pair in pairs[1:]):
            raise ValueError(f"conflicting recorded specification repository pairs for {implementation_repository}#{issue_number}")
        return pairs[0]

    @staticmethod
    def _from_row(row: sqlite3.Row) -> ResolvedSpecificationPair:
        return ResolvedSpecificationPair(
            ResolvedRepositoryIdentity(str(row["implementation_repository"]), row["implementation_id"], str(row["implementation_branch"])),
            ResolvedRepositoryIdentity(str(row["specification_repository"]), row["specification_id"], str(row["specification_branch"])),
            str(row["configured_repository"]),
        )


class SpecificationRepositoryAdmission:
    """Admission adapter for the new specification-repository workflow.

    Every ordinary Issue enters through this adapter; unavailable configuration
    prevents contract-dependent progress rather than selecting an Issue-body
    compatibility path.
    """

    def __init__(self, github_client: Any, store: Optional[SpecificationPairStore] = None) -> None:
        self._github_client = github_client
        self._store = store or SpecificationPairStore()

    def admit(
        self,
        *,
        implementation_repository: str,
        implementation_branch: str,
        issue_number: int,
        attempt_id: str,
        specification_repository: Optional[str],
        specification_branch: Optional[str] = None,
        configuration_conflict: Optional[str] = None,
        configured_ownership: tuple[tuple[str, str], ...] = (),
        require_recorded_pair: bool = False,
    ) -> PairResolution:
        """Recover or resolve and durably bind one managed work identity."""
        try:
            recorded_by_name = self._store.read(implementation_repository, issue_number, attempt_id)
        except ValueError as exc:
            return PairResolution(diagnostic=str(exc))
        identity_lookup_repository = implementation_repository
        if recorded_by_name is not None and recorded_by_name.implementation.canonical_name.casefold() == implementation_repository.casefold():
            # GitHub repository names are case-insensitive.  Use the recorded
            # canonical spelling so clients that require canonical resource
            # paths can still re-observe the stable identity before recovery.
            identity_lookup_repository = recorded_by_name.implementation.canonical_name
        try:
            implementation = _identity(
                self._github_client.get_repository(identity_lookup_repository),
                implementation_repository,
                implementation_branch,
            )
        except Exception as exc:
            if recorded_by_name is not None:
                return PairResolution(diagnostic=f"implementation repository identity is unavailable: {exc}")
            implementation = None
        try:
            recorded = self._store.read(
                implementation_repository,
                issue_number,
                attempt_id,
                implementation.repository_id if implementation is not None else None,
            )
        except ValueError as exc:
            return PairResolution(diagnostic=str(exc))
        if recorded is not None:
            return PairResolution(pair=recorded)
        if require_recorded_pair:
            return PairResolution(diagnostic=(f"recorded specification repository pair is missing for " f"{implementation_repository}#{issue_number}; active work cannot be retargeted"))
        if configuration_conflict:
            return PairResolution(diagnostic=configuration_conflict)
        canonical_conflict = resolve_configuration_ownership_conflict(self._github_client, configured_ownership)
        if canonical_conflict:
            return PairResolution(diagnostic=canonical_conflict)
        resolution = resolve_specification_pair(
            self._github_client,
            implementation_repository,
            implementation_branch,
            specification_repository,
            specification_branch,
        )
        if resolution.pair is None:
            return resolution
        try:
            return PairResolution(pair=self._store.bind(issue_number, attempt_id, resolution.pair))
        except ValueError as exc:
            return PairResolution(diagnostic=str(exc))
