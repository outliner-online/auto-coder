# Versioned Issue specification artifacts

`specification_artifact` reads an implementation Issue's canonical
`changes/<issue-number>.md` file directly from a supplied full Git commit identity.
The immutable reference binds the distinct implementation and specification
repositories, positive Issue number, commit, and canonical path; repository or
path disagreement and floating revisions are not accepted as resolved contracts.
The local checkout's GitHub origin must identify the requested repository.

A successful read returns the unchanged UTF-8 document and its exact, ordered
normative requirements. Exactly one explicit Requirements section containing only
distinct, nonempty, single-line `REQ-NNN` entries is required, and any structural
error invalidates the complete artifact rather than exposing partial entries.
Markdown code blocks do not supply normative entries.

Reads inspect the named commit's regular file blob, independently of the current
checkout and newer or deleted versions. Unavailable repositories or commits,
missing or non-document entries, read errors, and invalid contracts are represented
as explicit failure causes; the reader never falls back to Issue prose, another
revision, or the working tree.
