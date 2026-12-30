# OpenSandbox dependency stock

A trusted operator can reuse an immutable dependency image for new
implementation assignments. Each assignment receives a private writable
layer and a fresh checkout. Never import a model workspace, a local review
stash, job data, credentials or a package cache from another assignment.
The [retained sibling rules](opensandbox-retained-merge-evidence.md) still
govern the original assignment through continuation and cleanup.

## Exact admission

Use `DependencyStockKey.from_verified_inputs` with the canonical repository,
pinned base image, preparation context digest, architecture and complete
Git input bytes. Only register the resulting image by digest after checking
build provenance, payload and qualification. Keep this catalog private to
trusted control code. `prepared_stock_image(key, verified_images)` returns
a digest only for an exact current entry. A miss requires fresh verification.
Never use a previous successful session as evidence of a match.

The existing prepared test profile opts into stock with both
`--stock-runtime-image` and `--stock-context-digest`. The control UID reads
the image-owned regular file `/opt/auto-coder/dependency-stock.json` and
reports the observed architecture. The broker compares the repository,
runtime, context and architecture before selecting the image. Its fixed
unprivileged payload uses `dependency_stock_policy` on the full admitted Git
tree before checkout. The policy covers Outliner and an offline synthetic
fixture. It rejects path-set drift, changed bytes, case collisions, gitlinks
and nonregular inputs. The broker rechecks the materialized hashes and
protects the matched files with the configured acceptance harness. Adding a
new dependency input during the turn also invalidates the stock before
acceptance.

Stock export and preflight stream Git records even when the stdout pipe
has a descriptor of 1024 or higher. Each enumeration has one 30-second
deadline, reads at most 64 KiB at a time and accepts at most 8192 bytes
per record before its delimiter. A timeout, incomplete or oversized record,
or unsuccessful Git exit fails the operation.

