#!/usr/bin/env bash
# Host-side helper that runs one opt-in smoke case on a temporarily switched
# mega2 and always restores the default stack
# (ADR-BB-06).
#
# Usage:
#   scripts/bb_optin_run.sh <none|gc|local|views|traces> <script> <case> <log>
#   scripts/bb_optin_run.sh --selftest <none|gc|local|views> <log>
#
# Modes (mega2 is recreated with --force-recreate):
#   none   overlay docker/docker-compose-storage-only.auth-none.yml (push_auth=none)
#   gc     --env-file config/compose.env.storage-only.artifacts-gc
#   local  --env-file config/compose.env.storage-only.local (local object storage)
#   views overlay docker/docker-compose-storage-only.views.yml (isolated views stack)
#   traces run the pinned live HTTP traces case on the host without switching Compose
#
# The case runs inside the `interop-smoke` service with its opt-in switch set
# (MEGA2_SMOKE_AUTH_NONE / MEGA2_SMOKE_ARTIFACTS_GC /
# MEGA2_SMOKE_LOCAL_STORAGE / MEGA2_SMOKE_VIEWS)
# and only case result markers go to <log>. In addition to comparing the
# Compose hash, verify the selected profile, delivered file and live mount.
# The none overlay changes only the initializer, so the application hash can
# legitimately stay the same. The EXIT trap repeats delivery and verification.
#
# <script> must be an allowed smoke entrypoint for its mode, and a
# zero exit is only accepted when the log holds `PASS: <case>`.
#
# --selftest runs a stub instead of a smoke script: it prints
# `bb-optin-selftest-case-ran`, reads the artifacts discovery document and
# prints `bb-optin-selftest-signed_url_put=<value>`, then exits 1.
#
# Exit codes: 0 = case passed and stack restored; 1 = case failed, or the
# switch did not take effect and the case did not run, and the stack was
# restored; 2 = argument or precondition error (unknown mode, missing env
# file, stack lock held, invalid baseline); 3 = restoration could not be
# verified and needs manual recovery. A case can also return 2 itself.
#
# Test-only knobs: MEGA2_OPTIN_CONFIG_DIR overrides the env-file directory
# (default `config`); MEGA2_OPTIN_FAULT_RESTORE=hash|unhealthy forces the
# post-restore hash check or health wait to report failure, and =stale skips
# the restoring recreate so the check sees the still-switched container;
# MEGA2_OPTIN_FAULT_SWITCH=stale skips the switching recreate so the switch
# check sees the still-default container.
#
# Only one helper run may own the mega2-trunk stack at a time: a lock
# directory is held from the initial config hash through restoration.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

COMPOSE=(docker compose -p mega2-trunk -f docker/docker-compose-storage-only.yml)
CONFIG_DIR="${MEGA2_OPTIN_CONFIG_DIR:-config}"
FAULT="${MEGA2_OPTIN_FAULT_RESTORE:-}"
SWITCH_FAULT="${MEGA2_OPTIN_FAULT_SWITCH:-}"

selftest=0
if [ "${1:-}" = "--selftest" ]; then
    selftest=1
    mode="${2:-}"
    script=""
    case_name="selftest"
    log="${3:-}"
else
    mode="${1:-}"
    script="${2:-}"
    case_name="${3:-}"
    log="${4:-}"
fi

switched_args=()
switch_var=""
case "$mode" in
    none)
        switched_args=(-f docker/docker-compose-storage-only.auth-none.yml)
        switch_var=MEGA2_SMOKE_AUTH_NONE
        ;;
    gc)
        switched_args=(--env-file "$CONFIG_DIR/compose.env.storage-only.artifacts-gc")
        switch_var=MEGA2_SMOKE_ARTIFACTS_GC
        ;;
    local)
        switched_args=(--env-file "$CONFIG_DIR/compose.env.storage-only.local")
        switch_var=MEGA2_SMOKE_LOCAL_STORAGE
        ;;
    views)
        switched_args=(-f docker/docker-compose-storage-only.views.yml)
        switch_var=MEGA2_SMOKE_VIEWS
        ;;
    traces)
        switched_args=()
        switch_var=MEGA2_TRACES_INTEROP
        ;;
    *)
        echo "bb-optin: unknown mode '$mode'; nothing switched" >&2
        echo "usage: $0 <none|gc|local|views|traces> <script> <case> <log> | --selftest <mode> <log>" >&2
        exit 2
        ;;
