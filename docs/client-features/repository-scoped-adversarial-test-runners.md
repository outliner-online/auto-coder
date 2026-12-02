# Repository-scoped adversarial test runners

Adversarial reviewers can request repository tests only through typed profiles loaded from `config.toml` using the normal repository-specific override precedence. With no section configured, the effective profile is the existing Python runner (`bash scripts/test.sh`), rooted at `tests`, with pytest selectors and `all` as its aggregate selection. An explicit profile list replaces that default rather than extending it.

```toml
[[adversarial_test_runners.profiles]]
name = "outliner-env"
argv = ["bash", "scripts/run-env-tests.sh", "--isolated"]
target_root = "scripts/tests"
suffixes = [".spec.ts"]
argument_base = "scripts/tests"
selector = "vitest"
timeout = 1800
runtime_commands = ["bash", "node", "npm", "docker"]
aggregate = true
```

A target such as `scripts/tests/env-direct-runner-os-acquisition-5921b0ad.spec.ts` is resolved inside the admitted detached worktree and passed to this profile as the single argument `env-direct-runner-os-acquisition-5921b0ad.spec.ts`. Fixed argv elements are never parsed from reviewer text. Exactly one profile must be marked `aggregate`; `all` selects only that profile, never a union.

Targets must exist below exactly one configured root, match its suffix, and obey its selector semantics. Absolute paths, traversal, control syntax, ambiguous matches, unsupported selectors, invalid configuration, and missing runtime commands are non-passing protocol or capability outcomes and do not launch a substitute command. Pytest and Vitest zero-selection output uses the existing single bounded target-correction budget; an assertion failure remains observed execution evidence.

Execution evidence records the profile, requested target, complete argv, and actual Git revision. The controller verifies HEAD before and after execution and runs in the admitted worktree. The timeout is the configured process timeout; it does not promise supervision of every descendant. Docker must already be available to profiles that declare it, and bind visibility remains an operator environment constraint rather than permission to execute in another checkout. Existing exact-head CI reuse remains authoritative only under its current provenance rules.
