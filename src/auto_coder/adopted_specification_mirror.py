"""Reconcile the optional Issue display from durable, ordered adoptions."""

from loguru import logger

from .adopted_specification_section import display_section, has_section_markers, section_span, text_digest
from .runtime_locks import ensure_lock_directory, file_lock, lock_path
from .specification_artifact import SpecificationArtifactReference, SpecificationArtifactSuccess, read_specification_artifact
from .specification_candidate_publication import _checkout_objects
from .specification_merge_runtime import _object_checkout
from .specification_repository import ResolvedRepositoryIdentity, workflow_repository_client
from .specification_work_state import SpecificationMirrorReceipt, WorkStateStore
from .util.gh_cache import GitHubClient
from .util.github_request_outcome import DeliveryCertainty, GitHubRequestError


class MirrorPending(ValueError):
    """A bounded diagnostic safe to log without Issue or specification text."""


def _metadata(github: GitHubClient, identity: ResolvedRepositoryIdentity) -> dict:
    name = identity.canonical_name
    payload = github.get_repository_visibility_strict(name)
    if identity.repository_id is None or payload.get("full_name") != name or type(payload.get("id")) is not int or payload.get("id") != identity.repository_id:
        raise MirrorPending("Repository identity could not be confirmed")
    return payload


def _snapshot(github: GitHubClient, repository: str, issue: int, native_id: int) -> tuple[str, str]:
    current = github.get_issue_dispatch_snapshot_strict(repository, issue, fresh=True)
    body, stamp = current.get("body"), current.get("updated_at")
    if current.get("id") != native_id or current.get("number") != issue or current.get("url") != f"https://api.github.com/repos/{repository}/issues/{issue}" or "pull_request" in current or not isinstance(body, str) or not isinstance(stamp, str) or not stamp:
        raise MirrorPending("The original Issue and its exact current body could not be confirmed")
    return body, stamp


def _reconcile(github: GitHubClient, work: WorkStateStore, repository: str, issue: int) -> None:
    confirmed, sending = work.specification_mirror_receipts(repository, issue)
    revision = work.work(repository, issue).adopted
    if revision is None or (sending is None and confirmed and confirmed.adoption == revision.adoption_id):
        return
    product, spec = revision.pair.implementation, revision.pair.specification
    repository = product.canonical_name
    native_id = work.known_issue_id(repository, issue)
    if native_id is None:
        raise MirrorPending("The adoption lacks a verified original Issue ID")
    before = _snapshot(github, repository, issue, native_id)
    body = before[0]
    if sending:
        if text_digest(body) != sending.body_digest:
            raise MirrorPending("Earlier Issue PATCH is unconfirmed or the Issue changed after it; publication is fenced")
        work.settle_specification_mirror(repository, issue, sending, delivered=True)
        return

    span = section_span(body)
    existing = body[span[0] : span[1]] if span else ""
    if (confirmed and (not span or text_digest(existing) != confirmed.section_digest)) or (not confirmed and has_section_markers(body)):
        raise MirrorPending("Existing display markers or edited display text conflict with the retained receipt")

    planning = workflow_repository_client(github, spec.canonical_name)
    metadata = _metadata(planning, spec)
    if metadata.get("visibility") != "public" or metadata.get("private") is not False:
        raise MirrorPending("Specification repository is not verifiably public")
    if _metadata(github, product).get("visibility") not in ("public", "private", "internal"):
        raise MirrorPending("Product repository visibility could not be confirmed")
    reference = SpecificationArtifactReference(repository, spec.canonical_name, issue, revision.commit, revision.path)
    checkout = _object_checkout(spec)
    _checkout_objects(checkout, spec.canonical_name, revision.commit, github=planning)
    artifact = read_specification_artifact(checkout, spec.canonical_name, reference)
    operation = work.specification(revision.adoption_id)
    if not isinstance(artifact, SpecificationArtifactSuccess) or not operation or text_digest(artifact.text) != operation.member_digests.get(issue):
        raise MirrorPending("The pinned adopted file does not match the recorded adoption")
    base = f"https://github.com/{spec.canonical_name}"
    source = f"[Specification PR #{revision.pr_number}]({base}/pull/{revision.pr_number}) · " if revision.pr_number else ""
    replacement = display_section(artifact.text, source, f"{base}/blob/{revision.commit}/{revision.path}")
    desired = body[: span[0]] + replacement + body[span[1] :] if span else body + replacement

    # Recheck visibility after object acquisition, and the complete Issue
    # immediately before preparing the one-shot write.
    metadata = _metadata(planning, spec)
    if metadata.get("visibility") != "public" or metadata.get("private") is not False:
        raise MirrorPending("Specification repository is no longer verifiably public")
    if _snapshot(github, repository, issue, native_id) != before:
        raise MirrorPending("The Issue changed before the display PATCH")
    receipt = SpecificationMirrorReceipt(revision.adoption_id, text_digest(replacement), text_digest(desired))
    work.prepare_specification_mirror(revision, receipt)
    try:
        status = github.patch_issue_body_once(repository, issue, desired)
    except GitHubRequestError as exc:
        if exc.outcome.delivery is DeliveryCertainty.DEFINITELY_NOT_SENT:
            work.settle_specification_mirror(repository, issue, receipt, delivered=False)
        raise
    if status in {400, 401, 403, 404, 409, 410, 412, 422, 429}:
        work.settle_specification_mirror(repository, issue, receipt, delivered=False)
        raise MirrorPending(f"Issue PATCH rejected with HTTP {status}")
    if status != 200 or text_digest(_snapshot(github, repository, issue, native_id)[0]) != receipt.body_digest:
        raise MirrorPending("Issue PATCH has no matching full-body readback")
    work.settle_specification_mirror(repository, issue, receipt, delivered=True)


def reconcile_adopted_specification_mirrors(github: GitHubClient, repository: str) -> None:
    """Drain only display work enqueued by new adoptions in this installation."""
    work = WorkStateStore()
    for issue in work.pending_specification_mirrors(repository):
        guard = lock_path(repository.casefold(), work.path, "adopted-specification-mirror", str(issue))
        try:
            ensure_lock_directory(guard)
            with file_lock(guard, timeout=0, reentrant=False):
                _reconcile(github, work, repository, issue)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MirrorPending) else type(exc).__name__
            logger.warning("Adopted specification display pending for {}#{}: {}", repository, issue, reason)
