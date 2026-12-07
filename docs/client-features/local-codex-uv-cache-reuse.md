# Local Codex uv package cache reuse

Editable local Codex invocations, including controller-designated ordinary PR
reviews and Strong Audit, inherit the uv package cache selected before the
controller replaces HOME with a private invocation home. An explicit nonempty
`UV_CACHE_DIR` takes precedence; relative paths resolve from the invocation
workspace. Otherwise an absolute `XDG_CACHE_HOME` selects its `uv` subdirectory,
or the original HOME's `.cache/uv` is used. The controller creates the cache
if necessary and admits only that cache directory as an additional writable
root through the existing filesystem policy. Configure a dedicated package
cache, not a caller repository or a controller/home/workspace ancestor.

`UV_LINK_MODE=copy` keeps installed package files independent of the shared
cache: accidental edits in one virtual environment cannot mutate cached files
used by a different invocation. The invocation HOME, CODEX_HOME, TMPDIR,
repository and project virtual environment remain private. Only the package
cache is retained across calls; no provider session or project virtualenv is
shared. Separate deployments use their own configured/default caches. No-edit
Codex and other local backends retain their existing runtime policy. The
controller does not force offline mode; new locked dependencies can still be
fetched. The repository test wrapper logs the dependency sync phase and uv's
normal progress instead of suppressing it with `-q`.

The existing supervisor launch and failure diagnostics remain authoritative;
no new processing state or dashboard trace schema is introduced.
