# Cloud provider initial-instruction composition

`src/auto_coder/cloud_provider_instructions.py` defines independently
editable initial-instruction slots for the supported cloud task providers —
`claude-routine` and `codex-cloud` — and a pure
configuration/composition boundary for applying them to a raw task string.
It replaces the retired ambiguous `is_jules` template selection with an
explicit provider identity at the transport boundary.

`cloud_provider_instructions.py` itself performs no GitHub or cloud-provider
transport. `ClaudeRoutineClient.fire_routine` and
`CodexCloudClient.submit_task` call `prepare_cloud_task` with their canonical
recipient immediately before constructing the outgoing HTTP payload or CLI
argument. Their public wrappers therefore compose exactly once. Existing-task
`send_followup` calls use `operation=CONTINUATION`, which is ineligible for an
initial component. The shipped entries are empty by design, so composition is
an exact no-op unless an operator configures the selected provider's slot.

## Recovering the original task (`managed_prompts.py`)

`src/auto_coder/managed_prompts.py` is the durable side channel that makes a
composed prompt's original task recoverable after the current process (and
any in-memory state) is gone. Every successful composition at a client
boundary calls `save_managed_prompt(repo_name, task_id, prepared)`, which
records the full `PreparedCloudPrompt` (keyed by the provider's own
task/session id) under `~/.auto-coder/<repo>/managed_prompts.json`.

`recover_original_task(task_text, repo_name, task_id)` is the read side:

- A durable record, when present and valid, is authoritative — it returns
  that record's retained `original_task`, ignoring `task_text` itself.
- Absent a record, a prompt containing no managed-instruction marker is a
  genuine legacy/undecorated task and is returned unchanged.
- Absent a record, a prompt that *does* contain the marker cannot be split
  back into original task and managed component without guessing, so this
  raises `ManagedPromptRecoveryError` instead of stripping guessed text or
  resending the opaque payload as-is.

Recovery remains fail closed: a managed marker without its durable record
raises `ManagedPromptRecoveryError` rather than guessing at the original task.

## Configuration

Each provider's literal instruction text lives in `src/auto_coder/prompts.yaml`
under:

```yaml
cloud_provider_instructions:
  claude-routine:
    initial: ""
  codex-cloud:
    initial: ""
```

An equivalent flat dotted key tied to the same provider (for example, a
single top-level mapping key literally named
`"cloud_provider_instructions.codex-cloud.initial"`) is also supported and
takes precedence over the nested form whenever it is present — even when its
value is empty (which suppresses the nested entry, yielding "no component")
or invalid (a non-string flat value raises a configuration error rather than
falling back to the nested entry). This mirrors the flat-key-first precedence
`prompt_loader._traverse` already uses elsewhere in this file.

An absent entry, or a string containing only whitespace, means "no
component" — a neutral case, not an error. A present non-string value (in
either form) is a configuration error. Editing or misconfiguring one
provider's entry never changes another provider's resolved component: there
is no shared default and no fallback to a retired provider for a missing entry.

Instruction text is literal: it is composed onto the outgoing prompt as-is
and never undergoes a second `render_prompt` template substitution.

## Composition inputs and eligibility

`prepare_cloud_task(task, *, recipient, operation, no_edit, prompts_path=None)`
takes explicit inputs rather than inferring provider identity from labels,
backend names, model names, prompt contents, or the historical `is_jules`
flag:

- `recipient`: the canonical provider key. Only `"claude-routine"` and
  `"codex-cloud"` are eligible for a component; `"jules"`, `"local"`, and any
  unrecognized string always yield the original task unchanged.
- `operation`: a `CloudTaskOperation` (`NEW_TASK` or `CONTINUATION`, also
  accepted as their string values). Only `NEW_TASK` is eligible; a
  continuation on an existing session never receives the initial component.
- `no_edit`: eligibility requires this to be falsy. A no-edit call never
  receives the initial component.

## Lossless composition

For an eligible call with a non-empty resolved instruction, the result
appends exactly one Auto-Coder-owned block after the complete, unmodified
original task text:

```
<original task, byte-for-byte>

===== AUTO-CODER CLOUD PROVIDER INITIAL INSTRUCTIONS (<recipient>) =====
<instruction text>
===== END AUTO-CODER CLOUD PROVIDER INITIAL INSTRUCTIONS =====
```

The block is always appended, never prepended, so any leading YAML
frontmatter in the original task stays at the very start of the outgoing prompt.
When there is no component to add (ineligible call, or an empty/absent
entry), the outgoing prompt equals the original task exactly — no new
header, delimiter, or whitespace change.

Composition never scans the original task for the heading/marker text to
decide whether a component is "already present": a raw task that happens to
quote or discuss the heading, or contains a complete fenced copy of a
component, is inert data. It is preserved untouched, and composition still
adds its own single managed copy on top. Every composition call rebuilds
purely from the retained original task text and the freshly resolved
instruction for the current inputs — it never reuses or inspects a previous
`prepared_task`. This makes repeated composition with identical inputs
idempotent (no duplicate managed block), and makes composing for a different
recipient or a changed instruction revision replace the managed block
entirely rather than layering another one on top or retaining the former
recipient's guidance.

## Serialized representation

`PreparedCloudPrompt` is a versioned (`schema_version`), frozen dataclass
capturing `original_task`, `recipient`, `operation`, `no_edit`,
`instruction_text`, `instruction_revision` (a content hash identifying which
instruction text produced this result), and the exact `prepared_task` bytes.
`PreparedCloudPrompt.to_json()` / `restore_prepared_cloud_task(payload)`
round-trip this record losslessly in a fresh process, with no reliance on an
in-memory cache. Restoring a prepared record reproduces its captured
`prepared_task` bytes exactly; explicitly calling `prepare_cloud_task` again
with a restored record as its `task` argument re-derives a fresh
`prepared_task` from that record's retained `original_task` under whatever
`recipient`/`operation`/`no_edit`/configuration are supplied this time.
Malformed or schema-mismatched serialized payloads raise
`CloudProviderInstructionError` rather than being reinterpreted as a clean
raw task.
