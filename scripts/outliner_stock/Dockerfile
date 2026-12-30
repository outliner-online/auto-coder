FROM @RUNTIME@ AS builder
USER 0:0
RUN --network=none mkdir /tmp/inputs && chown 1000:1000 /tmp/inputs
USER 1000:1000
ENV HOME=/home/node PATH=/usr/local/bin:/usr/bin:/bin \
    PLAYWRIGHT_BROWSERS_PATH=/tmp/payload/browsers FIREBASE_EMULATORS_PATH=/tmp/payload/emulators
COPY --chown=1000:1000 inputs/ /tmp/inputs/
WORKDIR /tmp/inputs
RUN set -eu; test "$(uname -m)" = "@ARCH@"; test "$(node -p 'process.versions.node.split(".")[0]')" = 22; \
    java -version 2>&1 | grep -E 'version "21[."]'; \
    for tool in curl nc lsof pgrep pkill tar which timeout npx; do command -v "$tool"; done; \
    /usr/bin/python3 -IS -c 'import sys; sys.exit(sys.version_info < (3, 11))'; \
    test "$(firebase --version)" = "$(cat .firebase-tools-version)"; \
    mkdir /tmp/payload; firebase setup:emulators:firestore; firebase setup:emulators:storage; \
    test -s "$FIREBASE_EMULATORS_PATH"/cloud-firestore-emulator-*.jar; \
    test -s "$FIREBASE_EMULATORS_PATH"/cloud-storage-rules-runtime-*.jar
RUN set -eu; for project in @PROJECTS@; do \
      (cd "$project" && npm ci --ignore-scripts --include=dev --include=optional --no-audit --no-fund); \
    done
RUN node client/node_modules/playwright/cli.js install chromium
# Run only the reviewed lifecycle steps, with downloads disabled.
RUN --network=none set -eu; export npm_config_offline=true; \
    for project in . client server; do (cd "$project" && node_modules/.bin/patch-package --error-on-fail); done; \
    for project in . client; do (cd "$project" && node node_modules/dprint/install.cjs && node_modules/.bin/dprint --version); done; \
    node_modules/.bin/dprint output-resolved-config >/dev/null; \
    node_modules/.bin/dprint output-resolved-config --config functions/dprint.json >/dev/null; \
    client/node_modules/.bin/dotenvx --version; client/node_modules/.bin/paraglide-js --version; \
    client/node_modules/.bin/tsc --version; client/node_modules/.bin/vite --version; \
    for types in @types/node/index.d.ts @playwright/test/index.d.ts vitest/dist/index.d.ts; do test -s "client/node_modules/$types"; done; \
    node server/node_modules/typescript-native/bin/tsc --version; \
    test -x node_modules/.bin/pm2; test -s functions/node_modules/firebase-functions/package.json; \
    test -x server/node_modules/.bin/mocha; test -s server/node_modules/ts-node/esm.mjs; \
    (cd server && node -e 'require("better-sqlite3")(":memory:").close()'); \
    (cd client && node -e 'const v = require("./package-lock.json").packages["node_modules/@playwright/test"].version; \
      for (const p of ["@playwright/test","playwright","playwright-core"]) if(require("./node_modules/"+p+"/package.json").version !== v) throw Error(p); \
      require("@playwright/test").chromium.launch({headless:true}).then(b => b.close())'); \
    tar -cf /tmp/payload/dependencies.tar @MODULES@; \
    chmod -R a+rX,go-w /tmp/payload
FROM @RUNTIME@
USER 0:0
COPY --from=builder --chown=0:0 /tmp/payload/browsers/ /opt/auto-coder/browsers/
COPY --from=builder --chown=0:0 /tmp/payload/emulators/*.jar /opt/auto-coder/emulators/
COPY --from=builder --chown=0:0 /tmp/payload/dependencies.tar /opt/auto-coder/dependencies.tar
COPY --chmod=0555 prepare-tests /opt/auto-coder/prepare-tests
COPY --chmod=0444 dependency-stock.json /opt/auto-coder/dependency-stock.json
