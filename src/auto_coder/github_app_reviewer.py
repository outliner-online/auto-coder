"""Publish adversarial verdicts with the dedicated GitHub App identity."""

from __future__ import annotations

import json
import re
import threading
import time
import tomllib
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx
import jwt

from .accepted_finding_bridge import ObservedRoot, RootObservation
from .adversarial_validator import (
    AdversarialValidationFinding,
    AdversarialValidationResult,
    TestOracleGap,
    format_adversarial_finding_comment,
    format_adversarial_review_summary,
    format_change_provenance_clarification,
    format_change_provenance_disposition,
    format_test_oracle_gap_comment,
)
from .canonical_pr_blocker_ledger import (
    BlockerLedgerSnapshot,
    CanonicalPRBlockerLedger,
    NativePublicationRoot,
    PublicationContentionError,
    PublicationSourceProvenance,
    StaleLedgerRevisionError,
)
from .github_quota_identity import register_app_quota_identity
from .llm_backend_config import deep_merge_config_dict, get_active_repo_name, resolve_repo_override_path
from .logger_config import get_logger
from .pr_finding_reconciliation import (
    parse_historical_pr_review_roots,
    reconcile_pr_findings_before_publication,
)
from .review_diagnostic_echo import confirm_diagnostic, prepare_diagnostic, reject_diagnostic
from .util.github_request_outcome import (
    DeliveryCertainty,
    GitHubApiOutcome,
    GitHubRequestContext,
    GitHubRequestError,
    GitHubRequestOutcome,
    GitHubResponseMetadata,
    RequestProvenance,
    instrument_github_client,
)
from .utils import is_same_github_login

logger = get_logger(__name__)

_REVIEW_ATTACHMENT_NOTE_START = "\n\n<!-- auto-coder-review-attachment:v1 -->\n"
_REVIEW_ATTACHMENT_NOTE_END = "\n<!-- /auto-coder-review-attachment:v1 -->"


def strip_review_attachment_note(body: str) -> str:
    """Remove only the complete controller-generated attachment suffix."""
    if body.endswith(_REVIEW_ATTACHMENT_NOTE_END) and body.count(_REVIEW_ATTACHMENT_NOTE_START) == 1:
        return body.split(_REVIEW_ATTACHMENT_NOTE_START, 1)[0]
    return body


@dataclass(frozen=True)
class ExactReviewComment:
    body: str = ""
    evidence: str = ""


@dataclass(frozen=True)
class ReviewerAppConfig:
    """Non-secret reviewer App settings and the external private-key location."""

    app_id: str = ""
    client_id: str = ""
    private_key_path: Path = Path.home() / ".auto-coder" / "auto-coder-reviewer.pem"


@dataclass(frozen=True)
class ReviewPublicationResult:
    """Observable outcome of publishing a native GitHub review."""

    success: bool = False
    event: str = ""
    reason: str = ""
    # True only when the pre-send authority check proved that nothing was
    # transmitted. It is a policy/applicability refusal, never a transport
    # failure and never an ambiguously sent request.
    policy_refusal: bool = False
    # A retained transmission may have been accepted, but its exact receipt
    # cannot yet be confirmed. Consumers wait without resubmitting the review.
    pending_receipt: bool = False
    # This invocation entered no review/comment mutation. Prior attempts can
    # still be uncertain; consumers must not clear an older publisher binding.
    definitely_not_sent: bool = False


@dataclass(frozen=True)
class ReviewPublicationDiagnostic:
    """Allowlisted failure facts; never retain exception text or HTTP payloads."""

    stage: str = ""
    category: str = "local_error"
    exception_type: str = ""
    cause_type: str = ""
    http_status: Optional[int] = None
    endpoint: str = "unavailable"


def _publication_diagnostic(exc: Exception, stage: str) -> ReviewPublicationDiagnostic:
    status: Optional[int] = None
    path = ""
    if isinstance(exc, GitHubRequestError):
        status = exc.outcome.status
        path = exc.outcome.context.endpoint_template.split("?", 1)[0]
    elif isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        path = exc.request.url.path
    elif isinstance(exc, httpx.RequestError):
        try:
            path = exc.request.url.path
        except RuntimeError:
            pass
    endpoint = "unavailable"
    for pattern, name in (
        (r"/repos/[^/]+/[^/]+/installation", "repository_installation"),
        (r"/app/installations/[^/]+/access_tokens", "installation_token"),
        (r"/app", "app_identity"),
        (r"/repos/[^/]+/[^/]+/pulls/[^/]+/reviews", "pr_reviews"),
        (r"/repos/[^/]+/[^/]+/pulls/[^/]+/comments", "pr_review_comments"),
        (r"/repos/[^/]+/[^/]+/pulls/[^/]+/files", "pr_files"),
        (r"/repos/[^/]+/[^/]+/pulls/[^/]+", "pr_metadata"),
    ):
        if re.fullmatch(pattern, path):
            endpoint = name
            break
    if status == 401:
        category = "authentication"
    elif status == 403:
        category = "forbidden"
    elif status in (400, 422):
        category = "invalid_request"
    elif status == 429:
        category = "rate_limit"
    elif status is not None:
        category = "http_error"
    elif isinstance(exc, (httpx.TransportError, GitHubRequestError)):
        category = "transport_or_admission"
    else:
        category = "local_error"
    return ReviewPublicationDiagnostic(stage, category, type(exc).__name__, type(exc.__cause__).__name__ if exc.__cause__ is not None else "", status, endpoint)


@dataclass(frozen=True)
class IssuePublicationResult:
    """Observable outcome of publishing a native GitHub Issue review."""

    confirmed_comment_id: Optional[int]
    identity: Optional[ReviewerAppIdentity]
    outcome: GitHubRequestOutcome


@dataclass(frozen=True)
class ReviewerAppIdentity:
    """The dedicated reviewer App's own bot identity, resolved via its credentials."""

    login: str = ""
    app_id: int = 0

    def matches_login(self, candidate_login: Optional[str]) -> bool:
        """Return whether candidate_login matches this identity, ignoring '[bot]' suffix."""
        return is_same_github_login(self.login, candidate_login)


@dataclass
class _CachedToken:
    value: str = ""
    expires_at: float = 0.0
    installation_id: int | None = None


@dataclass(frozen=True)
class ReviewerMutationCredential:
    """Transient reviewer token paired with its verified durable principal."""

    token: str
    api_origin: str
    repository: str
    app_id: int
    installation_id: int
    bot_login: str


def load_reviewer_app_config(
    config_path: Optional[Path] = None,
    home: Optional[Path] = None,
    repo_name: Optional[str] = None,
) -> ReviewerAppConfig:
    """Load ``[github-app-auto-coder-reviewer]`` without reading the PEM into config."""
    base_home = home or Path.home()
    path = config_path or base_home / ".auto-coder" / "config.toml"
    try:
        with path.open("rb") as stream:
            base_data = tomllib.load(stream)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("Reviewer GitHub App configuration is unavailable or invalid") from exc
    if not isinstance(base_data, dict):
        raise ValueError("Reviewer GitHub App configuration section is invalid")

    effective_repo = repo_name if repo_name is not None else get_active_repo_name()
    if effective_repo:
        override_path_str = resolve_repo_override_path(
            effective_repo,
            override_root_dir=str(base_home / ".auto-coder"),
            filename="config.toml",
        )
        if override_path_str:
            override_path = Path(override_path_str)
            if override_path.exists():
                try:
                    with override_path.open("rb") as stream:
                        override_data = tomllib.load(stream)
                except (OSError, tomllib.TOMLDecodeError) as exc:
                    raise ValueError(f"Error loading repository configuration override from {override_path}: {exc}") from exc
                if not isinstance(override_data, dict):
                    raise ValueError(f"Repository configuration override at {override_path} must be a TOML table")
                base_data = deep_merge_config_dict(base_data, override_data)

    section = base_data.get("github-app-auto-coder-reviewer", {})
    if not isinstance(section, dict):
        raise ValueError("Reviewer GitHub App configuration section is invalid")
    app_id = str(section.get("app_id", "")).strip()
    client_id = str(section.get("client_id", "")).strip()
    if not app_id or not app_id.isdigit():
        raise ValueError("Reviewer GitHub App app_id is missing or invalid")
    private_key_path = base_home / ".auto-coder" / "auto-coder-reviewer.pem"
    if "private_key_path" in section:
        configured_path = section["private_key_path"]
        if not isinstance(configured_path, str) or not configured_path.strip():
            raise ValueError("Reviewer GitHub App private_key_path must be a non-empty path")
        configured_path = configured_path.strip()
        if configured_path.startswith("~/"):
            private_key_path = base_home / configured_path[2:]
        else:
            private_key_path = Path(configured_path)
        if not private_key_path.is_absolute():
            raise ValueError("Reviewer GitHub App private_key_path must be absolute or start with ~/")
    return ReviewerAppConfig(
        app_id=app_id,
        client_id=client_id,
        private_key_path=private_key_path,
    )