esac
if [ "${switched_args[0]:-}" = "--env-file" ] && [ ! -f "${switched_args[1]}" ]; then
    echo "bb-optin: env file ${switched_args[1]} not found; nothing switched" >&2
    exit 2
fi
if [ -z "$log" ]; then
    echo "bb-optin: missing <log> argument; nothing switched" >&2
    exit 2
fi
if [ "$selftest" -eq 0 ]; then
    if [ -z "$script" ] || [ -z "$case_name" ]; then
        echo "bb-optin: <script> and <case> must both be non-empty; nothing switched" >&2
        exit 2
    fi
    case "$script" in
        oci_client_smoke_storage_only.sh|artifacts_smoke_storage_only.sh|libra_smoke_storage_only.sh|libra_view_smoke.sh|traces_interop_smoke.sh) ;;
        *)
            echo "bb-optin: '$script' is not an allowed smoke entrypoint; nothing switched" >&2
            exit 2
            ;;
    esac
    if { [ "$mode" = views ] && [ "$script" != libra_view_smoke.sh ]; } \
        || { [ "$mode" != views ] && [ "$script" = libra_view_smoke.sh ]; } \
        || { [ "$mode" = traces ] && [ "$script" != traces_interop_smoke.sh ]; } \
        || { [ "$mode" != traces ] && [ "$script" = traces_interop_smoke.sh ]; }; then
        echo "bb-optin: script '$script' does not match mode '$mode'; nothing switched" >&2
        exit 2
    fi
    if [ "$mode" = traces ] && [ "$case_name" != http ]; then
        echo "bb-optin: traces mode currently supports only the http case; nothing switched" >&2
        exit 2
    fi
    if [ ! -f "scripts/$script" ]; then
        echo "bb-optin: scripts/$script not found; nothing switched" >&2
        exit 2
    fi
fi

say() { printf '%s\n' "$*" | tee -a "$log"; }

case_output() {
    local line
    while IFS= read -r line; do
        case "$line" in
            "==> $case_name"|"PASS: $case_name"|"FAIL: $case_name"|bb-optin-selftest-case-ran|bb-optin-selftest-signed_url_put=true|bb-optin-selftest-signed_url_put=false|bb-optin-selftest-signed_url_put=null)
                say "$line"
                ;;
            "SKIP: $case_name ("*) say "SKIP: $case_name" ;;
            *" smoke storage_only summary: "*)
                local counts="${line##* summary: }"
                if [[ "$counts" =~ ^[0-9]+\ passed,\ [0-9]+\ failed\ [(][0-9]+\ skipped[)]$ ]]; then
                    say "bb-optin: summary: $counts"
                fi
                ;;
        esac
    done
}

if [ "$mode" = traces ]; then
    if [ "$selftest" -eq 1 ]; then
        echo "bb-optin: traces mode has no Compose selftest; nothing switched" >&2
        exit 2
    fi
    if [ "${MEGA2_TRACES_INTEROP:-}" != "1" ]; then
        echo "bb-optin: MEGA2_TRACES_INTEROP=1 is required; nothing switched" >&2
        exit 2
    fi
    mkdir -p "$(dirname "$log")"
    umask 077
    : > "$log"
    chmod 600 "$log"
    say "bb-optin: running pinned traces HTTP case on host without changing Compose"
    set +e
    "$ROOT/scripts/$script" --case "$case_name" 2>&1 | case_output
    case_rc=${PIPESTATUS[0]}
    set -e
    if [ "$case_rc" -eq 0 ] && ! grep -qxF "PASS: http" "$log"; then
        say "bb-optin: traces case exited 0 without a PASS line; treating as failure"
        case_rc=1
    fi
    exit "$case_rc"
