# Controller App credentials for CI operations

Supported controller and CLI CI operations use the repository-bound controller
authentication provider at the actual GitHub request boundary. This includes
workflow and job observation, check observation, logs and artifacts, workflow
dispatch, the existing workflow-file repair, repair-admission reads, commit
history lookup, and explicit pending-deployment approval. Credential acquisition
or permission failure remains visible and does not fall back to a personal,
reviewer, or unauthenticated identity.

The ordinary PR handler passes that same repository-bound client through its CI
effect checkpoint. Pending CI continues to defer independently of the checkpoint,
and deployment approval remains limited to eligible waiting runs and the existing
automation authority gate.

Each request can renew an expired installation token. CI observation and
same-process deployment-effect suppression use a stable, non-secret authority
namespace containing the repository, controller principal, and effective
permission scope, so renewal alone neither discards evidence nor repeats an
effect. Different repositories, principals, or permission scopes remain
isolated.

The controller App needs Actions read for workflow, job, log, and artifact
observation; Actions write for dispatch; Checks read for check observation;
Contents write and Workflows write for the existing definitive-422 workflow
repair; and Deployments write for pending-deployment review. Existing PR and
repository metadata reads additionally require their documented read grants.
GitHub environment reviewer rules still apply: an API grant does not confer
reviewer eligibility or bypass an environment rule.

GitHub API artifact requests are authenticated, but redirects to signed
foreign-origin download URLs strip GitHub authorization. Those downloads are
not GitHub quota observations, and credentials, signed URLs, and response
payloads are not diagnostic fields. This integration does not control traffic
inside Actions jobs, increase quota, add rerun/cancel behavior, or create a
separate credential-specific request governor.

Deferred CI commit-to-PR correlation uses the strict, cache-bypassing controller
client with exactly `pull_requests:read` for the bound repository, selected again
before every page. It retains the existing shared governor and request outcomes.
App acquisition failure never becomes an anonymous lookup; clients without a
provider retain their existing static-token or anonymous behavior.

Every associated-PR Link target must retain the exact HTTPS GitHub API origin
and commit/pulls endpoint. Both the original
`/repos/{owner}/{repo}/commits/{sha}/pulls` resource and GitHub's documented
`/repositories/{positive_numeric_id}/commits/{sha}/pulls` pagination alias are
accepted. See [GitHub's pagination examples](https://docs.github.com/en/rest/using-the-rest-api/using-pagination-in-the-rest-api).
The client has no locally bound numeric repository ID and makes no additional
metadata request. An alias supplies only validated positive `page` and
`per_page` query parameters: every subsequent URL is reconstructed against the
original owner/repository resource, never sent to a Link destination verbatim.
Foreign origins, alternate resources,
fragments, malformed links, cyclic pagination and malformed PR numbers fail the
whole lookup. Partial results never complete a durable correlation obligation.
This changes neither lookup scheduling/counts nor CI watch behavior, and webhook
notifications still confer no CI or merge authority. Mocked production-client
coverage is in `tests/test_ci_commit_correlation_credentials.py`; these fixtures
do not establish live App permissions.