For an already authorized [direct successor](opensandbox-issue-implementation.md#first-repair-after-a-direct-branch-advance),
the same pack must pass both the original parent and tree checks and
the dependency inventory check against the admitted head. A mismatch
stops preparation. Stock confers no authority to resume or publish.

## Preparing Outliner stock

Only the operator runs this procedure. Begin with a clean, reviewed Linux
workload base satisfying the [broker image contract](opensandbox-operator-broker.md#provision-the-dedicated-service-and-image).
Include the protected synthetic server profile, a current verified Codex
distribution and companion, Python 3.11+ with GNU tar, Node 22 with npm/npx,
Java 21, curl, netcat, lsof, procps, which, coreutils, Chromium libraries
and fonts. Supply the Firebase CLI in this base. For example, during clean
base provisioning use the reviewed version file from the admitted commit
and run `npm install -g "firebase-tools@$(cat .firebase-tools-version)"`.
Verify the tools under `/usr/local/bin:/usr/bin:/bin` as UID 1000 and pin
the resulting platform image by digest. Recheck the latest approved Codex
release against the controller at execution. Never inherit a worker layer,
credentials, an earlier stock tree or mutable browser/emulator caches.

From Auto-Coder, set `OUTLINER` to the trusted product repository,
`REVISION` to its independently admitted full SHA and `RUNTIME` to the
resolved base reference including `@sha256:...`. This example targets
Linux x86-64. The output directory must be new.

```bash
mkdir -p .agent-tmp
ctx=$(mktemp -d .agent-tmp/stock.XXXXXXXX)/context
digest=$(uv run --locked python -m scripts.prepare_outliner_stock \
  --source "$OUTLINER" --revision "$REVISION" --runtime-image "$RUNTIME" \
  --architecture x86_64 --output "$ctx") || exit 1
cat "$ctx/dependency-stock.json"
docker buildx build --platform linux/amd64 --load --tag local/outliner-stock:candidate "$ctx"
```

Review the context before building. Only the trusted build can acquire
packages, Chromium and the Firestore and Storage emulator JARs. Use an
isolated builder with approved artifact sources and no secrets, mounts,
extra inputs or build overrides. The producer uses Git objects, independent
of dirty files and caches. It accepts the reviewed package layout and
patch-package files, the Firebase selector, the two local dprint plugin
configurations and the empty client npm configuration. It rejects other
selected inputs pending recipe review. The six npm trees include development
and optional native packages. Explicit offline patch and dprint steps replace
automatic lifecycle scripts. The shared tree links to the job's client tree,
as in Outliner's E2E setup. Playwright's locked client CLI supplies Chromium.

Expect exactly `repository` (`outliner-online/outliner`), `architecture`
(`x86_64`), `runtime_image`, `context_digest` and `manifests` (a sorted
path-to-SHA-256 map over Git blob bytes). At `cbd6269` and `0973372b`
there are 22 paths, including seven package/lock pairs, four patches and the
zero-byte `client/.npmrc`. Recompute for every admission. The context digest
covers the rendered recipe, helper, all input bytes and paths, inventory
policy and fixed executor environment. Unrelated source changes can reuse
the key. Verify clean build provenance, payload contents, ownership and
the resulting immutable image digest. Compare a fresh export with the
build context and compare its JSON byte-for-byte with the image file.
A tag or local image ID is insufficient for broker admission.

### Offline qualification

Use a fresh, egress-blocked sibling with private writable storage, no host
socket or credentials and an independently verified checkout. Keep the
existing operator-selected [protected server profile](opensandbox-operator-broker.md#prepared-tracked-test-profile)
and all its arguments, limits, synthetic environment and protected files.
Pass `--image "$IMAGE" --image-test-setup --stock-runtime-image "$RUNTIME"
--stock-context-digest "$digest"` using the verified candidate digest.
Record both UID 1000 helper invocations within 45 seconds each, unchanged
snapshots, and the actual protected server test results. Keep the operator's exact
server file list and synthetic test-only settings. For example, the offline
stock qualification used the following command in the disposable copy.

```bash
SERVER_TEST_FILES_ONLY=1 bash scripts/run-server-test-command.sh \
  tests/schedule-row-validation.test.ts tests/cloudflared-config.test.ts
```

This example grants no test selection authority. A stale lock,
patch, selector, runtime, architecture or context must fail before model
entry. Exercise two independent siblings, change one client executable
in one, check the other's bytes and verify reset restores the original.
Confirm independent teardown and absence of residue.

Run the following in Bash as the workload user in a disposable copy of
the admitted source inside the sibling. Use a fresh private HOME and TMPDIR.
For implementation work, run builds and services outside the collected
checkout because the product writes environment files, build output,
formatting changes and logs. Include current edits in the copy. The broker
describes the disposable-copy workflow in the prepared Outliner profile
and sets these cache paths and offline npm for the verified Outliner executor
even with a new HOME. The explicit exports also support standalone rehearsal.
Provide one authorized relative `SPEC` and its Chromium `PROJECT` explicitly.

```bash
set -eu
: "${SPEC:?provide client/e2e/...spec.ts}" "${PROJECT:?provide the Playwright project}"
export PATH=/usr/local/bin:/usr/bin:/bin npm_config_offline=true CI=1
export PM2_HOME="$HOME/.pm2"
export PLAYWRIGHT_BROWSERS_PATH=/opt/auto-coder/browsers
export FIREBASE_EMULATORS_PATH=/opt/auto-coder/emulators
timeout 45 /opt/auto-coder/prepare-tests
export PATH="$PWD/node_modules/.bin:$PATH"
bash scripts/require-java-21.sh
bash scripts/firebase-cli.sh --version
npx dprint --version
npx dprint output-resolved-config >/dev/null
npm run --prefix server build
(cd client && NODE_ENV=test node_modules/.bin/dotenvx run --overload --env-file=.env.test -- npm run build)
status=0
(cd client/e2e && npx tsc --noEmit --project tsconfig.json) || status=1
(cd client && npx tsc --noEmit --project tsconfig.json) || status=1
trap 'pm2 kill' EXIT
bash scripts/ci-e2e-start.sh
SKIP_AUTO_SETUP=1 SKIP_DPRINT=1 bash scripts/test.sh "$SPEC" -- --project="$PROJECT" --workers=1 --retries=0
exit "$status"
```

The product startup script owns readiness. Its successful completion allows
the test wrapper to use the running stack without invoking developer-machine
installation. The rehearsal separately requires dprint to resolve the
plugin configuration before disabling the wrapper's automatic formatting
pass. This keeps the source under test unchanged. Inspect the native Playwright JSON under `logs/tests/` for
the exact case, project, nonzero executed count and outcome. Preserve
individual statuses, diagnostics, timings and evidence of offline operation.
A missing CLI, unresolved dependency, plugin, browser or JAR is a stock
failure. Investigate source diagnostics and test assertions against the
same admitted revision before classifying them. Never suppress failures
or replace ordinary CI, review or broker acceptance with this rehearsal.
The product owns service startup, source builds and test selection.
A future product-maintained recipe only needs to supply reviewed locked
inputs, a dependency-only payload and the same offline reset interface.

The fixture tests exercise context generation, admission and private reset.
They do not establish image provenance, Docker isolation, helper timing or
actual product qualification. This offline producer and the fixed executor
environment use the existing preparation failure outcome and add no
dashboard route, event or durable state.