fi

LOCK_DIR="${TMPDIR:-/tmp}/mega2-trunk-optin.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
    echo "bb-optin: another helper run holds $LOCK_DIR; nothing switched" >&2
    exit 2
fi
trap 'rmdir "$LOCK_DIR"' EXIT

mkdir -p "$(dirname "$log")"
umask 077
: > "$log"
chmod 600 "$log"
start_seconds=$SECONDS

# Never log config renderings, file hashes or service output.
transition() {
    local phase=$1 fault=$2
    shift 2
    BB_BASELINE="${baseline:-}" python3 -I - "$phase" "$fault" "$mode" "${COMPOSE[@]}" "$@" <<'PY'
from pathlib import Path
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time

phase, fault, mode, *compose = sys.argv[1:]
baseline = os.environ.pop("BB_BASELINE")
deadline = time.monotonic() + 180
step = "configuration"


def run(*args):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=remaining).stdout.strip()


def require(ok):
    if not ok:
        raise ValueError


def require_idle():
    require(not run("docker", "ps", "-q", "--filter", "label=com.docker.compose.project=mega2-trunk",
                    "--filter", "label=com.docker.compose.oneoff=True"))


def offline(*args):
    return run(*compose, "--profile", "upgrade", "run", "-T", "--rm", "--no-deps", "--pull", "never", *args)


def verify_running():
    ref = run(*compose, "ps", "-q", "mega2")
    require(ref)
    obj, = json.loads(run("docker", "inspect", ref))
    labels = obj["Config"]["Labels"]
    require(obj["State"]["Health"]["Status"] == "healthy" and labels["com.docker.compose.config-hash"] == expected)
    require(obj["Image"] == image)
    mounts = {m["Destination"]: m for m in obj["Mounts"]}
    for target, key in (("/etc/mega2", "config"), ("/run/secrets", "secrets")):
        vol = config["volumes"]["mega2-trunk-" + key]["name"]
        require(mounts[target]["Name"] == vol and not mounts[target]["RW"])
    actual = run("docker", "exec", ref, "sha256sum", "/etc/mega2/config.toml").split()[0]
    require(actual == digest and source_hash() == digest)


def source_hash():
    return hashlib.sha256(source.read_bytes()).hexdigest()


try:
    config = json.loads(run(*compose, "--profile", "upgrade", "config", "--format", "json"))
    require(config["name"] == "mega2-trunk")
    if phase == "baseline":
        step = "active one-off jobs"
        require_idle()
        step = "configuration"
    services = config["services"]
    image = run("docker", "image", "inspect", "-f", "{{.Id}}", services["mega2"]["image"])
    profile, = (m for m in services["mega2-private-init"]["volumes"] if m["target"] == "/source/profile")
    source = Path(profile["source"])
    none = phase in ("switch", "verify") and mode == "none"
    target = "config-storage-only.none.toml" if none else "config-storage-only.toml"
    require(profile["read_only"] and source == Path("config", target).resolve())
    digest = source_hash()
    service, expected = run(*compose, "config", "--hash", "mega2").split()
    require(service == "mega2" and expected)
    signature = hashlib.sha256((expected + digest + image).encode()).hexdigest()
    if phase in ("switch", "verify"):
        require(signature != baseline)
    elif phase == "restore":
        require(signature == baseline)
    if phase in ("switch", "restore") and fault != "stale":
        step = "stop"
        run(*compose, "stop", "mega2")
        # A timed-out Compose client can leave an initializer running.
        require_idle()
        if phase == "switch" and mode == "views":
            step = "views reset"
            # A new smoke database needs a new key. Preserve the former directory.
            offline("--entrypoint", "/bin/sh", "--user", "10001:10001", "mega2-data-migrate",
                    "-ec", 'cd /var/lib/mega2; test ! -L hp25-views; '
                    'if test -e hp25-views; then mv -T hp25-views "$1"; fi',
                    "archive", "hp25-views.retired-" + secrets.token_hex(16))
            run("scripts/libra_view_smoke_setup.sh", "reset")
        step = "private delivery"
        offline("mega2-private-init")
        offline("mega2-private-check")
        step = "delivered profile"
        delivered = offline("--entrypoint", "sha256sum", "mega2-private-check", "/etc/mega2/config.toml")
        require(delivered.split()[0] == digest and source_hash() == digest)
        if phase == "switch" and mode == "views":
            step = "views cutover"
            offline("mega2-snowflake-cutover")
        step = "startup"
        deadline = time.monotonic() + 180
        run(*compose, "up", "-d", "--wait", "--no-build", "--pull", "never",
            "--no-deps", "--force-recreate", "mega2")
    step = "running profile"
    verify_running()
    require(fault not in ("hash", "unhealthy"))
    if phase == "baseline":
        print(signature)
