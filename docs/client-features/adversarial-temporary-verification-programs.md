# Temporary verification programs for adversarial review

Ordinary adversarial review may request one focused temporary program separately
from a repository-test target. The request names a fixed controller-configured
runtime, a short purpose, exact current Requirement IDs, and bounded UTF-8 source.
It cannot supply an executable, shell command, environment, or output path.

The initial supported profile is `python`: `python3 -I`, with a 32 KiB source
limit, a 20-second monotonic elapsed-time limit, and 64 KiB returned independently
for stdout and stderr. Runtime capability reporting exposes actual executable
availability and these limits. Python starts in the admitted repository, with
the checkout on `PYTHONPATH`, so committed target code is loaded from that exact
checkout rather than an unrelated installed copy.

Repositories can replace the default through the normal application configuration
precedence with `[[adversarial_validation.temporary_program_runtimes]]`. Every
entry declares a distinct `runtime_id`, fixed command-name `executable`, fixed
`arguments`, literal source `suffix`, and positive `timeout_seconds`,
`max_source_bytes`, and `max_output_bytes`. An explicit empty array disables
temporary programs; malformed selected configuration fails closed rather than
falling back to Python.

Each execution receives a unique invocation directory and source digest. Before
launch, the controller verifies the admitted Git HEAD. The existing invocation
supervisor installs the Linux no-edit policy: only that invocation's disposable
directory is writable and the repository is protected. There is no unrestricted
fallback when the runtime, revision check, or policy is unavailable. The head is
checked again after execution and the invocation-owned directory is removed.
Nothing below `.agent-tmp` is included in corrective publication.

The supervisor deadline is absolute and is not reset by output. Evidence records
start and completion times, outcome, actual exit status, bounded output and
truncation, policy diagnostics, source digest, repository/PR/head and the current
Requirement/validation snapshots. Direct-process completion means only that the
direct process was killed when necessary and reaped; it does **not** establish
termination of detached descendants.

The result is observed experimental evidence for the guarded semantic reviewer
follow-up. A zero or nonzero exit never independently establishes PASS, VERIFIED
coverage, a production violation, test-gap closure, or publication authority.
A successful temporary experiment cannot satisfy an explicit committed-test
deliverable. Incomplete or invalidated evidence remains non-authorizing and is
not rerun automatically.

This receipt uses the existing generic adversarial-review diagnostic and trace
path. It adds no processing origin, durable stage, business outcome, or dashboard
rendering branch, so the production-to-dashboard event contract is unchanged.