class GitHubAppReviewer:
    """A narrowly scoped client that can only resolve installations and submit reviews."""

    def __init__(
        self,
        config: ReviewerAppConfig,
        *,
        api_url: str = "https://api.github.com",
        client: Optional[httpx.Client] = None,
        clock: Callable[[], float] = time.time,
        ledger: Optional[CanonicalPRBlockerLedger] = None,
    ) -> None:
        self._config = config
        self._api_url = api_url.rstrip("/")
        base_client = client or httpx.Client(timeout=30.0)
        self._client = instrument_github_client(base_client, subsystem="reviewer-app", api_origin=self._api_url)
        self._clock = clock
        self._ledger = ledger
        self._tokens: dict[tuple[str, frozenset[tuple[str, str]]], _CachedToken] = {}
        self._identity: Optional[ReviewerAppIdentity] = None
        self._lock = threading.Lock()

    def _jwt(self) -> str:
        try:
            private_key = self._config.private_key_path.read_text(encoding="utf-8")
            now = int(self._clock())
            encoded = jwt.encode({"iat": now - 60, "exp": now + 540, "iss": self._config.app_id}, private_key, algorithm="RS256")
            register_app_quota_identity(str(encoded), self._config.app_id, "reviewer", self._api_url)
            return str(encoded)
        except Exception as exc:
            raise RuntimeError("Could not create reviewer GitHub App authentication") from exc

    def _request(self, method: str, path: str, token: str, json: Optional[dict[str, object]] = None) -> httpx.Response:
        response = self._client.request(
            method,
            f"{self._api_url}{path}",
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"},
            json=json,
        )
        response.raise_for_status()
        return response

    def _installation_token(self, repo_name: str, permissions: frozenset[tuple[str, str]]) -> str:
        with self._lock:
            cache_key = (repo_name, permissions)
            cached = self._tokens.get(cache_key)
            if cached and cached.expires_at - self._clock() > 60:
                if cached.installation_id is not None:
                    register_app_quota_identity(cached.value, self._config.app_id, "reviewer", self._api_url, cached.installation_id)
                return cached.value

            app_jwt = self._jwt()
            installation = self._request("GET", f"/repos/{repo_name}/installation", app_jwt).json()
            installation_id = installation.get("id") if isinstance(installation, dict) else None
            if not isinstance(installation_id, int):
                raise RuntimeError("Reviewer GitHub App has no installation for the repository")

            perms_dict = {k: v for k, v in permissions}
            token_data = self._request(
                "POST",
                f"/app/installations/{installation_id}/access_tokens",
                app_jwt,
                json={"permissions": perms_dict},
            ).json()
            token = token_data.get("token") if isinstance(token_data, dict) else None
            expires_at = token_data.get("expires_at") if isinstance(token_data, dict) else None
            if not isinstance(token, str) or not token or not isinstance(expires_at, str):
                raise RuntimeError("GitHub did not return a reviewer installation token")
            expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
            register_app_quota_identity(token, self._config.app_id, "reviewer", self._api_url, installation_id)
            self._tokens[cache_key] = _CachedToken(token, expiry, installation_id)
            return token

    def terminal_mutation_credential(self, repo_name: str) -> ReviewerMutationCredential:
        """Resolve a fresh approval credential without invoking semantic publication."""
        permissions = frozenset({("pull_requests", "write")})
        identity = self.get_identity()
        token = self._installation_token(repo_name, permissions)
        with self._lock:
            cached = self._tokens.get((repo_name, permissions))
            installation_id = cached.installation_id if cached is not None else None
        if installation_id is None or installation_id <= 0:
            raise RuntimeError("Reviewer GitHub App installation identity is unavailable")
        return ReviewerMutationCredential(token, self._api_url, repo_name, identity.app_id, installation_id, identity.login)

    def publish_exact_pr_review(
        self,
        repo_name: str,
        pr_number: int,
        head_sha: str,
        body: str,
        authorize_fn: Callable[[], bool],
        comments: tuple[ExactReviewComment, ...] = (),
    ) -> ReviewPublicationResult:
        """Publish an exact role-bound review body with the App identity.

        This narrow primitive is used by the two-tier effect journal.  It does
        not infer findings, cache a generic PASS, or fall back to user
        credentials.  The caller owns reservation and response reconciliation.
        """
        try:
            if not authorize_fn():
                return ReviewPublicationResult(False, "", "Review authority is no longer current")
            token = self._installation_token(repo_name, frozenset({("pull_requests", "write")}))
            current_pr = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}", token).json()
            if current_pr.get("head", {}).get("sha") != head_sha:
                return ReviewPublicationResult(False, "", "Pull request head changed after adversarial validation")
            anchored = []
            if comments:
                changed_files = self._changed_files(repo_name, pr_number, token)
                for comment in comments:
                    candidates = [path for path in changed_files if path in comment.evidence]
                    candidates.extend(path for path in changed_files if path not in candidates)
                    path = next((path for path in candidates if _first_diff_anchor(changed_files[path]) is not None), None)
                    if path is None:
                        raise ValueError("No represented diff line is available for the review thread")
                    line_match = re.search(re.escape(path) + r":(\d+)", comment.evidence)
                    line = int(line_match.group(1)) if line_match else None
                    anchored.append(self._anchored_comment(path, line, "RIGHT", None, comment.body, changed_files))
            if not authorize_fn():
                return ReviewPublicationResult(False, "", "Review authority is no longer current")
            response = self._request(
                "POST",
                f"/repos/{repo_name}/pulls/{pr_number}/reviews",
                token,
                json={"body": body, "event": "COMMENT", "commit_id": head_sha, **({"comments": anchored} if anchored else {})},
            )
            review = response.json()
            review_id = review.get("id") if isinstance(review, dict) else None
            if not isinstance(review_id, int):
                return ReviewPublicationResult(False, "", "GitHub did not return a review receipt")
            return ReviewPublicationResult(True, str(review_id), "")
        except Exception:
            logger.bind(repository=repo_name, target=str(pr_number), phase="two-tier-publication").error("Dedicated reviewer GitHub App could not publish exact review evidence")
            return ReviewPublicationResult(False, "", "Dedicated reviewer GitHub App publication outcome is uncertain")

    def find_exact_pr_review(self, repo_name: str, pr_number: int, head_sha: str, body: str, comments: tuple[ExactReviewComment, ...] = ()) -> ReviewPublicationResult:
        """Reconcile an exact review using authenticated author, head, and body."""
        try:
            identity = self.get_identity()
            token = self._installation_token(repo_name, frozenset({("pull_requests", "read")}))
            page = 1
            while True:
                response = self._request(
                    "GET",
                    f"/repos/{repo_name}/pulls/{pr_number}/reviews?per_page=100&page={page}",
                    token,
                )
                reviews = response.json()
                if not isinstance(reviews, list):
                    return ReviewPublicationResult(False, "", "GitHub did not return pull-request reviews")
                for review in reviews:
                    if not isinstance(review, dict):
                        continue
                    user = review.get("user")
                    login = user.get("login") if isinstance(user, dict) else None
                    commit_id = review.get("commit_id")
                    if identity.matches_login(login) and commit_id == head_sha and review.get("body") == body:
                        if comments:
                            published_bodies: list[str] = []
                            comment_page = 1
                            while True:
                                roots = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}/reviews/{review['id']}/comments?per_page=100&page={comment_page}", token).json()
                                if not isinstance(roots, list):
                                    raise ValueError("GitHub did not return review threads")
                                for root in roots:
                                    if not isinstance(root, dict) or not isinstance(root.get("body"), str):
                                        raise ValueError("GitHub returned an invalid review comment")
                                    if not root.get("in_reply_to_id"):
                                        published_bodies.append(root["body"])
                                if len(roots) < 100:
                                    break
                                comment_page += 1
                            if sorted(published_bodies) != sorted(comment.body for comment in comments):
                                continue
                        return ReviewPublicationResult(True, str(review.get("id", "")), "")
                if len(reviews) < 100:
                    return ReviewPublicationResult(False, "", "Exact authenticated review was not found")
                page += 1
        except Exception:
            logger.bind(repository=repo_name, target=str(pr_number), phase="two-tier-reconciliation").error("Dedicated reviewer GitHub App could not reconcile exact review evidence")
            return ReviewPublicationResult(False, "", "Exact review reconciliation is unavailable")

    def observe_authenticated_review_roots(self, repo_name: str, pr_number: int, head_sha: str) -> RootObservation:
        """List native review roots authored by the reviewer App on exactly ``head_sha``.

        A root is marked authenticated only when both its review and the root
        comment were authored by the App identity resolved from its own
        credentials. Any unreadable page makes the whole observation incomplete.
        """
        try:
            identity = self.get_identity()
            token = self._installation_token(repo_name, frozenset({("pull_requests", "read")}))
            roots: list[ObservedRoot] = []
            page = 1
            while True:
                reviews = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}/reviews?per_page=100&page={page}", token).json()
                if not isinstance(reviews, list):
                    return RootObservation(reason="GitHub did not return pull-request reviews")
                for review in reviews:
                    if not isinstance(review, dict) or not isinstance(review.get("id"), int) or review.get("commit_id") != head_sha:
                        continue
                    user = review.get("user")
                    if not identity.matches_login(user.get("login") if isinstance(user, dict) else None):
                        continue
                    for item in self._review_root_comments(repo_name, pr_number, review["id"], token):
                        comment_user = item.get("user")
                        comment_id = item.get("id")
                        body = item.get("body")
                        if item.get("in_reply_to_id") or not isinstance(comment_id, int) or not isinstance(body, str):
                            continue
                        roots.append(ObservedRoot(comment_id=comment_id, body=body, authenticated=identity.matches_login(comment_user.get("login") if isinstance(comment_user, dict) else None)))
                if len(reviews) < 100:
                    return RootObservation(roots=tuple(roots), complete=True)
                page += 1
        except Exception:
            logger.bind(repository=repo_name, target=str(pr_number), phase="two-tier-root-observation").error("Dedicated reviewer GitHub App could not observe review roots")
            return RootObservation(reason="Authenticated review-root observation is unavailable")

    def publish_issue_comment(self, repo_name: str, issue_number: int, body: str, authorize_fn: Callable[[], bool]) -> IssuePublicationResult:
        """Submit an Issue review comment, verifying exact identity and returning a detailed outcome."""
        try:
            identity = self.get_identity()
        except Exception as exc:
            # Re-wrap as GitHubRequestError for consistent outcome typing if it's not one,
            # though get_identity() typically raises RuntimeError.
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "GET", "read", "/app", repo_name, "", "normal", False),
                status=0,
                classification=GitHubApiOutcome.AUTHENTICATION_FAILURE,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.DEFINITELY_NOT_SENT,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
                message="Reviewer GitHub App identity could not be resolved",
            )
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category="authentication_failure").error("Reviewer GitHub App identity could not be resolved")
            return IssuePublicationResult(None, None, outcome)

        try:
            token = self._installation_token(repo_name, frozenset([("issues", "write")]))
        except GitHubRequestError as exc:
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=exc.outcome.classification.value).error(f"Dedicated reviewer GitHub App request failed: {exc.outcome.message}")
            return IssuePublicationResult(None, identity, exc.outcome)
        except Exception as exc:
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", "/app/installations", repo_name, "", "normal", False),
                status=0,
                classification=GitHubApiOutcome.AUTHENTICATION_FAILURE,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.DEFINITELY_NOT_SENT,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
                message="GitHub did not return a reviewer installation token",
            )
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=outcome.classification.value).error(outcome.message)
            return IssuePublicationResult(None, identity, outcome)

        try:
            authorized = authorize_fn()
        except Exception:
            authorized = False

        if not authorized:
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", f"/repos/{repo_name}/issues/{issue_number}/comments", repo_name, str(issue_number), "normal", False),
                status=0,
                classification=GitHubApiOutcome.REFUSED,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.DEFINITELY_NOT_SENT,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
                message="Publication check refused authorization before sending",
            )
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=outcome.classification.value).error(outcome.message)
            return IssuePublicationResult(None, identity, outcome)

        try:
            response = self._request(
                "POST",
                f"/repos/{repo_name}/issues/{issue_number}/comments",
                token,
                json={"body": body},
            )
        except GitHubRequestError as exc:
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=exc.outcome.classification.value).error(f"Dedicated reviewer GitHub App request failed: {exc.outcome.message}")
            return IssuePublicationResult(None, identity, exc.outcome)
        except Exception as exc:
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", f"/repos/{repo_name}/issues/{issue_number}/comments", repo_name, str(issue_number), "normal", False),
                status=0,
                classification=GitHubApiOutcome.TRANSPORT_FAILURE,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.INDETERMINATE,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
                message="Transport failure during Issue comment POST",
            )
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=outcome.classification.value).error(outcome.message)
            return IssuePublicationResult(None, identity, outcome)

        data = response.json()
        if not isinstance(data, dict):
            # Treat as unconfirmed
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", f"/repos/{repo_name}/issues/{issue_number}/comments", repo_name, str(issue_number), "normal", False),
                status=response.status_code,
                classification=GitHubApiOutcome.REMOTE_ERROR,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
                message="Invalid JSON response",
            )
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=outcome.classification.value).error(outcome.message)
            return IssuePublicationResult(None, identity, outcome)

        comment_id = data.get("id")
        issue_url = str(data.get("issue_url", ""))
        returned_body = str(data.get("body", ""))
        user = data.get("user")
        user_login = user.get("login") if isinstance(user, dict) else None

        via_app = data.get("performed_via_github_app")
        via_app_id = via_app.get("id") if isinstance(via_app, dict) else None

        if not isinstance(comment_id, int) or comment_id <= 0:
            confirmed = False
        elif issue_url != f"{self._api_url}/repos/{repo_name}/issues/{issue_number}":
            confirmed = False
        elif returned_body != body:
            confirmed = False
        elif not identity.matches_login(user_login):
            confirmed = False
        elif via_app is not None and via_app_id != identity.app_id:
            confirmed = False
        else:
            confirmed = True

        if confirmed:
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", f"/repos/{repo_name}/issues/{issue_number}/comments", repo_name, str(issue_number), "normal", False),
                status=response.status_code,
                classification=GitHubApiOutcome.SUCCESS,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
            )
            return IssuePublicationResult(comment_id, identity, outcome)
        else:
            outcome = GitHubRequestOutcome(
                context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", f"/repos/{repo_name}/issues/{issue_number}/comments", repo_name, str(issue_number), "normal", False),
                status=response.status_code,
                classification=GitHubApiOutcome.REMOTE_ERROR,
                provenance=RequestProvenance.NETWORK,
                delivery=DeliveryCertainty.HTTP_RESPONSE_RECEIVED,
                metadata=GitHubResponseMetadata(),
                elapsed_ms=0.0,
                message="Comment response identity or target mismatch",
            )
            logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category=outcome.classification.value).error(outcome.message)
            return IssuePublicationResult(None, identity, outcome)

    def get_identity(self) -> ReviewerAppIdentity:
        """Resolve the reviewer App's own bot login/id from its own credentials.

        This is deliberately independent of any string configured by the
        caller: the login is only accepted if the App's private key can
        authenticate a JWT and GitHub resolves that JWT's `/app` identity,
        so a lookalike review cannot be mistaken for an authoritative one.
        """
        with self._lock:
            if self._identity is not None:
                return self._identity
            app_jwt = self._jwt()
            info = self._request("GET", "/app", app_jwt).json()
            slug = info.get("slug") if isinstance(info, dict) else None
            app_id = info.get("id") if isinstance(info, dict) else None
            if not isinstance(slug, str) or not slug or not isinstance(app_id, int):
                raise RuntimeError("Reviewer GitHub App identity could not be resolved")
            if str(app_id) != str(self._config.app_id):
                raise RuntimeError("Reviewer GitHub App identity could not be resolved")
            identity = ReviewerAppIdentity(login=f"{slug}[bot]", app_id=app_id)
            self._identity = identity
            return identity

    def publish(
        self,
        repo_name: str,
        pr_number: int,
        validated_head_sha: str,
        result: AdversarialValidationResult,
        *,
        ledger: Optional[CanonicalPRBlockerLedger] = None,
        operation_id: Optional[str] = None,
        expected_ledger_revision: Optional[int] = None,
        approval_authority: Optional[Callable[[], str]] = None,
        new_effect_authorizer: Optional[Callable[[], str]] = None,
    ) -> ReviewPublicationResult:
        """Submit a native review, failing closed on auth, head races, or API errors.

        ``approval_authority`` is consulted immediately before an APPROVE
        request can be transmitted and returns an empty string while approval
        remains authorized, otherwise the refusal reason.
        """
        event = "APPROVE" if result.allows_auto_merge else "REQUEST_CHANGES" if result.needs_fix or result.needs_tests else "COMMENT"
        stage = "installation_token"
        effect_entered = False
        try:
            if event == "APPROVE":
                from .github_controller_auth import require_distinct_reviewer_app

                stage = "role_composition"
                require_distinct_reviewer_app(repo_name, int(self._config.app_id))
                stage = "installation_token"
            token = self._installation_token(repo_name, frozenset([("pull_requests", "write")]))
            stage = "head_confirmation"
            current_pr = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}", token).json()
            current_sha = current_pr.get("head", {}).get("sha") if isinstance(current_pr, dict) else None
            if not validated_head_sha or current_sha != validated_head_sha:
                return ReviewPublicationResult(False, event, "Pull request head changed after adversarial validation", definitely_not_sent=True)

            stage = "retained_publication_reconciliation"
            effective_ledger = ledger if ledger is not None else self._ledger
            if effective_ledger is not None:
                pending = effective_ledger.get_pending_publication_intents(self._api_url, repo_name, pr_number)
                for retained in pending:
                    recovered = self._recover_publication_intent(repo_name, pr_number, retained.intent_id, retained.blocker_ids, token, effective_ledger)
                    if not recovered.success:
                        return recovered
            comments: list[dict[str, object]] = []
            file_level_clarification: Optional[dict[str, object]] = None
            unrooted_findings: list[AdversarialValidationFinding] = list(result.findings)
            unrooted_finding_blockers: list[str] = []
            unrooted_gaps: list[TestOracleGap] = list(result.open_test_oracle_gaps)
            unrooted_blocker_ids: list[str] = []
            finding_blockers: dict[int, str] = {}
            gap_blockers: dict[str, str] = {}
            reconciled_snapshot: Optional[BlockerLedgerSnapshot] = None

            if effective_ledger is not None:
                stage = "historical_review_comments"
                comments_raw: list[dict[str, object]] = []
                page = 1
                try:
                    while True:
                        page_resp = self._request(
                            "GET",
                            f"/repos/{repo_name}/pulls/{pr_number}/comments?per_page=100&page={page}",
                            token,
                        ).json()
                        if not isinstance(page_resp, list):
                            raise RuntimeError("GitHub did not return pull-request review comments")
                        comments_raw.extend(item for item in page_resp if isinstance(item, dict))
                        if len(page_resp) < 100:
                            break
                        page += 1
                except Exception as exc:
                    try:
                        snap = effective_ledger.get_snapshot(self._api_url, repo_name, pr_number, require_retained_state=True)
                        if snap.get_open_blockers():
                            return ReviewPublicationResult(False, event, f"Previous root comments unavailable; reconciliation pending ({exc})", definitely_not_sent=True)
                    except Exception:
                        pass
                    raise

                stage = "reviewer_identity"
                identity = self.get_identity()
                hist_parse = parse_historical_pr_review_roots(
                    comments_raw,
                    reviewer_identity=identity,
                    repo_name=repo_name,
                    pr_number=pr_number,
                )

                stage = "contract_reconciliation"
                reconciliation = reconcile_pr_findings_before_publication(
                    effective_ledger,
                    self._api_url,
                    repo_name,
                    pr_number,
                    issue_number=0,
                    head_sha=validated_head_sha,
                    base_sha=result.correction_reference_context.base_sha if result.correction_reference_context is not None else "",
                    val_result=result,
                    historical_parse=hist_parse,
                    attempt_id=result.attempt_id,
                    expected_ledger_revision=expected_ledger_revision,
                )
                if reconciliation.is_ambiguous:
                    return ReviewPublicationResult(False, event, f"Unresolved association ambiguity: {reconciliation.ambiguity_reason}", definitely_not_sent=True)

                reconciled_snapshot = reconciliation.snapshot
                unrooted_findings = list(reconciliation.unrooted_findings)
                unrooted_finding_blockers = list(reconciliation.unrooted_finding_blockers)
                unrooted_gaps = list(reconciliation.unrooted_gaps)
                unrooted_blocker_ids = list(reconciliation.unrooted_blocker_ids)
                gap_blockers = dict(reconciliation.blocker_for_gap)
            elif result.open_test_oracle_gaps:
                published_gap_ids = self._published_test_oracle_gap_ids(repo_name, pr_number, token)
                unrooted_gaps = [gap for gap in result.open_test_oracle_gaps if gap.gap_id not in published_gap_ids]

            stage = "review_payload"
            gaps_to_publish = unrooted_gaps

            if unrooted_findings or unrooted_gaps or (result.unexplained_changes and result.publish_clarification_thread):
                changed_files = self._changed_files(repo_name, pr_number, token)
                blocker_comments: list[tuple[dict[str, object], Optional[str]]] = []
                for idx, finding in enumerate(unrooted_findings):
                    bid = unrooted_finding_blockers[idx] if idx < len(unrooted_finding_blockers) else None
                    blocker_comments.append((self._finding_comment(finding, changed_files, blocker_id=bid), bid))
                for gap in gaps_to_publish:
                    bid = gap_blockers.get(gap.gap_id)
                    blocker_comments.append((self._test_oracle_gap_comment(gap, changed_files, blocker_id=bid), bid))
                roots_by_blocker: dict[str, dict[str, object]] = {}
                for comment, bid in blocker_comments:
                    if bid is not None and bid in roots_by_blocker:
                        # Equivalent observations share one root, retaining every
                        # finding section and its evidence in the submitted body.
                        root = roots_by_blocker[bid]
                        root["body"] = f"{root['body']}\n\n---\n\n{comment['body']}"
                    else:
                        comments.append(comment)
                        if bid is not None:
                            roots_by_blocker[bid] = comment
                if result.unexplained_changes and result.publish_clarification_thread:
                    clarification_body = format_change_provenance_clarification(result.unexplained_changes)
                    unexplained_paths = [path for item in result.unexplained_changes for path in item.paths if path in changed_files]
                    anchor = next(
                        ((path, diff_anchor) for path in unexplained_paths for diff_anchor in [_first_diff_anchor(changed_files[path])] if diff_anchor is not None),
                        None,
                    )
                    if anchor is not None:
                        anchor_path, (anchor_line, anchor_side) = anchor
                        comments.append({"path": anchor_path, "body": clarification_body, "line": anchor_line, "side": anchor_side})
                    elif unexplained_paths:
                        file_level_clarification = {
                            "path": unexplained_paths[0],
                            "body": clarification_body,
                            "commit_id": validated_head_sha,
                            "subject_type": "file",
                        }
                    else:
                        raise ValueError("Change-provenance clarification must reference a changed file")

            intent_id = operation_id or f"pub_{repo_name.replace('/', '_')}_{pr_number}_{validated_head_sha[:10]}_{uuid.uuid4().hex[:6]}"
            review_body = format_adversarial_review_summary(
                result,
                validated_head_sha,
                attached_test_oracle_gap_count=sum("### Auto-Coder material test-oracle gap" in str(comment["body"]) for comment in comments),
                attached_finding_count=sum("### Auto-Coder adversarial finding" in str(comment["body"]) for comment in comments),
            )
            comments_json = json.dumps(comments, sort_keys=True, separators=(",", ":"))
            if new_effect_authorizer is not None:
                refusal = self._approval_refusal(new_effect_authorizer)
                if refusal:
                    return ReviewPublicationResult(False, event, refusal, policy_refusal=True, definitely_not_sent=not effect_entered)
            if effective_ledger is not None and unrooted_blocker_ids and reconciled_snapshot:
                try:
                    # Native observation alone is not validated scope. Enroll
                    # only future invocations with a matching typed base context.
                    context = result.correction_reference_context
                    base_metadata = current_pr.get("base") if isinstance(current_pr, dict) else None
                    native_base = base_metadata.get("sha") if isinstance(base_metadata, dict) else None
                    validated_base = (
                        context.base_sha
                        if context is not None
                        and context.api_origin.rstrip("/") == self._api_url.rstrip("/")
                        and (context.repository, context.pr_number, context.head_sha) == (repo_name, pr_number, validated_head_sha)
                        and isinstance(context.base_sha, str)
                        and context.base_sha
                        and context.base_sha == native_base
                        else ""
                    )
                    source_provenance = PublicationSourceProvenance(publisher_app_id=identity.app_id, publisher_login=identity.login, head_sha=validated_head_sha, base_sha=validated_base) if validated_base else None
                    from .ordinary_source_birth import record_publication_intent

                    record_publication_intent(
                        effective_ledger,
                        context,
                        current_pr,
                        api_origin=self._api_url,
                        repository=repo_name,
                        pr_number=pr_number,
                        intent_id=intent_id,
                        expected_ledger_revision=reconciled_snapshot.ledger_revision,
                        blocker_ids=unrooted_blocker_ids,
                        destination_repo=repo_name,
                        destination_pr=pr_number,
                        reviewed_head_sha=validated_head_sha,
                        reviewed_base_sha=validated_base,
                        review_attempt_id=result.attempt_id,
                        submitted_event=event,
                        submitted_body=review_body,
                        submitted_comments_json=comments_json,
                        source_provenance=source_provenance,
                    )
                except (PublicationContentionError, StaleLedgerRevisionError) as exc:
                    return ReviewPublicationResult(False, event, f"Publication authority refused: {exc}", definitely_not_sent=True)

            if event == "APPROVE" and approval_authority is not None:
                refusal = self._approval_refusal(approval_authority)
                if refusal:
                    if effective_ledger is not None and unrooted_blocker_ids:
                        effective_ledger.reject_publication_intent(self._api_url, repo_name, pr_number, intent_id, reason=refusal)
                    return ReviewPublicationResult(False, event, refusal, policy_refusal=True, definitely_not_sent=not effect_entered)

            def new_effect_refusal() -> Optional[ReviewPublicationResult]:
                if new_effect_authorizer is None:
                    return None
                refusal = self._approval_refusal(new_effect_authorizer)
                if not refusal:
                    return None
                if effective_ledger is not None and unrooted_blocker_ids:
                    effective_ledger.reject_publication_intent(self._api_url, repo_name, pr_number, intent_id, reason=refusal)
                return ReviewPublicationResult(False, event, refusal, policy_refusal=True, definitely_not_sent=not effect_entered)

            # A standalone file-level review comment is the only supported REST
            # shape when no changed file exposes a represented diff line. Create
            # it before the durable verdict so a failed comment request cannot
            # leave a saved same-SHA result that suppresses the required thread.
            if file_level_clarification is not None:
                refused = new_effect_refusal()
                if refused is not None:
                    return refused
                stage = "clarification_publication"
                effect_entered = True
                response = self._request(
                    "POST",
                    f"/repos/{repo_name}/pulls/{pr_number}/comments",
                    token,
                    json=file_level_clarification,
                )
            refused = new_effect_refusal()
            if refused is not None:
                return refused
            if event == "APPROVE":
                from .issue_destination import require_review_destination

                try:
                    require_review_destination(repo_name, pr_number, validated_head_sha, lambda: self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}", token).json())
                except ValueError as exc:
                    if effective_ledger is not None and unrooted_blocker_ids:
                        effective_ledger.reject_publication_intent(self._api_url, repo_name, pr_number, intent_id, reason=str(exc))
                    return ReviewPublicationResult(False, event, str(exc), policy_refusal=True, definitely_not_sent=not effect_entered)
            diagnostic_key = None
            # The ordinary publication path already resolved this App via /app.
            # Bind only standalone diagnostics, never reviews creating threads.
            ordinary_error = result.result.strip().upper() == "ERROR" and result.attempt_id and not result.local_repair_generation_id
            if effective_ledger is not None and ordinary_error and event == "COMMENT" and not comments and file_level_clarification is None:
                diagnostic_key = prepare_diagnostic(repo_name, pr_number, validated_head_sha, identity.login, review_body)
            stage = "review_publication"
            effect_entered = True
            try:
                response = self._request(
                    "POST",
                    f"/repos/{repo_name}/pulls/{pr_number}/reviews",
                    token,
                    json={
                        "body": review_body,
                        "event": event,
                        "commit_id": validated_head_sha,
                        **({"comments": comments} if comments else {}),
                    },
                )
            except (GitHubRequestError, httpx.HTTPStatusError) as exc:
                status = exc.outcome.status if isinstance(exc, GitHubRequestError) else exc.response.status_code
                unsent = isinstance(exc, GitHubRequestError) and exc.outcome.delivery == DeliveryCertainty.DEFINITELY_NOT_SENT
                if diagnostic_key is not None and (unsent or status in {400, 401, 403, 404, 422}):
                    reject_diagnostic(diagnostic_key)
                if isinstance(exc, GitHubRequestError) and effective_ledger is not None and unrooted_blocker_ids:
                    if exc.outcome.status in {400, 422, 401, 403}:
                        effective_ledger.reject_publication_intent(
                            self._api_url,
                            repo_name,
                            pr_number,
                            intent_id,
                            reason=exc.outcome.message or "Request failed",
                        )
                raise

            if diagnostic_key is not None:
                try:
                    receipt = response.json()
                    if isinstance(receipt, dict):
                        confirm_diagnostic(diagnostic_key, receipt.get("id"))
                except ValueError:
                    logger.warning("Native diagnostic review response was unreadable")

            if effective_ledger is not None and unrooted_blocker_ids:
                stage = "receipt_reconciliation"
                response_data = response.json()
                review_id = response_data.get("id") if isinstance(response_data, dict) else None
                if isinstance(review_id, int) and review_id > 0:
                    effective_ledger.record_publication_acceptance(self._api_url, repo_name, pr_number, intent_id, review_id)
                recovered = self._recover_publication_intent(repo_name, pr_number, intent_id, tuple(unrooted_blocker_ids), token, effective_ledger)
                if not recovered.success:
                    return recovered

            for disposition in result.thread_dispositions:
                root_comment_id = result.provenance_thread_comment_ids.get(disposition.thread_id)
                if disposition.status == "ADDRESSED" or root_comment_id is None:
                    continue
                if new_effect_authorizer is not None and self._approval_refusal(new_effect_authorizer):
                    break
                try:
                    self._request(
                        "POST",
                        f"/repos/{repo_name}/pulls/{pr_number}/comments/{root_comment_id}/replies",
                        token,
                        json={"body": format_change_provenance_disposition(disposition, validated_head_sha)},
                    )
                except Exception:
                    # The App-authored authoritative review above already carries
                    # the same concrete rationale/evidence. Never fall back to the
                    # ordinary GitHub credential for reviewer output.
                    logger.bind(repository=repo_name, target=str(pr_number), phase="publication").error(f"Dedicated reviewer GitHub App could not reply to provenance thread {disposition.thread_id}")
            return ReviewPublicationResult(True, event, "")
        except Exception as exc:
            # Never log exception text, causes, headers, URLs, or response bodies.
            diagnostic = _publication_diagnostic(exc, stage)
            logger.bind(repository=repo_name, target=str(pr_number), phase="publication", reviewer_publication=asdict(diagnostic)).error(
                "Dedicated reviewer GitHub App could not publish the adversarial verdict (stage={}, category={}, exception_type={}, cause_type={}, http_status={}, endpoint={})",
                diagnostic.stage,
                diagnostic.category,
                diagnostic.exception_type,
                diagnostic.cause_type,
                diagnostic.http_status,
                diagnostic.endpoint,
            )
            return ReviewPublicationResult(False, event, "Dedicated reviewer GitHub App publication failed", definitely_not_sent=not effect_entered)

    @staticmethod
    def _approval_refusal(approval_authority: Callable[[], str]) -> str:
        """Fail closed: an unavailable authority check refuses approval."""
        try:
            return approval_authority()
        except Exception as exc:
            return f"Approval authority could not be confirmed: {type(exc).__name__}"

    def _recover_publication_intent(
        self,
        repo_name: str,
        pr_number: int,
        intent_id: str,
        blocker_ids: tuple[str, ...],
        token: str,
        ledger: CanonicalPRBlockerLedger,
    ) -> ReviewPublicationResult:
        """Confirm an accepted review and bind every authenticated root by identity."""
        event, body, comments_json, review_id = ledger.get_publication_recovery_payload(self._api_url, repo_name, pr_number, intent_id)
        identity = self.get_identity()
        try:
            retained = ledger.get_publication_intent(self._api_url, repo_name, pr_number, intent_id)
            if retained is None:
                return ReviewPublicationResult(False, event, "Publication operation is no longer retained")
            expected_state = {"APPROVE": "APPROVED", "REQUEST_CHANGES": "CHANGES_REQUESTED", "COMMENT": "COMMENTED"}.get(event)
            discovered_roots: Optional[list[dict[str, object]]] = None
            if review_id is None:
                page = 1
                matches: list[tuple[int, Optional[list[dict[str, object]]]]] = []
                while True:
                    data = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}/reviews?per_page=100&page={page}", token).json()
                    if not isinstance(data, list):
                        raise RuntimeError("GitHub did not return pull-request reviews")
                    for review in data:
                        if not isinstance(review, dict) or (body and review.get("body", "") != body):
                            continue
                        author = review.get("user")
                        rid = review.get("id")
                        commit_id = review.get("commit_id")
                        if not (
                            isinstance(rid, int)
                            and rid > 0
                            and isinstance(author, dict)
                            and identity.matches_login(author.get("login") if isinstance(author.get("login"), str) else None)
                            and commit_id == retained.reviewed_head_sha
                            and (expected_state is None or review.get("state") == expected_state)
                        ):
                            continue
                        if body:
                            matches.append((rid, None))
                            continue
                        candidate_roots = self._review_root_comments(repo_name, pr_number, rid, token)
                        associations, conflicts = self._publication_root_associations(candidate_roots, identity, repo_name, pr_number, blocker_ids, ledger, self._api_url)
                        if not conflicts and set(associations) == set(blocker_ids):
                            matches.append((rid, candidate_roots))
                    if len(data) < 100:
                        break
                    page += 1
                unique_matches = {item[0]: item[1] for item in matches}
                if len(unique_matches) != 1:
                    return ReviewPublicationResult(False, event, "Publication accepted state is unresolved; exact native review is unavailable or ambiguous", pending_receipt=True)
                review_id, discovered_roots = next(iter(unique_matches.items()))
                ledger.record_publication_acceptance(self._api_url, repo_name, pr_number, intent_id, review_id)

            review = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}/reviews/{review_id}", token).json()
            review_author = review.get("user") if isinstance(review, dict) else None
            review_commit = review.get("commit_id") if isinstance(review, dict) else None
            if (
                not isinstance(review, dict)
                or review.get("id") != review_id
                or (body and review.get("body", "") != body)
                or not isinstance(review_author, dict)
                or not identity.matches_login(review_author.get("login") if isinstance(review_author.get("login"), str) else None)
                or review_commit != retained.reviewed_head_sha
                or (expected_state is not None and review.get("state") != expected_state)
            ):
                return ReviewPublicationResult(False, event, "Publication review receipt does not match the retained target, author, payload, or head")

            roots = discovered_roots or self._review_root_comments(repo_name, pr_number, review_id, token)
            associations, conflicts = self._publication_root_associations(roots, identity, repo_name, pr_number, blocker_ids, ledger, self._api_url)
            if conflicts or set(associations) != set(blocker_ids):
                return ReviewPublicationResult(False, event, "Publication root association is incomplete or conflicting")
            if comments_json != "[]" and not self._root_payloads_match(comments_json, roots, associations, reviewed_head_sha=retained.reviewed_head_sha):
                return ReviewPublicationResult(False, event, "Publication root payload does not match the retained request")
            source = self._confirmed_source_provenance(retained.source_provenance, identity, review, roots, associations)
            from .ordinary_source_birth import confirm_publication_intent

            confirm_publication_intent(
                ledger,
                lambda: self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}", token).json(),
                api_origin=self._api_url,
                repository=repo_name,
                pr_number=pr_number,
                intent_id=intent_id,
                confirmed_root_aliases=tuple(sorted(associations.items())),
                evidence=f"review:{review_id}",
                source_provenance=source,
            )
            return ReviewPublicationResult(True, event, "")
        except Exception:
            return ReviewPublicationResult(False, event, f"Publication root reconciliation is pending for operation {intent_id}", pending_receipt=True)

    @staticmethod
    def _confirmed_source_provenance(seed, identity, review, roots, associations) -> Optional[PublicationSourceProvenance]:
        """Capture optional trust only from the publisher's authenticated reads."""
        import hashlib

        try:
            if seed is None or not seed.base_sha or (seed.publisher_app_id, seed.publisher_login) != (identity.app_id, identity.login):
                return None
            author = review.get("user") or {}
            if type(author.get("id")) is not int or author["id"] <= 0 or type(review.get("id")) is not int or review["id"] <= 0:
                return None
            source = replace(seed, review_id=review["id"], author_id=author["id"])
            revision = source.native_review_revision(review)
            retained_roots = []
            for blocker, root_id in sorted(associations.items()):
                matches = [root for root in roots if root.get("id") == root_id]
                if len(matches) != 1 or type(root_id) is not int or root_id <= 0:
                    return None
                root = matches[0]
                actor = root.get("user") or {}
                if (
                    root.get("pull_request_review_id") != source.review_id
                    or root.get("commit_id") != source.head_sha
                    or root.get("in_reply_to_id") is not None
                    or (actor.get("id"), actor.get("login"), actor.get("type")) != (source.author_id, source.publisher_login, "Bot")
                    or not root.get("created_at")
                    or not root.get("updated_at")
                    or not isinstance(root["created_at"], str)
                    or not isinstance(root["updated_at"], str)
                    or not isinstance(root.get("body"), str)
                ):
                    return None
                retained_roots.append(NativePublicationRoot(blocker, root_id, source.author_id, root["created_at"], root["updated_at"], hashlib.sha256(root["body"].encode()).hexdigest()))
            return replace(source, review_revision=revision, roots=tuple(retained_roots))
        except (KeyError, TypeError, ValueError, AttributeError):
            return None

    def _review_root_comments(self, repo_name: str, pr_number: int, review_id: int, token: str) -> list[dict[str, object]]:
        roots: list[dict[str, object]] = []
        page = 1
        while True:
            data = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}/reviews/{review_id}/comments?per_page=100&page={page}", token).json()
            if not isinstance(data, list):
                raise RuntimeError("GitHub did not return review comments")
            for item in data:
                if not isinstance(item, dict):
                    continue
                item_review_id = item.get("pull_request_review_id")
                if item_review_id is not None and item_review_id != review_id:
                    raise RuntimeError("Review-specific comment response contained another review")
                # The review-specific endpoint can omit modern diff anchors even
                # when the individual comment endpoint retains them.
                if ("position" in item or "line" in item or "side" in item) and any(item.get(field) is None for field in ("line", "side")):
                    comment_id = item.get("id")
                    if not isinstance(comment_id, int) or comment_id <= 0:
                        raise RuntimeError("Review comment is missing its native identity")
                    detail = self._request("GET", f"/repos/{repo_name}/pulls/comments/{comment_id}", token).json()
                    if not isinstance(detail, dict) or detail.get("id") != comment_id or detail.get("pull_request_review_id") != review_id or any(detail.get(field) != item.get(field) for field in ("body", "path", "in_reply_to_id")):
                        raise RuntimeError("Individual comment receipt does not match the review root")
                    item = detail
                roots.append(item)
            if len(data) < 100:
                return roots
            page += 1

    @staticmethod
    def _publication_root_associations(roots: list[dict[str, object]], identity: ReviewerAppIdentity, repo_name: str, pr_number: int, blocker_ids: tuple[str, ...], ledger: CanonicalPRBlockerLedger, api_origin: str) -> tuple[dict[str, int], set[str]]:
        parsed = parse_historical_pr_review_roots(roots, reviewer_identity=identity, repo_name=repo_name, pr_number=pr_number)
        associations: dict[str, int] = {}
        conflicts: set[str] = set()
        snapshot = ledger.get_snapshot(api_origin, repo_name, pr_number, require_retained_state=True)
        declarations_by_root: dict[int, set[str]] = {}
        for correction in parsed.corrections:
            if correction.blocker_id:
                declarations_by_root.setdefault(correction.comment_id, set()).add(correction.blocker_id)
        for correction in parsed.corrections:
            if correction.blocker_identity_conflict:
                conflicts.update(correction.blocker_identity_conflict)
            if correction.blocker_id in blocker_ids:
                retained_owners = {blocker.blocker_id for blocker in snapshot.get_blockers_for_alias("github_root_comment", str(correction.comment_id))}
                if retained_owners - declarations_by_root.get(correction.comment_id, set()):
                    conflicts.add(correction.blocker_id)
                    continue
                old = associations.get(correction.blocker_id)
                if old is not None and old != correction.comment_id:
                    conflicts.add(correction.blocker_id)
                associations[correction.blocker_id] = correction.comment_id
        return associations, conflicts

    @staticmethod
    def _root_payloads_match(comments_json: str, roots: list[dict[str, object]], associations: dict[str, int], *, reviewed_head_sha: str) -> bool:
        try:
            intended = json.loads(comments_json)
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(intended, list):
            return False
        roots_by_id = {root.get("id"): root for root in roots}
        marker = re.compile(r"^\s*Blocker identity:\s*`?([A-Za-z0-9_-]+)`?\s*$", re.MULTILINE)
        expected_by_blocker: dict[str, dict[str, object]] = {}
        for comment in intended:
            if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
                return False
            match = marker.search(comment["body"])
            if match:
                expected_by_blocker[match.group(1)] = comment
        if set(expected_by_blocker) != set(associations):
            return False
        for blocker_id, root_id in associations.items():
            actual = roots_by_id.get(root_id)
            expected = expected_by_blocker[blocker_id]
            if not isinstance(actual, dict):
                return False
            original_commit = actual.get("original_commit_id")
            if original_commit is not None and original_commit != reviewed_head_sha:
                return False
            # GitHub relocates current anchors after later commits. The receipt's
            # original coordinates remain bound to the reviewed commit.
            relocated = actual.get("commit_id") is not None and actual.get("commit_id") != reviewed_head_sha
            if relocated and original_commit != reviewed_head_sha:
                return False
            for field in ("body", "path", "line", "side", "start_line", "start_side"):
                actual_field = field
                if field in {"line", "start_line"} and original_commit == reviewed_head_sha:
                    original_field = f"original_{field}"
                    if original_field in actual or relocated:
                        actual_field = original_field
                if field in expected and actual.get(actual_field) != expected[field]:
                    return False
        return True

    def _changed_files(self, repo_name: str, pr_number: int, token: str) -> dict[str, object]:
        changed_files: dict[str, object] = {}
        page = 1
        while True:
            files_response = self._request("GET", f"/repos/{repo_name}/pulls/{pr_number}/files?per_page=100&page={page}", token).json()
            if not isinstance(files_response, list):
                raise RuntimeError("GitHub did not return changed files")
            changed_files.update({item["filename"]: item.get("patch", "") for item in files_response if isinstance(item, dict) and isinstance(item.get("filename"), str)})
            if len(files_response) < 100:
                return changed_files
            page += 1

    def _published_test_oracle_gap_ids(self, repo_name: str, pr_number: int, token: str) -> set[str]:
        """Return stable gap identities that already have a root review thread."""
        published: set[str] = set()
        page = 1
        marker = re.compile(r"^Gap identity: `([^`]+)`$", re.MULTILINE)
        while True:
            comments = self._request(
                "GET",
                f"/repos/{repo_name}/pulls/{pr_number}/comments?per_page=100&page={page}",
                token,
            ).json()
            if not isinstance(comments, list):
                raise RuntimeError("GitHub did not return pull-request review comments")
            for comment in comments:
                body = comment.get("body", "") if isinstance(comment, dict) else ""
                if isinstance(body, str):
                    match = marker.search(body)
                    if match:
                        published.add(match.group(1))
            if len(comments) < 100:
                return published
            page += 1

    @staticmethod
    def _finding_comment(
        finding: AdversarialValidationFinding,
        changed_files: dict[str, object],
        blocker_id: Optional[str] = None,
    ) -> dict[str, object]:
        """Keep the finding's source boundary separate from its transport anchor."""
        body = format_adversarial_finding_comment(finding)
        path, line, side, start_line = finding.anchor_path, finding.anchor_line, finding.anchor_side, finding.anchor_start_line
        if path and path not in changed_files:
            candidates = sorted(changed_files, key=lambda candidate: (candidate not in body, candidate))
            attachment = next(((candidate, anchor) for candidate in candidates if (anchor := _first_diff_anchor(changed_files[candidate])) is not None), None)
            if attachment is None:
                raise ValueError("No represented diff line is available for the finding's review thread")
            path, (line, side) = attachment
            start_line = None
            reported_location = finding.anchor_path
            if finding.anchor_line is not None:
                reported_location += f":{finding.anchor_line}"
            if finding.anchor_side:
                reported_location += f" ({finding.anchor_side})"
            body += (
                _REVIEW_ATTACHMENT_NOTE_START
                + "**Authoritative boundary**\n\n"
                + finding.anchor_path
                + "\n\n**Reported source location (outside this PR diff)**\n\n"
                + f"`{reported_location}`"
                + "\n\n**Review-thread attachment**\n\n"
                + f"GitHub requires a represented changed-file line for this review thread, so it is attached to `{path}`. "
                + "This attachment is for delivery only; the finding concerns the original source location above."
                + _REVIEW_ATTACHMENT_NOTE_END
            )
        if blocker_id and f"Blocker identity: `{blocker_id}`" not in body:
            body += f"\n\nBlocker identity: `{blocker_id}`"
        return GitHubAppReviewer._anchored_comment(path, line, side, start_line, body, changed_files)

    @staticmethod
    def _test_oracle_gap_comment(
        gap: TestOracleGap,
        changed_files: dict[str, object],
        blocker_id: Optional[str] = None,
    ) -> dict[str, object]:
        """Build one review thread that requests focused regression protection."""
        body = format_test_oracle_gap_comment(gap)
        if blocker_id and f"Blocker identity: `{blocker_id}`" not in body:
            body += f"\n\nBlocker identity: `{blocker_id}`"
        return GitHubAppReviewer._anchored_comment(
            gap.anchor_path,
            gap.anchor_line,
            gap.anchor_side,
            gap.anchor_start_line,
            body,
            changed_files,
        )

    @staticmethod
    def _anchored_comment(
        anchor_path: str,
        anchor_line: Optional[int],
        anchor_side: str,
        anchor_start_line: Optional[int],
        body: str,
        changed_files: dict[str, object],
    ) -> dict[str, object]:
        """Build one review comment anchored to a line accepted by nested reviews."""
        if not anchor_path or anchor_path not in changed_files:
            raise ValueError("Every actionable finding must anchor to a changed file")
        comment: dict[str, object] = {
            "path": anchor_path,
            "body": body,
        }
        side = anchor_side.strip().upper()
        patch = changed_files[anchor_path]
        valid_lines = _diff_lines(patch if isinstance(patch, str) else "", side)
        if side in {"LEFT", "RIGHT"} and anchor_line in valid_lines:
            comment.update({"line": anchor_line, "side": side})
            if anchor_start_line in valid_lines and anchor_start_line != anchor_line and anchor_start_line < anchor_line:
                comment.update({"start_line": anchor_start_line, "start_side": side})
        else:
            fallback_anchor = _first_diff_anchor(patch if isinstance(patch, str) else "")
            if fallback_anchor is None:
                raise ValueError("Every nested review comment must anchor to a represented diff line")
            line, fallback_side = fallback_anchor
            comment.update({"line": line, "side": fallback_side})
        return comment


