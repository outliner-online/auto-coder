#!/usr/bin/env bash
# GitHub Actions shell for ephemeral, runner-owned source test delegation.
set -euo pipefail

if [[ "$1" == --in-unit ]]; then
    [[ $(id -u) == "$2" && "$2" != 0 ]]
    # Restore the job environment without putting credentials on a command
    # line, storing them on disk, or exporting them into the service manager.
    while IFS= read -r -d '' entry; do
        if [[ "$entry" =~ ^[a-zA-Z_][a-zA-Z0-9_]*= ]]; then
            export "$entry"
        fi
    done
    IFS=: read -r version controllers unit_path </proc/self/cgroup
    [[ "$version" == 0 && -z "$controllers" && "$unit_path" == "/system.slice/$3" ]]
    export AUTO_CODER_TEST_PROBE_DELEGATION="/sys/fs/cgroup$unit_path"
    mkdir "$AUTO_CODER_TEST_PROBE_DELEGATION/controller"
    echo "$$" >"$AUTO_CODER_TEST_PROBE_DELEGATION/controller/cgroup.procs"
    # Enable controls only in this disposable, predelegated test domain.
    echo "+memory +pids" >"$AUTO_CODER_TEST_PROBE_DELEGATION/cgroup.subtree_control"
    printf 'Delegated probe tests on %s, uid %s, membership ' "$(uname -r)" "$(id -u)"
    cat /proc/self/cgroup
    exec /usr/bin/bash -e "$4"
fi

if [[ "${AUTO_CODER_CI_PROBE_OWNERSHIP:-}" != 1 ]]; then
    exec /usr/bin/bash -e "$1"
fi

# This service exists only on the disposable GitHub-hosted Linux runner.
# systemd places the shell in its own delegated domain as the ordinary test
# user. The launcher itself neither provisions privileges nor changes services.
[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]]
uid=$(id -u)
[[ "$uid" != 0 ]]
unit="auto-coder-probe-$$.service"
env -0 | sudo -n systemd-run --quiet --pipe --wait --collect --unit="$unit" \
    --uid="$uid" --gid="$(id -g)" --working-directory="$PWD" --property=Delegate=yes \
    -- /usr/bin/bash scripts/run_probe_profile.sh --in-unit "$uid" "$unit" "$1"
