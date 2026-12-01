# Cloud task execution abstraction

`CloudTaskClientBase`, `CloudTaskState`, and `CloudTask` provide the common
contract for supported asynchronous cloud coding tasks. The active transport
implementations are `ClaudeRoutineClient` and `CodexCloudClient`; Jules is a
retired provider and is not a transport that `CloudTaskEngine` can resolve.

`CloudTaskState` normalizes provider states to `QUEUED`, `RUNNING`, `PAUSED`,
`COMPLETED`, `FAILED`, or `UNKNOWN`. Provider clients retain responsibility for
their own start, query, continuation, follow-up, and stop operations, while the
orchestration layer consumes the shared contract without embedding
provider-specific state names.

`CloudTaskEngine` resolves only the explicitly requested supported provider and
named backend for an existing handoff. It does not discover clients, enumerate
tasks, run an automatic restart sweep, or translate an unsupported historical
provider name to another transport. Claude Routine continues to use its HTTP
routine trigger and Claude cloud continuation command. Codex Cloud continues to
use the Codex Cloud CLI for new tasks and its authenticated WHAM transport and
durable delivery journal for existing-task follow-ups.

Cloud implementation associations in `cloud.csv` persist both provider and
task/session ID. Adversarial validation resolves this durable ownership and
uses `CloudTaskClientBase.send_followup`; providerless legacy rows, ambiguous
ownership, unavailable providers, and providers without follow-up support fail
closed without probing a different provider. Historical Jules identifiers may
therefore remain readable provenance, but they do not reactivate a client.