def _diff_lines(patch: str, side: str) -> set[int]:
    """Return line numbers represented on one side of a unified diff patch."""
    import re

    represented: set[int] = set()
    old_line = new_line = 0
    for raw_line in patch.splitlines():
        match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", raw_line)
        if match:
            old_line, new_line = int(match.group(1)), int(match.group(2))
            continue
        if raw_line.startswith("\\") or not raw_line or raw_line.startswith(("---", "+++")):
            continue
        prefix = raw_line[0]
        if prefix != "+":
            if side == "LEFT":
                represented.add(old_line)
            old_line += 1
        if prefix != "-":
            if side == "RIGHT":
                represented.add(new_line)
            new_line += 1
    return represented


def _first_diff_anchor(patch: object) -> Optional[tuple[int, str]]:
    """Choose a valid nested-review anchor, preferring the current-file side."""
    if not isinstance(patch, str):
        return None
    right_lines = _diff_lines(patch, "RIGHT")
    if right_lines:
        return min(right_lines), "RIGHT"
    left_lines = _diff_lines(patch, "LEFT")
    if left_lines:
        return min(left_lines), "LEFT"
    return None


def publish_issue_review(repo_name: str, issue_number: int, body: str, authorize_fn: Callable[[], bool]) -> IssuePublicationResult:
    """Load dedicated credentials and publish an Issue comment without touching the user client."""
    try:
        reviewer = GitHubAppReviewer(load_reviewer_app_config(repo_name=repo_name))
    except Exception as exc:
        logger.bind(repository=repo_name, phase="configuration", target=str(issue_number)).error("Dedicated reviewer GitHub App configuration could not be loaded")
        outcome = GitHubRequestOutcome(
            context=GitHubRequestContext("", "", "reviewer-app", "https://api.github.com", "POST", "mutation", f"/repos/{repo_name}/issues/{issue_number}/comments", repo_name, str(issue_number), "normal", False),
            status=0,
            classification=GitHubApiOutcome.AUTHENTICATION_FAILURE,
            provenance=RequestProvenance.NETWORK,
            delivery=DeliveryCertainty.DEFINITELY_NOT_SENT,
            metadata=GitHubResponseMetadata(),
            elapsed_ms=0.0,
            message="Dedicated reviewer GitHub App configuration is unavailable",
        )
        logger.bind(repository=repo_name, target=str(issue_number), phase="publication", failure_category="authentication_failure").error("Reviewer GitHub App identity could not be resolved")
        return IssuePublicationResult(None, None, outcome)

    return reviewer.publish_issue_comment(repo_name, issue_number, body, authorize_fn)


