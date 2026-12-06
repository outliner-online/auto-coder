# Dedicated specification repository bindings

Each implementation repository must explicitly configure one distinct, existing
specification repository. The normal Issue implementation admission resolves both
canonical GitHub repository identities, verifies the implementation target branch,
and uses the specification repository's verified default branch unless an explicit
target branch is configured. Missing, inaccessible, same-repository, or invalid
metadata fails closed before provider dispatch.

The new specification-artifact workflow uses
`SpecificationRepositoryAdmission` at the ordinary Issue entry before any of its
drafting or publication effects. Every ordinary Issue implementation uses this
managed-work path; missing configuration defers that work rather than falling back
to an Issue-body contract. The repository-scoped `config.toml` setting is:

```toml
[specification]
repository = "outliner-online/auto-coder-specs"
# target_branch = "main" # optional; otherwise the verified default is used
```

The example is illustrative; Auto-Coder does not create the repository, grant
permissions, or infer a companion repository. A verified pair is stored against
the managed Issue before downstream work. Restart and every retry attempt read that
immutable pair, so later configuration or default-branch changes affect only new
Issues. Ordinary independently admitted pull requests do not pass through this
Issue-only binding gate.

An authorized retry is existing work and therefore must recover its recorded pair.
If that durable record is missing or conflicting, admission defers with a diagnostic;
it never recreates the binding from current configuration.

Repository ownership is checked after GitHub resolves configured names to canonical
names and stable repository IDs. Consequently, two different configured aliases for
the same specification repository cannot assign it to different implementation
repositories. Recorded implementation names are matched case-insensitively on
restart and retry, so a casing-only variation cannot bypass the immutable binding.
When GitHub supplies a stable repository ID, admission verifies that ID before
recovering a name-matched record. Reusing a repository name for a different stable
identity therefore defers the work instead of inheriting the former repository's
specification pair.

The verified pair is also delivered to the selected implementation consumer as
explicit repository-and-branch identity. This handoff is identity evidence only:
it does not establish contract adoption, PR ownership, publication permission,
or merge authority.

Downstream work uses the recorded implementation target branch even if current
configuration later selects another branch. The Issue body remains contextual
evidence and is never promoted to a fallback implementation contract; until an
authoritative artifact consumer supplies an adopted specification, the provider
must stop rather than implement or publish from Issue-body requirements.
