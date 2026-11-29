#!/usr/bin/env bash
# Isolated live GitHub acceptance runner (plan-20260920 Track 8, ADR-OX-01).
#
# Normal `cargo test` gates never invoke this runner and stay strictly loopback.
# This script fails closed before any REST or SSH traffic unless explicitly
# opted in (`MEGA_TEST_GITHUB_LIVE=1`) and all preflight/dispatch gates pass.
set -euo pipefail

# OX-21 AC-3: All real-network dispatch modes remain disabled before OX-238.
readonly LIVE_DISPATCH_ENABLED=0

emit_guard() {
    local stage="$1"
    local reason="$2"
    local detail="${3:-}"
    if [[ -n "$detail" ]]; then
        printf 'guard_stage=%s guard_reason=%s detail=%s\n' "$stage" "$reason" "$detail" >&2
    else
        printf 'guard_stage=%s guard_reason=%s\n' "$stage" "$reason" >&2
    fi
}

require_live_opt_in() {
    if [[ "${MEGA_TEST_GITHUB_LIVE:-}" != "1" ]]; then
        emit_guard "opt_in" "missing_explicit_opt_in" "MEGA_TEST_GITHUB_LIVE must be set to 1"
        return 2
    fi
}

# OX-119 AC-1..AC-2: Verify test-side PAT presence before any REST/SSH traffic.
# Never prints the PAT value; only names the variable and stage.
require_live_pat_present() {
    local raw="${MEGA_TEST_GITHUB_TOKEN:-}"
    local trimmed
    trimmed="$(printf '%s' "$raw" | tr -d '[:space:]')"
    if [[ -z "$trimmed" ]]; then
        emit_guard "credentials" "missing_or_blank_pat" "MEGA_TEST_GITHUB_TOKEN must be non-empty"
        return 2
    fi
}

usage() {
    cat >&2 <<'EOF'
Usage: scripts/github-sync-live.sh [--worker-first-push | --worker-incremental-push | --live]

Requires explicit opt-in: MEGA_TEST_GITHUB_LIVE=1.
EOF
}

main() {
    local mode="--live"
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --worker-first-push|--worker-incremental-push|--live)
                mode="$1"
                shift
                ;;
            -h|--help)
                usage
                exit 0
                ;;
            *)
                emit_guard "args" "unknown_argument" "unsupported flag"
                exit 64
                ;;
        esac
    done

    # OX-21 AC-1: Fail closed before any REST or SSH request if opt-in is missing.
    require_live_opt_in

    # OX-119 AC-1..AC-2: Verify test-side PAT presence before any REST or SSH call.
    require_live_pat_present

    # OX-21 AC-3: Real-network dispatch remains fail-closed until OX-238.
    if [[ "$LIVE_DISPATCH_ENABLED" != "1" ]]; then
        emit_guard "dispatch" "live_dispatch_disabled_until_ox238" "mode=${mode}"
        exit 3
    fi

    emit_guard "dispatch" "unimplemented" "mode=${mode}"
    exit 3
}

main "$@"