def publish_adversarial_review(
    repo_name: str,
    pr_number: int,
    head_sha: str,
    result: AdversarialValidationResult,
    *,
    ledger: Optional[CanonicalPRBlockerLedger] = None,
    operation_id: Optional[str] = None,
    expected_ledger_revision: Optional[int] = None,
    approval_authority: Optional[Callable[[], str]] = None,
    expected_publisher: Optional[ReviewerAppIdentity] = None,
    new_effect_authorizer: Optional[Callable[[], str]] = None,
) -> ReviewPublicationResult:
    """Load dedicated credentials and publish without touching the user client."""
    try:
        effective_ledger = ledger if ledger is not None else CanonicalPRBlockerLedger()
        reviewer = GitHubAppReviewer(load_reviewer_app_config(repo_name=repo_name), ledger=effective_ledger)
        if expected_publisher is not None and reviewer.get_identity() != expected_publisher:
            return ReviewPublicationResult(False, "", "Retained ordinary publisher identity changed before transmission", policy_refusal=True, definitely_not_sent=True)
    except Exception:
        logger.bind(repository=repo_name, phase="configuration", target=str(pr_number)).error("Dedicated reviewer GitHub App configuration could not be loaded")
        return ReviewPublicationResult(False, "", "Dedicated reviewer GitHub App configuration is unavailable", definitely_not_sent=True)
    return reviewer.publish(
        repo_name,
        pr_number,
        head_sha,
        result,
        ledger=effective_ledger,
        operation_id=operation_id,
        expected_ledger_revision=expected_ledger_revision,
        approval_authority=approval_authority,
        **({"new_effect_authorizer": new_effect_authorizer} if new_effect_authorizer is not None else {}),
    )


