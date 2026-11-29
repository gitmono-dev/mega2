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

# OX-149 AC-1..AC-3: Validate test namespace as a single safe ASCII GitHub owner
# slug before any REST/SSH traffic. Never echoes the raw namespace value.
VALIDATED_NAMESPACE=""
require_valid_namespace_syntax() {
    local raw="${MEGA_TEST_GITHUB_NAMESPACE:-}"
    if [[ -z "${raw//[[:space:]]/}" ]]; then
        emit_guard "namespace_syntax" "missing_or_blank_namespace" "MEGA_TEST_GITHUB_NAMESPACE must be non-empty"
        return 2
    fi
    if ! printf '%s' "$raw" | python3 -c 'import re, sys; s = sys.stdin.read(); sys.exit(0 if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", s, re.ASCII) else 1)'; then
        emit_guard "namespace_syntax" "invalid_namespace_syntax" "MEGA_TEST_GITHUB_NAMESPACE must be a single ASCII owner slug"
        return 2
    fi
    VALIDATED_NAMESPACE="$raw"
}

# OX-147 AC-1..AC-2: Validate explicit MEGA_TEST_GITHUB_NAMESPACE_KIND into the
# closed typed set `personal` | `org` before any REST/SSH traffic.
VALIDATED_NAMESPACE_KIND=""
require_valid_namespace_kind() {
    local raw="${MEGA_TEST_GITHUB_NAMESPACE_KIND:-}"
    if [[ -z "${raw//[[:space:]]/}" ]]; then
        emit_guard "namespace_kind" "missing_or_blank_namespace_kind" "MEGA_TEST_GITHUB_NAMESPACE_KIND must be personal or org"
        return 2
    fi
    case "$raw" in
        personal)
            VALIDATED_NAMESPACE_KIND="personal"
            ;;
        org)
            VALIDATED_NAMESPACE_KIND="org"
            ;;
        *)
            emit_guard "namespace_kind" "invalid_namespace_kind" "MEGA_TEST_GITHUB_NAMESPACE_KIND must be personal or org"
            return 2
            ;;
    esac
}

# OX-97 AC-1..AC-2: Pure route selection consuming OX-147's validated kind and
# OX-149's validated namespace. Holds no REST client and sends zero requests.
VALIDATED_CREATE_METHOD=""
VALIDATED_CREATE_PATH=""
select_create_repo_route() {
    local kind="$1"
    local namespace="$2"
    case "$kind" in
        personal)
            VALIDATED_CREATE_METHOD="POST"
            VALIDATED_CREATE_PATH="/user/repos"
            ;;
        org)
            VALIDATED_CREATE_METHOD="POST"
            VALIDATED_CREATE_PATH="/orgs/${namespace}/repos"
            ;;
        *)
            emit_guard "route_select" "invalid_namespace_kind" "unexpected kind in pure route selector"
            return 2
            ;;
    esac
}

# OX-150 AC-1..AC-3: Generate immutable per-run UUID, unique repository name,
# and expected owner/name identity input for OX-146 / OX-42. Pure local
# generator; holds no REST client or DELETE capability.
RUN_UUID=""
EXPECTED_OWNER=""
EXPECTED_REPO_NAME=""
build_run_repo_identity() {
    local namespace="$1"
    RUN_UUID="$(python3 -c 'import uuid; print(uuid.uuid4())')"
    EXPECTED_OWNER="$namespace"
    EXPECTED_REPO_NAME="mega2-gs-live-${RUN_UUID}"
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
            --worker-first-push|--worker-incremental-push|--live|--preflight-namespace-kind|--preflight-route|--preflight-repo-identity)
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

    # OX-149 AC-1..AC-3: Validate namespace syntax before any REST or SSH call.
    require_valid_namespace_syntax

    # OX-147 AC-1..AC-2: Validate explicit namespace kind before any REST or SSH call.
    require_valid_namespace_kind

    if [[ "$mode" == "--preflight-namespace-kind" ]]; then
        printf 'namespace_kind=%s\n' "$VALIDATED_NAMESPACE_KIND"
        exit 0
    fi

    # OX-97 AC-1..AC-2: Pure create-repo route selection (no network I/O).
    select_create_repo_route "$VALIDATED_NAMESPACE_KIND" "$VALIDATED_NAMESPACE"

    if [[ "$mode" == "--preflight-route" ]]; then
        printf 'create_route=%s %s\n' "$VALIDATED_CREATE_METHOD" "$VALIDATED_CREATE_PATH"
        exit 0
    fi

    # OX-150 AC-1..AC-3: Generate fresh run UUID + expected owner/name identity input.
    build_run_repo_identity "$VALIDATED_NAMESPACE"

    if [[ "$mode" == "--preflight-repo-identity" ]]; then
        python3 -c 'import json, sys; print(json.dumps({"run_uuid": sys.argv[1], "namespace_kind": sys.argv[2], "create_method": sys.argv[3], "create_path": sys.argv[4], "expected_owner": sys.argv[5], "expected_repo_name": sys.argv[6]}))' \
            "$RUN_UUID" "$VALIDATED_NAMESPACE_KIND" "$VALIDATED_CREATE_METHOD" "$VALIDATED_CREATE_PATH" "$EXPECTED_OWNER" "$EXPECTED_REPO_NAME"
        exit 0
    fi

    # OX-21 AC-3: Real-network dispatch remains fail-closed until OX-238.
    if [[ "$LIVE_DISPATCH_ENABLED" != "1" ]]; then
        emit_guard "dispatch" "live_dispatch_disabled_until_ox238" "mode=${mode}"
        exit 3
    fi

    emit_guard "dispatch" "unimplemented" "mode=${mode}"
    exit 3
}

main "$@"