except (OSError, ValueError, IndexError, KeyError, TypeError, subprocess.SubprocessError):
    sys.exit("bb-optin: " + phase + " failed at " + step)
PY
}

baseline=$(transition baseline "") || exit 2
say "bb-optin: default profile verified"

restore() {
    local rc=$?
    set +e
    transition restore "$FAULT"
    local up_rc=$?
    if [ "$mode" = views ]; then
        say "bb-optin: views elapsed $((SECONDS - start_seconds))s"
    fi
    if [ "$up_rc" -eq 0 ]; then
        say "bb-optin: restored mega2 (config hash match)"
        say "bb-optin: default profile digest verified"
        rmdir "$LOCK_DIR"
        exit "$rc"
    fi
    "${COMPOSE[@]}" stop mega2 >/dev/null 2>&1 || say "bb-optin: stop failed; fence writers immediately"
    say "bb-optin: restore FAILED; keep mega2 offline and follow docs/deploy-trunk.md section 8"
    rmdir "$LOCK_DIR"
    exit 3
}
trap restore EXIT

if ! transition switch "$SWITCH_FAULT" "${switched_args[@]}"; then
    say "bb-optin: switch verification failed; case not run"
    exit 1
fi
say "bb-optin: switched profile verified"

prepare_views() {
    # The setup script performs a separate stop/start cycle. Bound the whole
    # group so its Compose client cannot race the EXIT trap on timeout.
    python3 -I - <<'PY'
import os
import signal
import subprocess
import sys

with subprocess.Popen(["scripts/libra_view_smoke_setup.sh", "prepare"], start_new_session=True,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
    try:
        sys.exit(child.wait(timeout=180))
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        sys.exit("bb-optin: views preparation timed out")
PY
}

if [ "$mode" = views ] && [ "$selftest" -eq 0 ]; then
    if ! prepare_views || ! transition verify "" "${switched_args[@]}"; then
        say "bb-optin: views setup prepare failed"
        exit 1
    fi
fi

set +e
if [ "$selftest" -eq 1 ]; then
    # shellcheck disable=SC2016  # the script body is expanded inside the container
    "${COMPOSE[@]}" --profile interop exec -T interop-smoke bash -c '
        echo bb-optin-selftest-case-ran
        v=$(curl -fsS http://127.0.0.1:9000/api/v1/repos/bb-selftest/artifacts/discovery | jq -r .transfers.signed_url_put)
        echo "bb-optin-selftest-signed_url_put=$v"
        exit 1' 2>&1 | case_output
else
    "${COMPOSE[@]}" --profile interop exec -T -e "$switch_var=1" -e "MEGA2_SMOKE_CASE=$case_name" \
        interop-smoke bash "/repo/scripts/$script" 2>&1 | case_output
fi
case_rc=${PIPESTATUS[0]}
set -e
# A zero exit only counts when the named case really ran and passed.
if [ "$selftest" -eq 0 ] && [ "$case_rc" -eq 0 ] && ! grep -qxF "PASS: $case_name" "$log"; then
    say "bb-optin: missing PASS marker; treating as failure"
    case_rc=1
fi
exit "$case_rc"