def recover_pending_adversarial_publications(
    repo_name: str,
    pr_number: int,
    *,
    ledger: Optional[CanonicalPRBlockerLedger] = None,
) -> ReviewPublicationResult:
    """Recover retained review roots without running or publishing a semantic review."""
    effective_ledger = ledger if ledger is not None else CanonicalPRBlockerLedger()
    try:
        pending = effective_ledger.get_pending_publication_intents("https://api.github.com", repo_name, pr_number)
    except Exception:
        return ReviewPublicationResult(False, "", "Publication recovery state is unavailable")
    if not pending:
        return ReviewPublicationResult(True, "", "")
    try:
        reviewer = GitHubAppReviewer(load_reviewer_app_config(repo_name=repo_name), ledger=effective_ledger)
        token = reviewer._installation_token(repo_name, frozenset([("pull_requests", "write")]))
        for retained in pending:
            result = reviewer._recover_publication_intent(repo_name, pr_number, retained.intent_id, retained.blocker_ids, token, effective_ledger)
            if not result.success:
                return result
        return ReviewPublicationResult(True, "", "")
    except Exception:
        logger.bind(repository=repo_name, phase="publication-recovery", target=str(pr_number)).error("Dedicated reviewer GitHub App could not recover pending review roots")
        return ReviewPublicationResult(False, "", "Dedicated reviewer GitHub App publication recovery failed")


def resolve_reviewer_app_identity(repo_name: Optional[str] = None) -> ReviewerAppIdentity:
    """Resolve the dedicated reviewer App's own bot identity.

    Raises on any failure (missing config, unreachable API, malformed
    response) so merge-critical persisted-state lookups can fail closed
    instead of silently treating an unresolved identity as "no review".
    """
    reviewer = GitHubAppReviewer(load_reviewer_app_config(repo_name=repo_name))
    return reviewer.get_identity()


def resolve_reviewer_mutation_credential(repo_name: str) -> ReviewerMutationCredential:
    """Resolve the dedicated reviewer App credential for one terminal send."""
    return GitHubAppReviewer(load_reviewer_app_config(repo_name=repo_name)).terminal_mutation_credential(repo_name)
