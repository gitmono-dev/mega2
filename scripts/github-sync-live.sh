#!/usr/bin/env bash
# Isolated live GitHub acceptance runner (plan-20260920 Track 8, ADR-OX-01).
#
# Normal `cargo test` gates never invoke this runner and stay strictly loopback.
# This script fails closed before any REST or SSH traffic unless explicitly
# opted in (`MEGA_TEST_GITHUB_LIVE=1`) and all preflight/dispatch gates pass.
set -euo pipefail

# OX-238: Live REST/SSH dispatch is wired and strictly gated by OX-21 opt-in +
# OX-375 durable same-UUID operator preflight accepted receipt.
readonly LIVE_DISPATCH_ENABLED=1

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

require_loopback_api_base_while_dispatch_disabled() {
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"
    if ! printf '%s' "$api_base" | python3 -c 'import sys, urllib.parse
u = urllib.parse.urlparse(sys.stdin.read().strip())
ok = u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost", "::1")
sys.exit(0 if ok else 1)'; then
        if [[ -z "${OX_LIVE_RUN_DIR:-}" ]] || [[ ! -f "${OX_LIVE_RUN_DIR}/operator-preflight-accepted.json" ]]; then
            emit_guard "dispatch" "missing_or_invalid_ox375_accepted_receipt" "non-loopback api base requires durable OX-375 accepted receipt"
            return 3
        fi
    fi
}

# OX-148 AC-1..AC-2: Read-only GET /user probe using the exact same test PAT
# for `personal` mode before any repo POST. Reads PAT strictly from env (never
# argv) and never prints PAT or raw response body on error.
PROBED_PAT_LOGIN=""
probe_personal_identity() {
    local kind="$1"
    PROBED_PAT_LOGIN=""
    if [[ "$kind" != "personal" ]]; then
        return 0
    fi
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"
    local result
    if ! result="$(
        MEGA_PROBE_API_BASE="$api_base" python3 - <<'PY'
import json, os, re, sys, urllib.error, urllib.request

base = os.environ["MEGA_PROBE_API_BASE"].rstrip("/")
token = os.environ.get("MEGA_TEST_GITHUB_TOKEN", "")
req = urllib.request.Request(
    f"{base}/user",
    method="GET",
    headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "mega2-github-sync-live",
        "X-GitHub-Api-Version": "2022-11-28",
    },
)
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        status = getattr(resp, "status", resp.getcode())
        body = resp.read()
except urllib.error.HTTPError as exc:
    print(f"ERR:non_200:http_status_{exc.code}")
    sys.exit(4)
except Exception:
    print("ERR:transport_error:get_user_failed")
    sys.exit(4)

if status != 200:
    print(f"ERR:non_200:http_status_{status}")
    sys.exit(4)

try:
    payload = json.loads(body.decode("utf-8"))
except Exception:
    print("ERR:invalid_json:get_user_body_not_json")
    sys.exit(4)

if not isinstance(payload, dict):
    print("ERR:invalid_json:get_user_body_not_object")
    sys.exit(4)

login = payload.get("login")
if not isinstance(login, str) or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", login, re.ASCII):
    print("ERR:missing_or_invalid_login:get_user_login_invalid")
    sys.exit(4)

print(f"OK:{login}")
PY
    )"; then
        local reason="transport_error"
        local detail="get_user_failed"
        if [[ "$result" == ERR:* ]]; then
            local rest="${result#ERR:}"
            reason="${rest%%:*}"
            detail="${rest#*:}"
        fi
        emit_guard "personal_probe" "$reason" "$detail"
        return 4
    fi
    if [[ "$result" != OK:* ]]; then
        emit_guard "personal_probe" "invalid_probe_result" "unexpected probe output"
        return 4
    fi
    PROBED_PAT_LOGIN="${result#OK:}"
}

# OX-146 AC-1..AC-2: Match OX-148's probed PAT login against OX-149's validated
# namespace using ASCII case-insensitive comparison for `personal` mode, and
# promote GitHub's canonical login into EXPECTED_OWNER for OX-42.
verify_personal_owner_match() {
    local kind="$1"
    local namespace="$2"
    local probed_login="$3"
    if [[ "$kind" != "personal" ]]; then
        return 0
    fi
    if ! python3 -c 'import sys; sys.exit(0 if sys.argv[1].encode("ascii").lower() == sys.argv[2].encode("ascii").lower() else 1)' \
        "$probed_login" "$namespace"; then
        emit_guard "personal_owner_match" "token_owner_mismatch" "configured personal namespace does not match PAT owner"
        return 4
    fi
    EXPECTED_OWNER="$probed_login"
}

# OX-19 AC-1..AC-2: Create a unique private empty repository using OX-97's route
# and OX-150's per-run repo name (`private=true`, `auto_init=false`). Only HTTP
# 201 succeeds and passes the raw payload to OX-42; any non-201 (including 422)
# fails closed and never proceeds to deploy-key or worker stages.
CREATED_REPO_HTTP_STATUS=""
CREATED_REPO_RAW_JSON=""
create_private_empty_repo() {
    local create_path="$1"
    local repo_name="$2"
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"
    local tmp_body
    tmp_body="$(mktemp)"
    local status_code=""
    if ! status_code="$(
        MEGA_CREATE_API_BASE="$api_base" \
        MEGA_CREATE_PATH="$create_path" \
        MEGA_CREATE_REPO_NAME="$repo_name" \
        MEGA_CREATE_BODY_FILE="$tmp_body" \
        python3 - <<'PY'
import json, os, sys, urllib.error, urllib.request

base = os.environ["MEGA_CREATE_API_BASE"].rstrip("/")
path = os.environ["MEGA_CREATE_PATH"]
repo_name = os.environ["MEGA_CREATE_REPO_NAME"]
body_file = os.environ["MEGA_CREATE_BODY_FILE"]
token = os.environ.get("MEGA_TEST_GITHUB_TOKEN", "")
payload = json.dumps({
    "name": repo_name,
    "private": True,
    "auto_init": False,
}).encode("utf-8")

req = urllib.request.Request(
    f"{base}{path}",
    data=payload,
    method="POST",
    headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "User-Agent": "mega2-github-sync-live",
        "X-GitHub-Api-Version": "2022-11-28",
    },
)
try:
    with urllib.request.urlopen(req, timeout=15) as resp:
        status = getattr(resp, "status", resp.getcode())
        raw = resp.read()
except urllib.error.HTTPError as exc:
    status = exc.code
    raw = exc.read()
except Exception:
    print("ERR:transport_error")
    sys.exit(4)

with open(body_file, "wb") as f:
    f.write(raw)

print(status)
if status != 201:
    sys.exit(4)
PY
    )"; then
        rm -f "$tmp_body"
        if [[ "$status_code" == "ERR:transport_error" ]]; then
            emit_guard "repo_create" "transport_error" "repo create POST failed"
        else
            emit_guard "repo_create" "non_201" "http_status_${status_code:-unknown}"
        fi
        return 4
    fi
    CREATED_REPO_HTTP_STATUS="$status_code"
    CREATED_REPO_RAW_JSON="$(cat "$tmp_body")"
    rm -f "$tmp_body"
}

# OX-42 AC-1..AC-7: Pure create=201 payload guard producing `RepoIdentityCore`
# (numeric repo_id, canonical owner, repo_name, full_name, run_uuid). Rejects
# non-201 responses, pre-create manifests, GET payloads, missing/invalid fields,
# owner/full_name/UUID-name mismatches, and sends zero REST requests.
guard_repo_identity_core_from_stdin() {
    python3 -c '
import json, sys

def fail(reason):
    print("null")
    print(f"guard_stage=repo_identity_core guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1 & AC-7: Strictly require source == "create_201" and integer HTTP 201.
if env.get("source") != "create_201":
    fail("untrusted_source")
status = env.get("http_status")
if type(status) is not int or status != 201:
    fail("non_201_status")

run_uuid = env.get("run_uuid")
expected_owner = env.get("expected_owner")
expected_repo_name = env.get("expected_repo_name")
payload = env.get("payload")

if not isinstance(run_uuid, str) or not run_uuid:
    fail("missing_run_uuid")
if not isinstance(expected_owner, str) or not expected_owner:
    fail("missing_expected_owner")
if not isinstance(expected_repo_name, str) or not expected_repo_name or run_uuid not in expected_repo_name:
    fail("invalid_expected_repo_name")
if not isinstance(payload, dict):
    fail("invalid_payload_type")

# AC-4: Positive integer repo ID (reject bool/str/<=0/missing).
repo_id = payload.get("id")
if type(repo_id) is not int or repo_id <= 0:
    fail("invalid_repo_id")

# AC-5: Repo name must exactly equal OX-150 per-run UUID repo name.
repo_name = payload.get("name")
if not isinstance(repo_name, str) or repo_name != expected_repo_name:
    fail("repo_name_mismatch")

# AC-2: Owner login must match expected canonical owner (ASCII case-insensitive).
owner_obj = payload.get("owner")
if not isinstance(owner_obj, dict):
    fail("missing_owner")
owner_login = owner_obj.get("login")
if not isinstance(owner_login, str) or not owner_login:
    fail("missing_owner_login")
try:
    if owner_login.encode("ascii").lower() != expected_owner.encode("ascii").lower():
        fail("owner_mismatch")
except UnicodeEncodeError:
    fail("non_ascii_owner")

# AC-3: full_name must match expected owner/name (ASCII case-insensitive owner, exact repo name).
full_name = payload.get("full_name")
if not isinstance(full_name, str) or "/" not in full_name:
    fail("invalid_full_name")
parts = full_name.split("/")
if len(parts) != 2:
    fail("invalid_full_name")
full_owner, full_repo = parts
try:
    if full_owner.encode("ascii").lower() != expected_owner.encode("ascii").lower():
        fail("full_name_owner_mismatch")
except UnicodeEncodeError:
    fail("non_ascii_full_name")
if full_repo != expected_repo_name:
    fail("full_name_repo_mismatch")

print(json.dumps({
    "kind": "RepoIdentityCore",
    "source": "create_201",
    "run_uuid": run_uuid,
    "repo_id": repo_id,
    "owner": owner_login,
    "repo_name": repo_name,
    "full_name": full_name,
}))
'
}

# OX-225 AC-1..AC-5: Pure create=201 Node ID extension consuming ONLY OX-42
# RepoIdentityCore and the same-run create=201 payload to seal RepoIdentityProof.
# Rejects empty/missing node_id, GET payloads, cross-run payloads, and substituted
# node_ids. Sends zero REST requests.
guard_repo_identity_proof_from_stdin() {
    python3 -c '
import json, sys

def fail(reason):
    print("null")
    print(f"guard_stage=repo_identity_proof guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1: Must consume OX-42 same-run create=201 RepoIdentityCore.
core = env.get("core")
if not isinstance(core, dict) or core.get("kind") != "RepoIdentityCore" or core.get("source") != "create_201":
    fail("invalid_core_proof")

core_run_uuid = core.get("run_uuid")
core_repo_id = core.get("repo_id")
core_owner = core.get("owner")
core_repo_name = core.get("repo_name")
core_full_name = core.get("full_name")
if (
    not isinstance(core_run_uuid, str) or not core_run_uuid
    or type(core_repo_id) is not int or core_repo_id <= 0
    or not isinstance(core_owner, str) or not core_owner
    or not isinstance(core_repo_name, str) or not core_repo_name
    or not isinstance(core_full_name, str) or not core_full_name
):
    fail("incomplete_core_proof")

# AC-4: GET payloads or other non-create=201 sources cannot enter proof construction.
if env.get("payload_source") != "create_201":
    fail("non_create_201_source")

# AC-5: Same-run & same-repo binding check (blocks cross-run forgery).
payload_run_uuid = env.get("payload_run_uuid")
if payload_run_uuid != core_run_uuid:
    fail("cross_run_mismatch")

payload = env.get("payload")
if not isinstance(payload, dict):
    fail("invalid_payload_type")
if type(payload.get("id")) is not int or payload.get("id") != core_repo_id:
    fail("payload_repo_id_mismatch")
if payload.get("name") != core_repo_name:
    fail("payload_repo_name_mismatch")

# AC-2: Raw create=201 node_id must be non-empty non-whitespace string.
node_id = payload.get("node_id")
if not isinstance(node_id, str) or not node_id.strip() or node_id != node_id.strip():
    fail("missing_or_empty_node_id")

# AC-3 & AC-5: Reject any claimed/substituted node_id differing from raw 201 value.
if "claimed_node_id" in env and env["claimed_node_id"] is not None:
    if env["claimed_node_id"] != node_id:
        fail("substituted_node_id")

print(json.dumps({
    "kind": "RepoIdentityProof",
    "source": "create_201",
    "run_uuid": core_run_uuid,
    "repo_id": core_repo_id,
    "node_id": node_id,
    "owner": core_owner,
    "repo_name": core_repo_name,
    "full_name": core_full_name,
}))
'
}

# OX-141 AC-1..AC-7: Pure offline GET payload identity guard requiring a
# persisted create=201 RepoIdentityProof (OX-225) and HTTP 200 GET payload.
# Sends zero REST requests, touches no manifest, performs no DELETE, and never
# allows a GET-reported ID/node_id to substitute for a missing create=201 proof.
guard_repo_get_payload_from_stdin() {
    python3 -c '
import json, sys

def fail(reason):
    print("null")
    print(f"guard_stage=repo_get_identity guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1 & AC-7: Caller must supply a persisted confirmed create=201 record with positive int repo_id.
confirmed = env.get("confirmed_create_201")
if not isinstance(confirmed, dict):
    fail("missing_confirmed_create_201")
if confirmed.get("kind") != "RepoIdentityProof" or confirmed.get("source") != "create_201":
    fail("unconfirmed_create_201_source")

c_run_uuid = confirmed.get("run_uuid")
c_repo_id = confirmed.get("repo_id")
c_node_id = confirmed.get("node_id")
c_owner = confirmed.get("owner")
c_repo_name = confirmed.get("repo_name")
c_full_name = confirmed.get("full_name")

if (
    not isinstance(c_run_uuid, str) or not c_run_uuid
    or type(c_repo_id) is not int or c_repo_id <= 0
    or not isinstance(c_node_id, str) or not c_node_id.strip() or c_node_id != c_node_id.strip()
    or not isinstance(c_owner, str) or not c_owner
    or not isinstance(c_repo_name, str) or not c_repo_name or c_run_uuid not in c_repo_name
    or not isinstance(c_full_name, str) or "/" not in c_full_name
):
    fail("incomplete_confirmed_create_201")

# AC-2: Only GET HTTP 200 payloads may enter identity comparison.
http_status = env.get("http_status")
if type(http_status) is not int or http_status != 200:
    fail("non_200_get_status")

payload = env.get("payload")
if not isinstance(payload, dict):
    fail("invalid_get_payload_type")

# AC-3: GET repo ID must exactly equal the persisted create=201 repo ID.
get_repo_id = payload.get("id")
if type(get_repo_id) is not int or get_repo_id != c_repo_id:
    fail("get_repo_id_mismatch")

# AC-4: GET owner login must match OX-42 canonical owner (ASCII case-insensitive).
owner_obj = payload.get("owner")
if not isinstance(owner_obj, dict):
    fail("missing_get_owner")
get_owner = owner_obj.get("login")
if not isinstance(get_owner, str) or not get_owner:
    fail("missing_get_owner_login")
try:
    if get_owner.encode("ascii").lower() != c_owner.encode("ascii").lower():
        fail("get_owner_mismatch")
except UnicodeEncodeError:
    fail("non_ascii_get_owner")

# AC-6: GET repo name must exactly match this run UUID repo name.
get_name = payload.get("name")
if not isinstance(get_name, str) or get_name != c_repo_name:
    fail("get_repo_name_mismatch")

# AC-5: GET full_name must match expected owner/name.
get_full_name = payload.get("full_name")
if not isinstance(get_full_name, str) or "/" not in get_full_name:
    fail("invalid_get_full_name")
parts = get_full_name.split("/")
if len(parts) != 2:
    fail("invalid_get_full_name")
fn_owner, fn_repo = parts
try:
    if fn_owner.encode("ascii").lower() != c_owner.encode("ascii").lower():
        fail("get_full_name_owner_mismatch")
except UnicodeEncodeError:
    fail("non_ascii_get_full_name")
if fn_repo != c_repo_name:
    fail("get_full_name_repo_mismatch")

# Optional consistency check if GET also reports node_id: never allow mismatch or override.
if "node_id" in payload and payload["node_id"] is not None:
    if payload["node_id"] != c_node_id:
        fail("get_node_id_mismatch")

print(json.dumps({
    "kind": "RepoIdentityProof",
    "source": "create_201",
    "verified_by": "get_200",
    "run_uuid": c_run_uuid,
    "repo_id": c_repo_id,
    "node_id": c_node_id,
    "owner": c_owner,
    "repo_name": c_repo_name,
    "full_name": f"{c_owner}/{c_repo_name}",
}))
'
}

# OX-98 AC-1..AC-4: Pure offline manual-cleanup identity target guard.
# Binds this run's OX-42/OX-225 create=201 proof and optional OX-141 read-only
# GET verification to the expected run UUID, emitting an immutable operator-only
# target carrying UUID, canonical owner/name, and numeric repo_id. Never accepts
# bare repo names, GET-self-reported IDs, or cross-run proofs, and never grants
# the runner any repo DELETE capability.
guard_manual_cleanup_target_from_stdin() {
    python3 -c '
import json, sys

def fail(reason):
    print("null")
    print(f"guard_stage=manual_cleanup_target guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
if not isinstance(expected_uuid, str) or not expected_uuid.strip() or expected_uuid != expected_uuid.strip():
    fail("missing_expected_run_uuid")

# AC-1 & AC-3: Must come strictly from this run create=201 RepoIdentityProof (no bare names, no GET-only source).
proof = env.get("create_201_proof")
if not isinstance(proof, dict):
    fail("bare_or_missing_create_201_proof")
if proof.get("kind") != "RepoIdentityProof" or proof.get("source") != "create_201":
    fail("non_create_201_proof_source")
if proof.get("verified_by") == "get_200" and env.get("allow_get_only"):
    fail("get_only_proof_forbidden")

p_uuid = proof.get("run_uuid")
p_repo_id = proof.get("repo_id")
p_node_id = proof.get("node_id")
p_owner = proof.get("owner")
p_repo_name = proof.get("repo_name")
p_full_name = proof.get("full_name")

if (
    not isinstance(p_uuid, str) or not p_uuid
    or type(p_repo_id) is not int or p_repo_id <= 0
    or not isinstance(p_node_id, str) or not p_node_id.strip() or p_node_id != p_node_id.strip()
    or not isinstance(p_owner, str) or not p_owner
    or not isinstance(p_repo_name, str) or not p_repo_name
    or not isinstance(p_full_name, str) or "/" not in p_full_name
):
    fail("incomplete_create_201_proof")

# AC-3: Reject cross-run proof reuse.
if p_uuid != expected_uuid or expected_uuid not in p_repo_name:
    fail("cross_run_proof_rejected")

parts = p_full_name.split("/")
if len(parts) != 2 or parts[1] != p_repo_name:
    fail("invalid_proof_full_name")
try:
    if parts[0].encode("ascii").lower() != p_owner.encode("ascii").lower():
        fail("proof_full_name_owner_mismatch")
except UnicodeEncodeError:
    fail("non_ascii_proof_owner")

# Optional OX-141 read-only GET verification must bind to the exact same UUID + repo_id + owner/name.
get_ver = env.get("get_200_verification")
if get_ver is not None:
    if not isinstance(get_ver, dict):
        fail("invalid_get_verification")
    if (
        get_ver.get("kind") != "RepoIdentityProof"
        or get_ver.get("source") != "create_201"
        or get_ver.get("verified_by") != "get_200"
    ):
        fail("invalid_get_verification_source")
    if (
        get_ver.get("run_uuid") != expected_uuid
        or type(get_ver.get("repo_id")) is not int
        or get_ver.get("repo_id") != p_repo_id
        or get_ver.get("node_id") != p_node_id
        or get_ver.get("repo_name") != p_repo_name
    ):
        fail("get_verification_identity_mismatch")
    gv_owner = get_ver.get("owner")
    if not isinstance(gv_owner, str) or not gv_owner:
        fail("get_verification_owner_mismatch")
    try:
        if gv_owner.encode("ascii").lower() != p_owner.encode("ascii").lower():
            fail("get_verification_owner_mismatch")
    except UnicodeEncodeError:
        fail("get_verification_owner_mismatch")

# AC-2 & AC-4: Immutable operator-only verification target, zero runner DELETE capability.
print(json.dumps({
    "kind": "ManualCleanupIdentityTarget",
    "immutable": True,
    "runner_delete_allowed": False,
    "operator_verification_only": True,
    "run_uuid": expected_uuid,
    "repo_id": p_repo_id,
    "node_id": p_node_id,
    "canonical_owner": p_owner,
    "repo_name": p_repo_name,
    "full_name": f"{p_owner}/{p_repo_name}",
}))
'
}

# OX-22 AC-1..AC-4: Generate a run-scoped Ed25519 keypair under a 0700 run dir
# with 0600 private key permissions and register a writable (read_only=false)
# repo-scoped deploy key strictly against an OX-98 ManualCleanupIdentityTarget.
# PAT is used strictly for fixture REST and never passed to the SSH worker.
register_deploy_key_adapter_from_stdin() {
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"

    local validated_meta
    if ! validated_meta="$(python3 -c '
import json, sys

def fail(reason):
    print(f"guard_stage=deploy_key_target guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    t = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_target_json")

if not isinstance(t, dict) or t.get("kind") != "ManualCleanupIdentityTarget":
    fail("missing_ox98_target")
if t.get("runner_delete_allowed") is not False:
    fail("invalid_delete_flag")
run_uuid = t.get("run_uuid")
owner = t.get("canonical_owner")
repo_name = t.get("repo_name")
repo_id = t.get("repo_id")
if (
    not isinstance(run_uuid, str) or not run_uuid or "/" in run_uuid or ".." in run_uuid
    or not isinstance(owner, str) or not owner or "/" in owner
    or not isinstance(repo_name, str) or not repo_name or "/" in repo_name or run_uuid not in repo_name
    or type(repo_id) is not int or repo_id <= 0
):
    fail("incomplete_ox98_target")

print(f"{run_uuid}\t{owner}\t{repo_name}\t{repo_id}")
')"; then
        exit 4
    fi

    local target_uuid target_owner target_repo target_repo_id
    IFS=$'\t' read -r target_uuid target_owner target_repo target_repo_id <<<"$validated_meta"

    local old_umask
    old_umask="$(umask)"
    umask 077
    mkdir -p "$run_root"
    local run_dir="${run_root}/${target_uuid}"
    mkdir -p "$run_dir"
    chmod 0700 "$run_dir"

    local priv_key="${run_dir}/id_ed25519"
    local pub_key="${run_dir}/id_ed25519.pub"
    rm -f "$priv_key" "$pub_key"
    if ! ssh-keygen -q -t ed25519 -N "" -C "mega2-github-sync" -f "$priv_key" >/dev/null 2>&1; then
        umask "$old_umask"
        emit_guard "deploy_key_gen" "ssh_keygen_failed" "failed to generate ed25519 keypair"
        exit 4
    fi
    chmod 0600 "$priv_key" "$pub_key"
    umask "$old_umask"

    local pub_key_line
    pub_key_line="$(tr -d '\r\n' <"$pub_key")"

    local request_path="/repos/${target_owner}/${target_repo}/keys"
    if ! MEGA_API_BASE="$api_base" \
        MEGA_REQ_PATH="$request_path" \
        MEGA_RUN_UUID="$target_uuid" \
        MEGA_RUN_DIR="$run_dir" \
        MEGA_PRIV_KEY_PATH="$priv_key" \
        MEGA_PUB_KEY="$pub_key_line" \
        MEGA_TARGET_FULL_NAME="${target_owner}/${target_repo}" \
        python3 -c '
import json, os, sys, urllib.error, urllib.request

api_base = os.environ["MEGA_API_BASE"].rstrip("/")
req_path = os.environ["MEGA_REQ_PATH"]
token = os.environ["MEGA_TEST_GITHUB_TOKEN"]
run_uuid = os.environ["MEGA_RUN_UUID"]
run_dir = os.environ["MEGA_RUN_DIR"]
priv_key_path = os.environ["MEGA_PRIV_KEY_PATH"]
pub_key = os.environ["MEGA_PUB_KEY"]
target_full_name = os.environ["MEGA_TARGET_FULL_NAME"]

url = f"{api_base}{req_path}"
body = json.dumps({
    "title": f"mega2-gs-live-{run_uuid}",
    "key": pub_key,
    "read_only": False,
}).encode("utf-8")

req = urllib.request.Request(
    url,
    data=body,
    method="POST",
    headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mega2-github-sync-live-harness",
    },
)

try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        status = resp.status
        raw = resp.read().decode("utf-8", errors="replace")
except urllib.error.HTTPError as exc:
    status = exc.code
    raw = exc.read().decode("utf-8", errors="replace")
except Exception as exc:
    print(f"guard_stage=deploy_key_create guard_reason=transport_error detail={type(exc).__name__}", file=sys.stderr)
    sys.exit(4)

if status != 201:
    print(f"guard_stage=deploy_key_create guard_reason=unexpected_http_status status={status}", file=sys.stderr)
    sys.exit(4)

try:
    parsed = json.loads(raw)
except Exception:
    print("guard_stage=deploy_key_create guard_reason=invalid_json", file=sys.stderr)
    sys.exit(4)

print(json.dumps({
    "kind": "DeployKeyRegistrationResult",
    "http_status": 201,
    "run_uuid": run_uuid,
    "run_dir": run_dir,
    "private_key_path": priv_key_path,
    "public_key": pub_key,
    "target_full_name": target_full_name,
    "request_path": req_path,
    "read_only": False,
    "pat_passed_to_worker": False,
    "raw_payload": parsed,
}))
'; then
        exit 4
    fi
}

# OX-38 AC-1..AC-3: Official GitHub SSH target & host key pin guard.
# Pins ssh_host=ssh.github.com:443, ssh_user=git (never default port 22), and
# GitHub's official Ed25519 OpenSSH public key verified against the official
# SHA-256 fingerprint SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU.
# Rejects empty pins, known_hosts lines, and TOFU/keyscan trust. Zero network I/O.
guard_official_ssh_host_pin_from_stdin() {
    python3 -c '
import base64, hashlib, json, struct, sys

OFFICIAL_HOST = "ssh.github.com:443"
OFFICIAL_USER = "git"
OFFICIAL_FP = "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU"

def fail(reason):
    print("null")
    print(f"guard_stage=ssh_host_pin guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-3: Reject TOFU / keyscan / known_hosts sources outright.
source = env.get("source", "official_pinned")
if source != "official_pinned":
    fail("tofu_or_untrusted_source_rejected")

# AC-1: Must strictly target ssh.github.com:443 with ssh_user=git (never port 22).
ssh_host = env.get("ssh_host")
if ssh_host != OFFICIAL_HOST:
    fail("non_official_ssh_host_or_port")

ssh_user = env.get("ssh_user")
if ssh_user != OFFICIAL_USER:
    fail("non_official_ssh_user")

# AC-2 & AC-3: Non-empty bare OpenSSH Ed25519 public key (never known_hosts line).
host_key = env.get("ssh_host_key")
if not isinstance(host_key, str) or not host_key.strip():
    fail("empty_host_key_pin")

if "\n" in host_key or "\r" in host_key:
    fail("known_hosts_line_rejected")

tokens = host_key.strip().split()
if len(tokens) < 2:
    fail("invalid_openssh_ed25519_key")

# Reject known_hosts prefixes (hostname, [host]:port, |1|hashed, @cert-authority, etc.)
if tokens[0] != "ssh-ed25519":
    fail("known_hosts_line_rejected")

key_b64 = tokens[1]
try:
    raw = base64.b64decode(key_b64.encode("ascii"), validate=True)
except Exception:
    fail("invalid_openssh_ed25519_key")

# Validate OpenSSH wire prefix "ssh-ed25519".
if len(raw) < 4:
    fail("invalid_openssh_ed25519_key")
alg_len = struct.unpack(">I", raw[:4])[0]
if len(raw) < 4 + alg_len or raw[4:4 + alg_len] != b"ssh-ed25519":
    fail("invalid_openssh_ed25519_key")

fp = "SHA256:" + base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii").rstrip("=")
if fp != OFFICIAL_FP:
    fail("host_key_fingerprint_mismatch")

print(json.dumps({
    "kind": "OfficialGithubSshHostPin",
    "ssh_host": OFFICIAL_HOST,
    "host": "ssh.github.com",
    "port": 443,
    "ssh_user": OFFICIAL_USER,
    "ssh_host_key": f"ssh-ed25519 {key_b64}",
    "fingerprint_sha256": fp,
    "tofu_allowed": False,
}))
'
}

# OX-23 AC-1..AC-5: Run-scoped local idempotent private key deletion primitive.
# Deletes ONLY the specified run UUID's temporary private key (`id_ed25519`),
# leaves other runs and this run's manifest untouched, returns idempotent
# success when already absent, exits non-zero while preserving manifest on
# deletion failure, and sends zero remote REST/SSH requests.
cleanup_local_private_key_for_run() {
    local run_uuid="$1"
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"

    MEGA_CLEANUP_UUID="$run_uuid" MEGA_RUN_ROOT="$run_root" python3 -c '
import json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_uuid = os.environ.get("MEGA_CLEANUP_UUID", "")
run_root = os.environ["MEGA_RUN_ROOT"]

if not UUID_RE.match(run_uuid):
    print("guard_stage=local_private_key_cleanup guard_reason=invalid_run_uuid", file=sys.stderr)
    sys.exit(4)

run_dir = os.path.join(run_root, run_uuid)
priv_key = os.path.join(run_dir, "id_ed25519")

if not os.path.lexists(priv_key):
    print(json.dumps({
        "kind": "LocalPrivateKeyCleanupResult",
        "run_uuid": run_uuid,
        "status": "already_absent",
        "manifest_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(0)

try:
    os.unlink(priv_key)
except OSError as exc:
    print(f"guard_stage=local_private_key_cleanup guard_reason=unlink_failed detail={type(exc).__name__}", file=sys.stderr)
    print(json.dumps({
        "kind": "LocalPrivateKeyCleanupResult",
        "run_uuid": run_uuid,
        "status": "failed",
        "manifest_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(4)

print(json.dumps({
    "kind": "LocalPrivateKeyCleanupResult",
    "run_uuid": run_uuid,
    "status": "deleted",
    "manifest_preserved": True,
    "remote_requests": 0,
}))
'
}

# OX-204 AC-1..AC-5: Run-scoped isolated local vault secret idempotent deletion primitive.
# Deletes ONLY the specified run UUID's isolated vault secret, leaves other runs
# and this run's manifest untouched, returns idempotent success when already absent,
# exits non-zero while preserving manifest on vault deletion failure, and sends
# zero remote REST/SSH requests.
cleanup_local_vault_secret_for_run() {
    local run_uuid="$1"
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"
    local vault_root="${MEGA_TEST_GITHUB_VAULT_ROOT:-${run_root}/vault}"

    MEGA_CLEANUP_UUID="$run_uuid" MEGA_VAULT_ROOT="$vault_root" python3 -c '
import json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_uuid = os.environ.get("MEGA_CLEANUP_UUID", "")
vault_root = os.environ["MEGA_VAULT_ROOT"]

if not UUID_RE.match(run_uuid):
    print("guard_stage=local_vault_secret_cleanup guard_reason=invalid_run_uuid", file=sys.stderr)
    sys.exit(4)

secret_path = os.path.join(vault_root, run_uuid, "ssh_key.secret")

if not os.path.lexists(secret_path):
    print(json.dumps({
        "kind": "LocalVaultSecretCleanupResult",
        "run_uuid": run_uuid,
        "status": "already_absent",
        "manifest_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(0)

try:
    os.unlink(secret_path)
except OSError as exc:
    print(f"guard_stage=local_vault_secret_cleanup guard_reason=vault_delete_failed detail={type(exc).__name__}", file=sys.stderr)
    print(json.dumps({
        "kind": "LocalVaultSecretCleanupResult",
        "run_uuid": run_uuid,
        "status": "failed",
        "manifest_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(4)

print(json.dumps({
    "kind": "LocalVaultSecretCleanupResult",
    "run_uuid": run_uuid,
    "status": "deleted",
    "manifest_preserved": True,
    "remote_requests": 0,
}))
'
}

# OX-39 AC-1..AC-8: Held-open live case failure & panic compensation handoff.
# Preserves original FAIL classification (rest_error / ssh_error /
# gs15_report_error / caught_panic), requires both DB lock and file lock to be
# released before compensation wait, verifies restricted manifest permissions,
# and emits ONLY sanitized run_uuid + restricted manifest_path to the named
# operator without leaking secrets. Zero remote REST/SSH requests.
guard_held_open_failure_handoff_from_stdin() {
    python3 -c '
import json, os, re, stat, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
ALLOWED_KINDS = {"rest_error", "ssh_error", "gs15_report_error", "caught_panic"}

def fail(reason):
    print("null")
    print(f"guard_stage=held_open_failure_handoff guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

run_uuid = env.get("run_uuid")
if not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid):
    fail("invalid_run_uuid")

failure_kind = env.get("failure_kind")
if failure_kind not in ALLOWED_KINDS:
    fail("invalid_failure_kind")

if env.get("db_lock_released") is not True:
    fail("db_lock_still_held")
if env.get("file_lock_released") is not True:
    fail("file_lock_still_held")

manifest_path = env.get("manifest_path")
if not isinstance(manifest_path, str) or not manifest_path or run_uuid not in manifest_path:
    fail("invalid_manifest_path")

if not os.path.isfile(manifest_path):
    fail("manifest_missing")

st = os.stat(manifest_path)
if (stat.S_IMODE(st.st_mode) & 0o077) != 0:
    fail("manifest_permissions_too_wide")

parent_st = os.stat(os.path.dirname(manifest_path))
if (stat.S_IMODE(parent_st.st_mode) & 0o077) != 0:
    fail("run_dir_permissions_too_wide")

print(json.dumps({
    "kind": "HeldOpenFailureHandoff",
    "original_failure_preserved": True,
    "original_failure_kind": failure_kind,
    "db_lock_released": True,
    "file_lock_released": True,
    "compensation_wait_ready": True,
    "run_uuid": run_uuid,
    "manifest_path": os.path.abspath(manifest_path),
}))
'
}

# OX-129 AC-1..AC-6: Pure offline pre-create fixture identity manifest draft.
# Consumes ONLY preflight-verified identity inputs (OX-97/OX-146/OX-150) and
# emits an immutable draft with non-reusable run_uuid, namespace_kind,
# canonical_owner, unique UUID repo_name, and pre-POST UTC RFC 3339 created_at.
# Not a remote DELETE authorization; key/secret exclusion is added in OX-207
# and durable persistence in OX-143.
build_precreate_manifest_identity_draft_from_stdin() {
    python3 -c '
import datetime, json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")

def fail(reason):
    print("null")
    print(f"guard_stage=precreate_manifest_draft guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1: Must consume preflight-verified request identity only.
if env.get("preflight_verified") is not True:
    fail("unpreflighted_identity_input")

# AC-2: Non-reusable run UUID.
run_uuid = env.get("run_uuid")
if not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid):
    fail("invalid_run_uuid")

# AC-3: Preflighted namespace kind + route consistency.
ns_kind = env.get("namespace_kind")
if ns_kind not in ("personal", "org"):
    fail("invalid_namespace_kind")

# AC-4: Canonical owner slug.
canonical_owner = env.get("canonical_owner")
if not isinstance(canonical_owner, str) or not SLUG_RE.match(canonical_owner):
    fail("invalid_canonical_owner")

create_method = env.get("create_method", "POST")
create_path = env.get("create_path")
expected_path = "/user/repos" if ns_kind == "personal" else f"/orgs/{canonical_owner}/repos"
if create_method != "POST" or not isinstance(create_path, str):
    fail("invalid_create_route")
if ns_kind == "personal":
    if create_path != expected_path:
        fail("route_kind_mismatch")
else:
    if create_path.lower() != expected_path.lower():
        fail("route_kind_mismatch")

# AC-5: Unique UUID repo name matching OX-150 pattern.
repo_name = env.get("expected_repo_name")
if not isinstance(repo_name, str) or repo_name != f"mega2-gs-live-{run_uuid}":
    fail("invalid_uuid_repo_name")

# AC-6: UTC RFC 3339 created_at recorded pre-POST (not request arrival or remote creation time).
created_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

print(json.dumps({
    "kind": "PrecreateManifestIdentityDraft",
    "run_uuid": run_uuid,
    "reusable": False,
    "namespace_kind": ns_kind,
    "canonical_owner": canonical_owner,
    "repo_name": repo_name,
    "created_at": created_at,
    "created_at_semantics": "pre_repo_post_local_draft",
    "remote_delete_allowed": False,
}))
'
}

# OX-207 AC-1..AC-6: Extend OX-129 pre-create identity draft into a closed safe
# manifest DTO carrying ONLY the pending deploy key SHA-256 public fingerprint
# and two initial unconfirmed ID slots (repo_id_state=unconfirmed,
# key_id_state=unconfirmed). Explicitly excludes test PAT, Ed25519 private key,
# and raw REST body from serialization. Zero network I/O.
build_precreate_manifest_safe_dto_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
FP_RE = re.compile(r"^SHA256:[A-Za-z0-9+/]{43}$")
SECRET_MARKERS = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghs_",
    "BEGIN OPENSSH PRIVATE KEY",
    "BEGIN PRIVATE KEY",
    "BEGIN RSA PRIVATE KEY",
)

def fail(reason):
    print("null")
    print(f"guard_stage=precreate_manifest_safe_dto guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

draft = env.get("draft")
if not isinstance(draft, dict) or draft.get("kind") != "PrecreateManifestIdentityDraft":
    fail("missing_ox129_draft")

run_uuid = draft.get("run_uuid")
ns_kind = draft.get("namespace_kind")
owner = draft.get("canonical_owner")
repo_name = draft.get("repo_name")
created_at = draft.get("created_at")

if (
    not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid)
    or ns_kind not in ("personal", "org")
    or not isinstance(owner, str) or not owner
    or not isinstance(repo_name, str) or repo_name != f"mega2-gs-live-{run_uuid}"
    or not isinstance(created_at, str) or not created_at.endswith("Z")
):
    fail("incomplete_ox129_draft")

# AC-1: Require strict SHA256 deploy key public fingerprint (blocks raw private keys / PATs).
fp = env.get("deploy_key_public_fingerprint")
if not isinstance(fp, str) or not FP_RE.match(fp):
    fail("invalid_deploy_key_fingerprint")

# AC-2 & AC-3: Reject any attempt to pre-confirm repo_id or key_id before POST.
if env.get("repo_id_state", "unconfirmed") != "unconfirmed" or env.get("repo_id") is not None:
    fail("repo_id_must_start_unconfirmed")
if env.get("key_id_state", "unconfirmed") != "unconfirmed" or env.get("key_id") is not None:
    fail("key_id_must_start_unconfirmed")

# Closed DTO: strictly allowlisted keys ONLY; PAT, private_key, and raw REST body
# from env are never serialized into the DTO.
dto = {
    "kind": "PrecreateManifestSafeDto",
    "run_uuid": run_uuid,
    "reusable": False,
    "namespace_kind": ns_kind,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "created_at": created_at,
    "deploy_key_public_fingerprint": fp,
    "repo_id_state": "unconfirmed",
    "repo_id": None,
    "repo_node_id": None,
    "key_id_state": "unconfirmed",
    "key_id": None,
    "remote_delete_allowed": False,
}

serialized = json.dumps(dto)
for marker in SECRET_MARKERS:
    if marker in serialized:
        fail("secret_marker_detected_in_dto")

print(serialized)
'
}

# OX-143 AC-1..AC-8: Durable pre-create manifest persistence gate before OX-19
# repo create POST. Exclusively creates 0700 run_dir (rejecting collision),
# fsyncs parent dir, writes <=0600 temp file, fsyncs temp file, atomically
# renames to manifest.json, and fsyncs run_dir. Only after all durability steps
# succeed does it emit CreateRepoPostPermit (and optionally call mock POST when
# MEGA_TEST_GITHUB_INVOKE_CREATE_POST=1 on loopback). Any persistence failure
# sends zero REST requests.
persist_precreate_manifest_gate_from_stdin() {
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"
    local invoke_post="${MEGA_TEST_GITHUB_INVOKE_CREATE_POST:-0}"
    if [[ "$invoke_post" == "1" ]]; then
        require_live_opt_in
        require_live_pat_present
        require_loopback_api_base_while_dispatch_disabled
    fi

    MEGA_RUN_ROOT="$run_root" \
    MEGA_INVOKE_POST="$invoke_post" \
    MEGA_API_BASE="${MEGA_TEST_GITHUB_API_BASE:-}" \
    MEGA_FAULT_STEP="${MEGA_TEST_GITHUB_FAULT_MANIFEST_STEP:-}" \
    python3 -c '
import json, os, re, stat, sys, urllib.error, urllib.request

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_root = os.environ["MEGA_RUN_ROOT"]
invoke_post = os.environ.get("MEGA_INVOKE_POST") == "1"
api_base = os.environ.get("MEGA_API_BASE", "").rstrip("/")
fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fail(reason):
    print("null")
    print(f"guard_stage=precreate_manifest_persist guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

try:
    dto = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_dto_json")

if not isinstance(dto, dict) or dto.get("kind") != "PrecreateManifestSafeDto":
    fail("missing_ox207_safe_dto")

run_uuid = dto.get("run_uuid")
ns_kind = dto.get("namespace_kind")
owner = dto.get("canonical_owner")
repo_name = dto.get("repo_name")
if (
    not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid)
    or ns_kind not in ("personal", "org")
    or not isinstance(owner, str) or not owner
    or not isinstance(repo_name, str) or repo_name != f"mega2-gs-live-{run_uuid}"
    or dto.get("repo_id_state") != "unconfirmed"
    or dto.get("key_id_state") != "unconfirmed"
):
    fail("incomplete_ox207_safe_dto")

os.makedirs(run_root, mode=0o700, exist_ok=True)
run_dir = os.path.join(run_root, run_uuid)
manifest_path = os.path.join(run_dir, "manifest.json")
tmp_path = os.path.join(run_dir, f".manifest.json.tmp.{os.getpid()}")

# AC-1 & AC-2: Exclusive create of 0700 run_dir (reject collision, never reuse).
old_umask = os.umask(0o077)
try:
    try:
        os.mkdir(run_dir, 0o700)
    except FileExistsError:
        fail("run_dir_collision")
    except OSError:
        fail("run_dir_create_failed")
    os.chmod(run_dir, 0o700)

    # AC-3: fsync parent directory before writing manifest.
    if fault_step == "parent_dir_fsync":
        fail("parent_dir_fsync_failed")
    try:
        fsync_dir(run_root)
    except OSError:
        fail("parent_dir_fsync_failed")

    # AC-4: Create temp manifest file with mode <= 0600.
    payload_bytes = (json.dumps(dto, sort_keys=True) + "\n").encode("utf-8")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        fail("temp_file_create_failed")
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        # AC-5: fsync temp file data before publish.
        if fault_step == "temp_file_fsync":
            fail("temp_file_fsync_failed")
        os.fsync(fd)
    except SystemExit:
        raise
    except OSError:
        fail("temp_file_fsync_failed")
    finally:
        os.close(fd)

    # AC-6: Atomic rename to publish manifest.
    if fault_step == "atomic_rename":
        fail("atomic_rename_failed")
    try:
        os.replace(tmp_path, manifest_path)
    except OSError:
        fail("atomic_rename_failed")

    # AC-7: fsync manifest directory.
    if fault_step == "run_dir_fsync":
        fail("run_dir_fsync_failed")
    try:
        fsync_dir(run_dir)
    except OSError:
        fail("run_dir_fsync_failed")
finally:
    os.umask(old_umask)

# AC-8: Only after all durable persistence steps succeed is create POST permitted.
post_status = None
if invoke_post:
    token = os.environ["MEGA_TEST_GITHUB_TOKEN"]
    req_path = "/user/repos" if ns_kind == "personal" else f"/orgs/{owner}/repos"
    body = json.dumps({"name": repo_name, "private": True, "auto_init": False}).encode("utf-8")
    req = urllib.request.Request(
        f"{api_base}{req_path}",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mega2-github-sync-live-harness",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            post_status = resp.status
    except urllib.error.HTTPError as exc:
        post_status = exc.code
    except Exception:
        fail("create_post_transport_error")

print(json.dumps({
    "kind": "CreateRepoPostPermit",
    "durable_committed": True,
    "create_post_permitted": True,
    "run_uuid": run_uuid,
    "run_dir": os.path.abspath(run_dir),
    "manifest_path": os.path.abspath(manifest_path),
    "create_post_status": post_status,
}))
'
}

# OX-144 AC-1..AC-5: Atomically commit an OX-225 create=201 RepoIdentityProof
# (repo_id, repo_node_id, repo_id_state=confirmed_201) into an OX-143 manifest
# in a single fsynced atomic version. Rejects non-create=201 proofs, identity
# mismatches with pre-create manifest, and conflicting replays against an
# already-confirmed manifest. Zero remote REST requests.
commit_create_201_repo_manifest_from_stdin() {
    MEGA_FAULT_STEP="${MEGA_TEST_GITHUB_FAULT_CONFIRM_STEP:-}" python3 -c '
import json, os, sys

fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fail(reason):
    print("null")
    print(f"guard_stage=confirm_repo_201 guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
proof = env.get("proof")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

# AC-1: Only OX-225 create=201 RepoIdentityProof may trigger confirmation write.
if (
    not isinstance(proof, dict)
    or proof.get("kind") != "RepoIdentityProof"
    or proof.get("source") != "create_201"
):
    fail("non_create_201_proof")

p_uuid = proof.get("run_uuid")
p_repo_id = proof.get("repo_id")
p_node_id = proof.get("node_id")
p_owner = proof.get("owner")
p_repo_name = proof.get("repo_name")
if (
    not isinstance(p_uuid, str) or not p_uuid
    or type(p_repo_id) is not int or p_repo_id <= 0
    or not isinstance(p_node_id, str) or not p_node_id.strip() or p_node_id != p_node_id.strip()
    or not isinstance(p_owner, str) or not p_owner
    or not isinstance(p_repo_name, str) or not p_repo_name
):
    fail("incomplete_create_201_proof")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

if not isinstance(manifest, dict):
    fail("corrupt_manifest")

# AC-5: Existing confirmed record must never be overwritten by a different repo identity.
if manifest.get("repo_id_state") == "confirmed_201":
    if (
        manifest.get("repo_id") != p_repo_id
        or manifest.get("repo_node_id") != p_node_id
        or manifest.get("run_uuid") != p_uuid
        or manifest.get("repo_name") != p_repo_name
        or str(manifest.get("canonical_owner", "")).lower() != p_owner.lower()
    ):
        fail("confirmed_repo_replay_conflict")
    print(json.dumps({
        "kind": "ConfirmedRepoManifestCommit",
        "status": "already_confirmed_idempotent",
        "manifest_path": os.path.abspath(manifest_path),
        "manifest": manifest,
    }))
    sys.exit(0)

if manifest.get("repo_id_state") != "unconfirmed":
    fail("unexpected_repo_id_state")

# AC-2: Proof identity must match the pre-create manifest identity.
if manifest.get("run_uuid") != p_uuid:
    fail("manifest_run_uuid_mismatch")
if manifest.get("repo_name") != p_repo_name:
    fail("manifest_repo_name_mismatch")
m_owner = manifest.get("canonical_owner")
if not isinstance(m_owner, str) or m_owner.lower() != p_owner.lower():
    fail("manifest_owner_mismatch")

# AC-3: Update repo_id, repo_node_id, and repo_id_state=confirmed_201 in ONE atomic version.
updated = dict(manifest)
updated["canonical_owner"] = p_owner
updated["repo_id_state"] = "confirmed_201"
updated["repo_id"] = p_repo_id
updated["repo_node_id"] = p_node_id

run_dir = os.path.dirname(os.path.abspath(manifest_path))
tmp_path = os.path.join(run_dir, f".manifest.json.confirm.{os.getpid()}")
payload_bytes = (json.dumps(updated, sort_keys=True) + "\n").encode("utf-8")

# AC-4: Write 0600 temp file, fsync file, atomic rename, fsync directory.
old_umask = os.umask(0o077)
try:
    if fault_step == "temp_write":
        fail("temp_write_failed")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        if fault_step == "temp_file_fsync":
            fail("temp_file_fsync_failed")
        os.fsync(fd)
    finally:
        os.close(fd)

    if fault_step == "atomic_rename":
        fail("atomic_rename_failed")
    if fault_step == "run_dir_fsync":
        # Simulate crash / unsynced directory entry: rename never became durable.
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fail("run_dir_fsync_failed")

    os.replace(tmp_path, manifest_path)
    fsync_dir(run_dir)
finally:
    os.umask(old_umask)

print(json.dumps({
    "kind": "ConfirmedRepoManifestCommit",
    "status": "committed",
    "manifest_path": os.path.abspath(manifest_path),
    "manifest": updated,
}))
'
}

# OX-226 AC-1..AC-6: Crash/restart admission guard from persisted OX-144
# manifest to CleanupTarget. Ignores uncommitted temp files, rejects half-
# confirmed manifests, refuses to promote unconfirmed records using GET-
# reported IDs, and emits CleanupTarget ONLY from a complete persisted
# confirmed_201 record. Sends zero GitHub REST requests.
admit_confirmed_repo_cleanup_target_from_stdin() {
    python3 -c '
import json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def fail(reason):
    print("null")
    print(f"guard_stage=confirmed_repo_admission guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

if not isinstance(manifest, dict):
    fail("corrupt_manifest")

state = manifest.get("repo_id_state")
repo_id = manifest.get("repo_id")
node_id = manifest.get("repo_node_id")
run_uuid = manifest.get("run_uuid")
owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")

# AC-4 & AC-6: Unconfirmed state must have zero partial fields and can never be
# promoted to confirmed by GET-reported IDs or produce a CleanupTarget (AC-3).
if state == "unconfirmed":
    if repo_id is not None or node_id is not None:
        fail("half_confirmed_corrupt_manifest")
    fail("unconfirmed_repo_cannot_admit_cleanup_target")

if state != "confirmed_201":
    fail("unknown_repo_id_state")

# AC-4 & AC-5: Confirmed state must carry complete persisted repo_id + node_id + identity.
if (
    type(repo_id) is not int or repo_id <= 0
    or not isinstance(node_id, str) or not node_id.strip() or node_id != node_id.strip()
    or not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid)
    or not isinstance(owner, str) or not owner
    or not isinstance(repo_name, str) or repo_name != f"mega2-gs-live-{run_uuid}"
):
    fail("half_confirmed_corrupt_manifest")

print(json.dumps({
    "kind": "CleanupTarget",
    "source": "persisted_confirmed_201",
    "runner_delete_allowed": False,
    "run_uuid": run_uuid,
    "repo_id": repo_id,
    "repo_node_id": node_id,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "full_name": f"{owner}/{repo_name}",
}))
'
}

# OX-168 AC-1..AC-6: Initialize durable `not_attempted` deploy-key state in a
# persisted OX-144/OX-226 confirmed_201 repo manifest. Records run_uuid and
# confirmed repo_id atomically (0600 temp + fsync + replace + dir fsync),
# rejects unconfirmed repos and forbids rolling back any non-initial key state
# (unknown_after_request / confirmed_201) to not_attempted. Zero key POSTs.
init_key_not_attempted_manifest_from_stdin() {
    MEGA_FAULT_STEP="${MEGA_TEST_GITHUB_FAULT_KEY_STEP:-}" python3 -c '
import json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fail(reason):
    print("null")
    print(f"guard_stage=key_not_attempted_init guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

if not isinstance(manifest, dict):
    fail("corrupt_manifest")

# AC-1: Only a persisted confirmed_201 repo manifest may initialize key state.
run_uuid = manifest.get("run_uuid")
repo_id = manifest.get("repo_id")
repo_node_id = manifest.get("repo_node_id")
if (
    manifest.get("repo_id_state") != "confirmed_201"
    or type(repo_id) is not int or repo_id <= 0
    or not isinstance(repo_node_id, str) or not repo_node_id.strip()
    or not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid)
):
    fail("repo_not_confirmed_201")

# AC-6: Never roll back unknown_after_request / confirmed_201 / any non-initial state.
cur_key_state = manifest.get("key_id_state")
if cur_key_state in ("unknown_after_request", "confirmed_201"):
    fail("key_state_rollback_forbidden")
if cur_key_state == "not_attempted":
    rec = manifest.get("key_state_record")
    if isinstance(rec, dict) and rec.get("run_uuid") == run_uuid and rec.get("repo_id") == repo_id:
        print(json.dumps({
            "kind": "DeployKeyNotAttemptedCommit",
            "status": "already_not_attempted",
            "manifest_path": os.path.abspath(manifest_path),
            "key_state_record": rec,
            "key_post_sent": 0,
        }))
        sys.exit(0)
    fail("key_state_rollback_forbidden")
if cur_key_state != "unconfirmed":
    fail("key_state_rollback_forbidden")

# AC-2 & AC-3: Record run_uuid and confirmed repo_id in typed not_attempted record.
record = {
    "kind": "DeployKeyNotAttemptedState",
    "state": "not_attempted",
    "run_uuid": run_uuid,
    "repo_id": repo_id,
    "key_post_permitted": False,
}
updated = dict(manifest)
updated["key_id_state"] = "not_attempted"
updated["key_id"] = None
updated["key_state_record"] = record

run_dir = os.path.dirname(os.path.abspath(manifest_path))
tmp_path = os.path.join(run_dir, f".manifest.json.keyinit.{os.getpid()}")
payload_bytes = (json.dumps(updated, sort_keys=True) + "\n").encode("utf-8")

# AC-4 & AC-5: Atomic durable write (0600 temp + fsync + replace + dir fsync).
old_umask = os.umask(0o077)
try:
    if fault_step == "temp_write":
        fail("temp_write_failed")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        if fault_step == "temp_file_fsync":
            fail("temp_file_fsync_failed")
        os.fsync(fd)
    finally:
        os.close(fd)

    if fault_step == "atomic_rename":
        fail("atomic_rename_failed")
    if fault_step == "run_dir_fsync":
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fail("run_dir_fsync_failed")

    os.replace(tmp_path, manifest_path)
    fsync_dir(run_dir)
finally:
    os.umask(old_umask)

print(json.dumps({
    "kind": "DeployKeyNotAttemptedCommit",
    "status": "committed",
    "manifest_path": os.path.abspath(manifest_path),
    "key_state_record": record,
    "key_post_sent": 0,
}))
'
}

# OX-160 AC-1..AC-4: One-time cross-process CAS write-ahead manifest gate before
# deploy-key POST. Under an exclusive flock on `.key_post_cas.lock`, verifies the
# persisted OX-168 `not_attempted` state for the exact run_uuid/repo_id, durably
# writes `unknown_after_request` to the same 0600 manifest (fsync file + atomic
# rename + fsync dir), and grants the single CAS winner exactly one POST permit.
# Losers, non-initial states (unknown/confirmed), cross-run inputs, and any
# persistence failure emit zero key POSTs.
acquire_key_post_write_ahead_permit_from_stdin() {
    local invoke_post="${MEGA_TEST_GITHUB_INVOKE_KEY_POST:-0}"
    if [[ "$invoke_post" == "1" ]]; then
        require_live_opt_in
        require_live_pat_present
        require_loopback_api_base_while_dispatch_disabled
    fi

    MEGA_INVOKE_KEY_POST="$invoke_post" \
    MEGA_API_BASE="${MEGA_TEST_GITHUB_API_BASE:-}" \
    MEGA_FAULT_STEP="${MEGA_TEST_GITHUB_FAULT_KEY_CAS_STEP:-}" \
    python3 -c '
import fcntl, json, os, sys, urllib.error, urllib.request, uuid

invoke_post = os.environ.get("MEGA_INVOKE_KEY_POST") == "1"
api_base = os.environ.get("MEGA_API_BASE", "").rstrip("/")
fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fail(reason):
    print("null")
    print(f"guard_stage=key_post_write_ahead guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
expected_uuid = env.get("expected_run_uuid")
expected_repo_id = env.get("expected_repo_id")
if (
    not isinstance(manifest_path, str) or not os.path.isfile(manifest_path)
    or not isinstance(expected_uuid, str) or not expected_uuid
    or type(expected_repo_id) is not int or expected_repo_id <= 0
):
    fail("invalid_cas_input")

run_dir = os.path.dirname(os.path.abspath(manifest_path))
lock_path = os.path.join(run_dir, ".key_post_cas.lock")

old_umask = os.umask(0o077)
try:
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            with open(manifest_path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
        except Exception:
            fail("corrupt_manifest")

        if not isinstance(manifest, dict):
            fail("corrupt_manifest")

        # Cross-run / repo identity check.
        if manifest.get("run_uuid") != expected_uuid:
            fail("cross_run_cas_rejected")
        if manifest.get("repo_id_state") != "confirmed_201" or manifest.get("repo_id") != expected_repo_id:
            fail("repo_identity_mismatch")

        # AC-1 & AC-4: Must strictly be OX-168 typed `not_attempted` state.
        rec = manifest.get("key_state_record")
        if (
            manifest.get("key_id_state") != "not_attempted"
            or not isinstance(rec, dict)
            or rec.get("kind") != "DeployKeyNotAttemptedState"
            or rec.get("state") != "not_attempted"
            or rec.get("run_uuid") != expected_uuid
            or rec.get("repo_id") != expected_repo_id
        ):
            fail("cas_lost_or_not_initial")

        # AC-2: Persist write-ahead `unknown_after_request` durably BEFORE granting POST permit.
        permit_id = str(uuid.uuid4())
        updated = dict(manifest)
        updated["key_id_state"] = "unknown_after_request"
        updated["key_id"] = None
        updated["key_state_record"] = {
            "kind": "DeployKeyUnknownAfterRequestState",
            "state": "unknown_after_request",
            "run_uuid": expected_uuid,
            "repo_id": expected_repo_id,
            "permit_id": permit_id,
        }

        tmp_path = os.path.join(run_dir, f".manifest.json.keycas.{os.getpid()}")
        payload_bytes = (json.dumps(updated, sort_keys=True) + "\n").encode("utf-8")

        if fault_step == "temp_write":
            fail("temp_write_failed")
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload_bytes)
            if fault_step == "temp_file_fsync":
                fail("temp_file_fsync_failed")
            os.fsync(fd)
        finally:
            os.close(fd)

        if fault_step == "atomic_rename":
            fail("atomic_rename_failed")
        if fault_step == "run_dir_fsync":
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            fail("run_dir_fsync_failed")

        os.replace(tmp_path, manifest_path)
        fsync_dir(run_dir)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)
finally:
    os.umask(old_umask)

# AC-3: CAS winner now holds the single POST permit.
post_status = None
post_sent = 0
if invoke_post:
    token = os.environ["MEGA_TEST_GITHUB_TOKEN"]
    owner = manifest["canonical_owner"]
    repo_name = manifest["repo_name"]
    req_path = f"/repos/{owner}/{repo_name}/keys"
    body = json.dumps({
        "title": f"mega2-gs-live-{expected_uuid}",
        "key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
        "read_only": False,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{api_base}{req_path}",
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mega2-github-sync-live-harness",
        },
    )
    post_sent = 1
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            post_status = resp.status
    except urllib.error.HTTPError as exc:
        post_status = exc.code
    except Exception:
        fail("key_post_transport_error")

print(json.dumps({
    "kind": "KeyPostWriteAheadPermit",
    "cas_won": True,
    "key_post_permitted": True,
    "permit_id": permit_id,
    "run_uuid": expected_uuid,
    "repo_id": expected_repo_id,
    "manifest_path": os.path.abspath(manifest_path),
    "post_sent": post_sent,
    "post_status": post_status,
}))
'
}

# OX-169 AC-1..AC-5: Pure offline deploy-key HTTP 201 candidate validator.
# Accepts ONLY a response from an OX-160 permitted key POST with integer HTTP
# 201, positive integer key ID, and matching run_uuid + repo_id, emitting
# `Key201Candidate`. Rejects GET-reported IDs, non-201 statuses, non-positive /
# bool IDs, and cross-run/cross-repo responses. Does not mutate manifest.
validate_key_201_candidate_from_stdin() {
    python3 -c '
import json, sys

def fail(reason):
    print("null")
    print(f"guard_stage=key_201_candidate guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1: Must originate strictly from an OX-160 permitted key POST.
permit = env.get("permit")
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "KeyPostWriteAheadPermit"
    or permit.get("cas_won") is not True
    or permit.get("key_post_permitted") is not True
):
    fail("missing_ox160_permit")

p_permit_id = permit.get("permit_id")
p_uuid = permit.get("run_uuid")
p_repo_id = permit.get("repo_id")
if (
    not isinstance(p_permit_id, str) or not p_permit_id
    or not isinstance(p_uuid, str) or not p_uuid
    or type(p_repo_id) is not int or p_repo_id <= 0
):
    fail("incomplete_ox160_permit")

if env.get("response_source") != "permitted_key_post":
    fail("non_permitted_post_source")

# AC-4: Response must bind strictly to the same run_uuid and repo_id.
if env.get("response_run_uuid") != p_uuid:
    fail("cross_run_response_rejected")
if type(env.get("response_repo_id")) is not int or env.get("response_repo_id") != p_repo_id:
    fail("cross_repo_response_rejected")

# AC-2: Strictly HTTP 201 only.
status = env.get("http_status")
if type(status) is not int or status != 201:
    fail("non_201_key_status")

payload = env.get("payload")
if not isinstance(payload, dict):
    fail("invalid_key_payload")

# AC-3: Positive integer key ID (reject bool/0/negative/string/missing).
key_id = payload.get("id")
if type(key_id) is not int or key_id <= 0:
    fail("invalid_key_id")

# AC-5: Seal typed Key201Candidate.
print(json.dumps({
    "kind": "Key201Candidate",
    "source": "permitted_key_post_201",
    "permit_id": p_permit_id,
    "run_uuid": p_uuid,
    "repo_id": p_repo_id,
    "key_id": key_id,
}))
'
}

# OX-163 AC-1..AC-5: Atomically persist an OX-169 Key201Candidate into the
# matching manifest (key_id_state=confirmed_201 + key_id in ONE fsynced atomic
# version). Any write/fsync/rename failure keeps the manifest cleanly in
# `unknown_after_request`; conflicting replays against an already-confirmed key
# ID are rejected. Does NOT grant runner DELETE capability.
commit_key_201_confirmation_from_stdin() {
    MEGA_FAULT_STEP="${MEGA_TEST_GITHUB_FAULT_KEY_CONFIRM_STEP:-}" python3 -c '
import json, os, sys

fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fail(reason):
    print("null")
    print(f"guard_stage=key_201_confirm guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
cand = env.get("candidate")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

# AC-1: Only OX-169 typed Key201Candidate is accepted.
if (
    not isinstance(cand, dict)
    or cand.get("kind") != "Key201Candidate"
    or cand.get("source") != "permitted_key_post_201"
):
    fail("missing_ox169_candidate")

c_permit_id = cand.get("permit_id")
c_uuid = cand.get("run_uuid")
c_repo_id = cand.get("repo_id")
c_key_id = cand.get("key_id")
if (
    not isinstance(c_permit_id, str) or not c_permit_id
    or not isinstance(c_uuid, str) or not c_uuid
    or type(c_repo_id) is not int or c_repo_id <= 0
    or type(c_key_id) is not int or c_key_id <= 0
):
    fail("incomplete_ox169_candidate")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

if not isinstance(manifest, dict):
    fail("corrupt_manifest")

# AC-1: Candidate must bind strictly to this manifest run_uuid & repo_id.
if manifest.get("run_uuid") != c_uuid or manifest.get("repo_id") != c_repo_id:
    fail("candidate_manifest_identity_mismatch")

cur_state = manifest.get("key_id_state")
cur_rec = manifest.get("key_state_record")

# AC-5: Reject conflicting key ID replay against an already-confirmed key record.
if cur_state == "confirmed_201":
    if (
        manifest.get("key_id") != c_key_id
        or not isinstance(cur_rec, dict)
        or cur_rec.get("permit_id") != c_permit_id
    ):
        fail("conflicting_key_confirmation_rejected")
    print(json.dumps({
        "kind": "DeployKeyConfirmed201Commit",
        "status": "already_confirmed_idempotent",
        "manifest_path": os.path.abspath(manifest_path),
        "key_id": c_key_id,
        "runner_delete_allowed": False,
    }))
    sys.exit(0)

# Must transition strictly from OX-160 unknown_after_request with matching permit_id.
if (
    cur_state != "unknown_after_request"
    or not isinstance(cur_rec, dict)
    or cur_rec.get("state") != "unknown_after_request"
    or cur_rec.get("permit_id") != c_permit_id
):
    fail("manifest_not_in_matching_unknown_state")

# AC-2: Persist confirmed_201 and key_id atomically in the same manifest version.
updated = dict(manifest)
updated["key_id_state"] = "confirmed_201"
updated["key_id"] = c_key_id
updated["key_state_record"] = {
    "kind": "DeployKeyConfirmed201State",
    "state": "confirmed_201",
    "run_uuid": c_uuid,
    "repo_id": c_repo_id,
    "permit_id": c_permit_id,
    "key_id": c_key_id,
    "runner_delete_allowed": False,
}

run_dir = os.path.dirname(os.path.abspath(manifest_path))
tmp_path = os.path.join(run_dir, f".manifest.json.keyconfirm.{os.getpid()}")
payload_bytes = (json.dumps(updated, sort_keys=True) + "\n").encode("utf-8")

# AC-3 & AC-4: Atomic 0600 temp write + fsync + replace + dir fsync.
old_umask = os.umask(0o077)
try:
    if fault_step == "temp_write":
        fail("temp_write_failed")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        if fault_step == "temp_file_fsync":
            fail("temp_file_fsync_failed")
        os.fsync(fd)
    finally:
        os.close(fd)

    if fault_step == "atomic_rename":
        fail("atomic_rename_failed")
    if fault_step == "run_dir_fsync":
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fail("run_dir_fsync_failed")

    os.replace(tmp_path, manifest_path)
    fsync_dir(run_dir)
finally:
    os.umask(old_umask)

print(json.dumps({
    "kind": "DeployKeyConfirmed201Commit",
    "status": "committed",
    "manifest_path": os.path.abspath(manifest_path),
    "key_id": c_key_id,
    "runner_delete_allowed": False,
}))
'
}

# OX-166 AC-1..AC-7: Conservative classifier for complete non-201 HTTP responses
# (401, 403, 422, 404, 5xx, etc.) from an OX-160 permitted deploy-key POST.
# Keeps persisted manifest strictly in `unknown_after_request`, emits zero
# automatic key DELETE permit, never claims key absence, and hands off to
# OX-155 manual verification.
classify_key_non201_response_from_stdin() {
    python3 -c '
import json, os, sys

def fail(reason):
    print("null")
    print(f"guard_stage=key_non201_classify guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
permit = env.get("permit")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

# AC-1: Only consumes a non-201 response from this run OX-160 permitted POST.
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "KeyPostWriteAheadPermit"
    or permit.get("cas_won") is not True
    or permit.get("key_post_permitted") is not True
):
    fail("missing_ox160_permit")

if env.get("response_source") != "permitted_key_post":
    fail("non_permitted_post_source")

status = env.get("http_status")
if type(status) is not int or status < 100 or status > 599 or status == 201:
    fail("expected_non_201_http_status")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

p_uuid = permit.get("run_uuid")
p_repo_id = permit.get("repo_id")
p_permit_id = permit.get("permit_id")
rec = manifest.get("key_state_record")
if (
    manifest.get("run_uuid") != p_uuid
    or manifest.get("repo_id") != p_repo_id
    or manifest.get("key_id_state") != "unknown_after_request"
    or not isinstance(rec, dict)
    or rec.get("permit_id") != p_permit_id
):
    fail("manifest_permit_mismatch")

# AC-2..AC-7: Conservatively keep unknown_after_request; never claim absence or permit auto DELETE.
print(json.dumps({
    "kind": "DeployKeyNon201Outcome",
    "http_status": status,
    "key_state": "unknown_after_request",
    "auto_key_delete_permitted": False,
    "key_absent_proven": False,
    "live_pass_allowed": False,
    "handoff_to": "OX-155_manual_verification",
    "run_uuid": p_uuid,
    "repo_id": p_repo_id,
}))
'
}

# OX-170 AC-1..AC-7: Conservative seal for ambiguous deploy-key POST outcomes
# (post_timeout, response_lost, confirm_persist_failed, get_self_reported_id).
# Keeps manifest strictly in `unknown_after_request`, refuses GET-based
# promotion, prohibits automatic POST retry / key DELETE, never claims key
# absence, and hands off to OX-155 manual compensation.
seal_key_ambiguous_result_from_stdin() {
    python3 -c '
import json, os, sys

ALLOWED_AMBIGUITY = {
    "post_timeout",
    "response_lost",
    "confirm_persist_failed",
    "get_self_reported_id",
}

def fail(reason):
    print("null")
    print(f"guard_stage=key_ambiguous_seal guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
permit = env.get("permit")
amb_kind = env.get("ambiguity_kind")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")
if amb_kind not in ALLOWED_AMBIGUITY:
    fail("invalid_ambiguity_kind")
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "KeyPostWriteAheadPermit"
    or permit.get("cas_won") is not True
    or permit.get("key_post_permitted") is not True
):
    fail("missing_ox160_permit")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

p_uuid = permit.get("run_uuid")
p_repo_id = permit.get("repo_id")
p_permit_id = permit.get("permit_id")
rec = manifest.get("key_state_record")
if (
    manifest.get("run_uuid") != p_uuid
    or manifest.get("repo_id") != p_repo_id
    or manifest.get("key_id_state") != "unknown_after_request"
    or manifest.get("key_id") is not None
    or not isinstance(rec, dict)
    or rec.get("permit_id") != p_permit_id
):
    fail("manifest_not_unknown_after_request")

# AC-1..AC-7: Never promote via GET, never retry POST, never allow auto DELETE, never claim absence.
print(json.dumps({
    "kind": "DeployKeyAmbiguousOutcome",
    "ambiguity_kind": amb_kind,
    "key_state": "unknown_after_request",
    "promoted_by_get": False,
    "retry_post_permitted": False,
    "auto_key_delete_permitted": False,
    "key_absent_proven": False,
    "handoff_to": "OX-155_manual_verification",
    "run_uuid": p_uuid,
    "repo_id": p_repo_id,
}))
'
}

# OX-145 AC-1..AC-2: Read-only diagnostic for an unconfirmed repo create (when
# POST was sent but no OX-144 confirmed_201 repo ID was persisted). Issues ONLY
# a single read-only GET /repos/{canonical_owner}/{repo_name} (zero POST/DELETE),
# never mutates the unconfirmed manifest or creates a RepoIdentityProof, and
# unconditionally returns `ManualCleanupRequired` for 200, 404, or any error.
diagnose_unconfirmed_repo_readonly_from_stdin() {
    require_live_opt_in
    require_live_pat_present
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"

    MEGA_API_BASE="$api_base" python3 -c '
import json, os, sys, urllib.error, urllib.request

api_base = os.environ["MEGA_API_BASE"].rstrip("/")
token = os.environ["MEGA_TEST_GITHUB_TOKEN"]

def fail(reason):
    print("null")
    print(f"guard_stage=unconfirmed_repo_diag guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

if not isinstance(manifest, dict):
    fail("corrupt_manifest")

if manifest.get("repo_id_state") != "unconfirmed" or manifest.get("repo_id") is not None:
    fail("repo_already_confirmed")

run_uuid = manifest.get("run_uuid")
owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")
if not isinstance(run_uuid, str) or not run_uuid or not isinstance(owner, str) or not owner or not isinstance(repo_name, str) or not repo_name:
    fail("incomplete_manifest")

req_path = f"/repos/{owner}/{repo_name}"
req = urllib.request.Request(
    f"{api_base}{req_path}",
    method="GET",
    headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mega2-github-sync-live-harness",
    },
)

observed_status = None
observed_error = None
try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        observed_status = resp.status
        _ = resp.read()
except urllib.error.HTTPError as exc:
    observed_status = exc.code
    _ = exc.read()
except Exception as exc:
    observed_error = type(exc).__name__

# AC-2: 200, 404, and all errors unconditionally yield ManualCleanupRequired (zero proof generated).
print(json.dumps({
    "kind": "ManualCleanupRequired",
    "status": "blocked",
    "create_proof_generated": False,
    "repo_id_state": "unconfirmed",
    "diagnostic_method": "GET",
    "diagnostic_path": req_path,
    "observed_http_status": observed_status,
    "observed_error": observed_error,
    "handoff_to": "OX-155_manual_verification",
    "next_action": "operator_cleanup_then_rerun_with_new_uuid",
    "run_uuid": run_uuid,
}))
'
}

# OX-130 AC-1..AC-5: Read-only identity revalidation for an OX-144 confirmed_201
# repo manifest. Refuses to issue GET when no confirmed 201 repo ID is persisted,
# sends ONLY GET /repos/{canonical_owner}/{repo_name} (zero DELETE/POST), and
# validates HTTP 200 strictly via OX-141 identity comparison (blocking on 404,
# HTTP/transport error, or any ID/owner/name/node_id drift).
revalidate_confirmed_repo_readonly_from_stdin() {
    require_live_opt_in
    require_live_pat_present
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"

    MEGA_API_BASE="$api_base" MEGA_SCRIPT_PATH="$0" python3 -c '
import json, os, subprocess, sys, urllib.error, urllib.request

api_base = os.environ["MEGA_API_BASE"].rstrip("/")
script_path = os.environ["MEGA_SCRIPT_PATH"]
token = os.environ["MEGA_TEST_GITHUB_TOKEN"]

def fail(reason):
    print("null")
    print(f"guard_stage=confirmed_repo_revalidate guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("corrupt_manifest")

if not isinstance(manifest, dict):
    fail("corrupt_manifest")

# AC-1: Never issue GET without a persisted OX-144 confirmed_201 repo ID.
run_uuid = manifest.get("run_uuid")
repo_id = manifest.get("repo_id")
node_id = manifest.get("repo_node_id")
owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")
if (
    manifest.get("repo_id_state") != "confirmed_201"
    or type(repo_id) is not int or repo_id <= 0
    or not isinstance(node_id, str) or not node_id.strip()
    or not isinstance(run_uuid, str) or not run_uuid
    or not isinstance(owner, str) or not owner
    or not isinstance(repo_name, str) or not repo_name
):
    fail("missing_confirmed_201_id")

# AC-2 & AC-5: Issue read-only GET strictly to manifest owner/name (zero DELETE).
req_path = f"/repos/{owner}/{repo_name}"
req = urllib.request.Request(
    f"{api_base}{req_path}",
    method="GET",
    headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mega2-github-sync-live-harness",
    },
)

try:
    with urllib.request.urlopen(req, timeout=10) as resp:
        status = resp.status
        raw = resp.read().decode("utf-8", errors="replace")
except urllib.error.HTTPError as exc:
    status = exc.code
    raw = exc.read().decode("utf-8", errors="replace")
except Exception as exc:
    fail(f"get_transport_error_{type(exc).__name__}")

if status != 200:
    fail(f"get_non_200_blocked_{status}")

try:
    payload = json.loads(raw)
except Exception:
    fail("get_invalid_json_blocked")

# AC-3 & AC-4: Delegate HTTP 200 payload comparison strictly to OX-141 guard.
ox141_in = json.dumps({
    "confirmed_create_201": {
        "kind": "RepoIdentityProof",
        "source": "create_201",
        "run_uuid": run_uuid,
        "repo_id": repo_id,
        "node_id": node_id,
        "owner": owner,
        "repo_name": repo_name,
        "full_name": f"{owner}/{repo_name}",
    },
    "http_status": status,
    "payload": payload,
})
proc = subprocess.run(
    [script_path, "--guard-repo-get-payload"],
    input=ox141_in,
    text=True,
    capture_output=True,
)
if proc.returncode != 0:
    fail("ox141_identity_drift_blocked")

verified_proof = json.loads(proc.stdout)
print(json.dumps({
    "kind": "ConfirmedRepoRevalidated",
    "status": "revalidated",
    "runner_delete_allowed": False,
    "request_method": "GET",
    "request_path": req_path,
    "verified_proof": verified_proof,
}))
'
}

# OX-99 AC-1..AC-8: Mock fixture provisioning pipeline enforcing conservative
# blocking on non-201 / permission denials (401/403/422) and ambiguous results.
# Persists write-ahead `unknown_after_request` BEFORE repo/key POSTs, stops all
# downstream writes (no key POST after repo failure, no worker start, no live
# PASS, zero automatic DELETE), and refuses duplicate POSTs on retries against
# durable `unknown_after_request` state. Real network dispatch remains blocked
# by LIVE_DISPATCH_ENABLED=0 until OX-238.
provision_fixture_mock_from_stdin() {
    require_live_opt_in
    require_live_pat_present
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"

    MEGA_API_BASE="$api_base" python3 -c '
import json, os, sys, urllib.error, urllib.request

api_base = os.environ["MEGA_API_BASE"].rstrip("/")
token = os.environ["MEGA_TEST_GITHUB_TOKEN"]

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def atomic_save(manifest_path, data):
    run_dir = os.path.dirname(os.path.abspath(manifest_path))
    tmp_path = os.path.join(run_dir, f".manifest.json.prov.{os.getpid()}")
    raw = (json.dumps(data, sort_keys=True) + "\n").encode("utf-8")
    old_umask = os.umask(0o077)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, raw)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, manifest_path)
        fsync_dir(run_dir)
    finally:
        os.umask(old_umask)

def blocked(stage, reason, extra=None):
    out = {
        "kind": "FixtureProvisionBlocked",
        "stage": stage,
        "reason": reason,
        "status": "blocked_manual",
        "worker_started": False,
        "live_pass": False,
        "auto_delete_sent": 0,
        "handoff_to": "OX-155_manual_verification",
    }
    if extra:
        out.update(extra)
    print(json.dumps(out))
    print(f"guard_stage=fixture_provision guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def post_json(path, body_obj):
    req = urllib.request.Request(
        f"{api_base}{path}",
        data=json.dumps(body_obj).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "mega2-github-sync-live-harness",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace"), None
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace"), None
    except Exception as exc:
        return None, "", type(exc).__name__

try:
    env = json.loads(sys.stdin.read())
except Exception:
    blocked("input", "invalid_envelope_json")

manifest_path = env.get("manifest_path") if isinstance(env, dict) else None
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    blocked("input", "manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    blocked("input", "corrupt_manifest")

run_uuid = manifest.get("run_uuid")
ns_kind = manifest.get("namespace_kind")
owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")

# AC-7 & AC-8: Durable unknown repo state blocks automatic retry with zero POSTs.
if manifest.get("repo_id_state") == "unknown_after_request":
    blocked("repo_create", "repo_unknown_no_retry", {"repo_id_state": "unknown_after_request", "key_post_sent": 0})

# Step 1: Repo create (with write-ahead unknown_after_request before POST).
if manifest.get("repo_id_state") == "unconfirmed":
    manifest["repo_id_state"] = "unknown_after_request"
    atomic_save(manifest_path, manifest)

    repo_path = "/user/repos" if ns_kind == "personal" else f"/orgs/{owner}/repos"
    status, raw, err = post_json(repo_path, {"name": repo_name, "private": True, "auto_init": False})
    if err is not None:
        blocked("repo_create", f"repo_post_ambiguous_{err}", {"repo_id_state": "unknown_after_request", "key_post_sent": 0})
    if status != 201:
        blocked("repo_create", f"repo_create_non_201_{status}", {"http_status": status, "repo_id_state": "unknown_after_request", "key_post_sent": 0})
    try:
        payload = json.loads(raw)
    except Exception:
        blocked("repo_create", "repo_create_ambiguous_json", {"repo_id_state": "unknown_after_request", "key_post_sent": 0})

    repo_id = payload.get("id") if isinstance(payload, dict) else None
    node_id = payload.get("node_id") if isinstance(payload, dict) else None
    if type(repo_id) is not int or repo_id <= 0 or not isinstance(node_id, str) or not node_id.strip():
        blocked("repo_create", "repo_create_missing_201_id", {"repo_id_state": "unknown_after_request", "key_post_sent": 0})

    manifest["repo_id_state"] = "confirmed_201"
    manifest["repo_id"] = repo_id
    manifest["repo_node_id"] = node_id
    if manifest.get("key_id_state") == "unconfirmed":
        manifest["key_id_state"] = "not_attempted"
    atomic_save(manifest_path, manifest)

# AC-7 & AC-8: Durable unknown key state blocks automatic retry with zero POSTs.
if manifest.get("key_id_state") == "unknown_after_request":
    blocked("deploy_key_create", "key_unknown_no_retry", {"key_id_state": "unknown_after_request"})

# Step 2: Deploy-key create (with write-ahead unknown_after_request before POST).
if manifest.get("key_id_state") in ("not_attempted", "unconfirmed"):
    manifest["key_id_state"] = "unknown_after_request"
    atomic_save(manifest_path, manifest)

    key_path = f"/repos/{owner}/{repo_name}/keys"
    status, raw, err = post_json(
        key_path,
        {
            "title": f"mega2-gs-live-{run_uuid}",
            "key": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl",
            "read_only": False,
        },
    )
    if err is not None:
        blocked("deploy_key_create", f"key_post_ambiguous_{err}", {"key_id_state": "unknown_after_request"})
    if status != 201:
        blocked("deploy_key_create", f"key_create_non_201_{status}", {"http_status": status, "key_id_state": "unknown_after_request"})
    try:
        kpayload = json.loads(raw)
    except Exception:
        blocked("deploy_key_create", "key_create_ambiguous_json", {"key_id_state": "unknown_after_request"})
    key_id = kpayload.get("id") if isinstance(kpayload, dict) else None
    if type(key_id) is not int or key_id <= 0:
        blocked("deploy_key_create", "key_create_missing_201_id", {"key_id_state": "unknown_after_request"})

    manifest["key_id_state"] = "confirmed_201"
    manifest["key_id"] = key_id
    atomic_save(manifest_path, manifest)

print(json.dumps({
    "kind": "FixtureProvisionReady",
    "status": "provisioned_mock",
    "repo_id": manifest["repo_id"],
    "key_id": manifest["key_id"],
    "worker_started": False,
    "live_pass": False,
    "auto_delete_sent": 0,
}))
'
}

# OX-134 AC-1..AC-4: Run-scoped isolated test DB cleanup helper.
# Deletes ONLY rows matching the given run_uuid from the isolated live-test DB
# (`MEGA_TEST_GITHUB_DB_PATH`, defaulting to `<run_root>/live_runs.sqlite3`),
# preserves other runs' rows and this run's manifest, is idempotent on repeat
# invocations, returns status=blocked (exit 4) on any DB failure, and sends
# zero remote REST requests.
cleanup_local_test_db_for_run() {
    local run_uuid="$1"
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"
    local db_path="${MEGA_TEST_GITHUB_DB_PATH:-${run_root}/live_runs.sqlite3}"

    MEGA_CLEANUP_UUID="$run_uuid" MEGA_DB_PATH="$db_path" python3 -c '
import json, os, re, sqlite3, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_uuid = os.environ.get("MEGA_CLEANUP_UUID", "")
db_path = os.environ["MEGA_DB_PATH"]

if not UUID_RE.match(run_uuid):
    print("guard_stage=local_test_db_cleanup guard_reason=invalid_run_uuid", file=sys.stderr)
    sys.exit(4)

if not os.path.lexists(db_path):
    print(json.dumps({
        "kind": "LocalTestDbCleanupResult",
        "run_uuid": run_uuid,
        "status": "already_absent",
        "rows_deleted": 0,
        "manifest_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(0)

try:
    conn = sqlite3.connect(db_path)
    try:
        cur = conn.execute("DELETE FROM live_run_state WHERE run_uuid = ?", (run_uuid,))
        deleted = cur.rowcount if cur.rowcount is not None else 0
        conn.commit()
    finally:
        conn.close()
except (sqlite3.Error, OSError) as exc:
    print(f"guard_stage=local_test_db_cleanup guard_reason=db_cleanup_blocked detail={type(exc).__name__}", file=sys.stderr)
    print(json.dumps({
        "kind": "LocalTestDbCleanupResult",
        "run_uuid": run_uuid,
        "status": "blocked",
        "rows_deleted": 0,
        "manifest_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(4)

print(json.dumps({
    "kind": "LocalTestDbCleanupResult",
    "run_uuid": run_uuid,
    "status": "deleted" if deleted > 0 else "already_absent",
    "rows_deleted": deleted,
    "manifest_preserved": True,
    "remote_requests": 0,
}))
'
}

# OX-128 AC-1..AC-8: Literal `--cleanup-only --run-uuid <uuid>` local
# compensation coordinator entrypoint. Admits ONLY an OX-143 same-run manifest
# whose run_uuid matches the requested UUID, delivers ONE UUID-scoped
# LocalCleanupPlan to the local coordinator, dispatches OX-23 (private key),
# OX-204 (vault secret), and OX-134 (test DB) in order, propagates coordinator
# or helper failures as non-zero exit while preserving manifest.json and the
# source run directory (owned by OX-376/OX-379), and makes zero external REST
# requests.
run_cleanup_only_for_run() {
    local run_uuid="$1"
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"
    local manifest_override="${MEGA_TEST_GITHUB_MANIFEST_PATH:-}"
    local fault_coordinator="${MEGA_TEST_GITHUB_FAULT_CLEANUP_COORDINATOR:-0}"

    local plan_json=""
    local admit_rc=0
    plan_json="$(MEGA_CLEANUP_UUID="$run_uuid" \
        MEGA_RUN_ROOT="$run_root" \
        MEGA_MANIFEST_OVERRIDE="$manifest_override" \
        python3 -c '
import json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_uuid = os.environ.get("MEGA_CLEANUP_UUID", "")
run_root = os.environ["MEGA_RUN_ROOT"]
override = os.environ.get("MEGA_MANIFEST_OVERRIDE", "")

def reject(reason):
    print(f"guard_stage=cleanup_only guard_reason={reason}", file=sys.stderr)
    print(json.dumps({
        "kind": "LocalCleanupOnlyResult",
        "status": "rejected",
        "reason": reason,
        "run_uuid": run_uuid,
        "plan_deliveries": 0,
        "helper_invocations": [],
        "manifest_preserved": True,
        "run_dir_preserved": True,
        "remote_requests": 0,
    }))
    sys.exit(4)

# AC-1 & AC-2: Missing or malformed run UUID exits non-zero with zero helper calls.
if not run_uuid:
    reject("missing_run_uuid")
if not UUID_RE.match(run_uuid):
    reject("invalid_run_uuid")

# AC-3 & AC-4: Admit ONLY an OX-143 same-run manifest matching this run UUID.
expected_manifest = os.path.abspath(os.path.join(run_root, run_uuid, "manifest.json"))
manifest_path = os.path.abspath(override) if override else expected_manifest
if not os.path.isfile(manifest_path):
    reject("manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    reject("manifest_corrupt")

if not isinstance(manifest, dict):
    reject("manifest_corrupt")

manifest_uuid = manifest.get("run_uuid")
repo_name = manifest.get("repo_name")
ns_kind = manifest.get("namespace_kind")
canonical_owner = manifest.get("canonical_owner")

if manifest_uuid != run_uuid:
    reject("manifest_uuid_mismatch")
if (
    repo_name != f"mega2-gs-live-{run_uuid}"
    or ns_kind not in ("personal", "org")
    or not isinstance(canonical_owner, str)
    or not canonical_owner
):
    reject("manifest_identity_invalid")
if not override and os.path.basename(os.path.dirname(manifest_path)) != run_uuid:
    reject("manifest_dir_uuid_mismatch")

# AC-5: Construct the single UUID-scoped CleanupPlan for one-time coordinator delivery.
print(json.dumps({
    "kind": "LocalCleanupPlan",
    "run_uuid": run_uuid,
    "manifest_path": manifest_path,
    "steps": [
        "OX-23:cleanup_local_private_key",
        "OX-204:cleanup_local_vault_secret",
        "OX-134:cleanup_local_test_db",
    ],
    "remote_requests": 0,
}))
')" || admit_rc=$?

    if [[ "$admit_rc" -ne 0 ]]; then
        printf '%s\n' "$plan_json"
        exit "$admit_rc"
    fi

    # AC-6: Coordinator failure exits non-zero while preserving manifest and run dir.
    if [[ "$fault_coordinator" == "1" ]]; then
        emit_guard "cleanup_only" "coordinator_failed" "injected coordinator failure"
        MEGA_PLAN_JSON="$plan_json" python3 -c '
import json, os
plan = json.loads(os.environ["MEGA_PLAN_JSON"])
print(json.dumps({
    "kind": "LocalCleanupOnlyResult",
    "status": "failed",
    "reason": "coordinator_failed",
    "run_uuid": plan["run_uuid"],
    "plan_deliveries": 1,
    "cleanup_plan": plan,
    "helper_invocations": [],
    "failed_helpers": ["coordinator"],
    "manifest_preserved": True,
    "run_dir_preserved": True,
    "remote_requests": 0,
}))
'
        exit 4
    fi

    # AC-5..AC-8: Deliver CleanupPlan once to local coordinator -> dispatch OX-23, OX-204, OX-134 in order.
    local key_out="" key_rc=0
    key_out="$(cleanup_local_private_key_for_run "$run_uuid")" || key_rc=$?

    local vault_out="" vault_rc=0
    vault_out="$(cleanup_local_vault_secret_for_run "$run_uuid")" || vault_rc=$?

    local db_out="" db_rc=0
    db_out="$(cleanup_local_test_db_for_run "$run_uuid")" || db_rc=$?

    local final_rc=0
    if [[ "$key_rc" -ne 0 || "$vault_rc" -ne 0 || "$db_rc" -ne 0 ]]; then
        final_rc=4
    fi

    MEGA_PLAN_JSON="$plan_json" \
    MEGA_KEY_OUT="$key_out" MEGA_KEY_RC="$key_rc" \
    MEGA_VAULT_OUT="$vault_out" MEGA_VAULT_RC="$vault_rc" \
    MEGA_DB_OUT="$db_out" MEGA_DB_RC="$db_rc" \
    python3 -c '
import json, os

plan = json.loads(os.environ["MEGA_PLAN_JSON"])
def parse_out(raw):
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw}

helpers = [
    ("OX-23", "cleanup_local_private_key", int(os.environ["MEGA_KEY_RC"]), parse_out(os.environ["MEGA_KEY_OUT"])),
    ("OX-204", "cleanup_local_vault_secret", int(os.environ["MEGA_VAULT_RC"]), parse_out(os.environ["MEGA_VAULT_OUT"])),
    ("OX-134", "cleanup_local_test_db", int(os.environ["MEGA_DB_RC"]), parse_out(os.environ["MEGA_DB_OUT"])),
]
failed = [card for card, _name, rc, _res in helpers if rc != 0]
manifest_still_present = os.path.isfile(plan["manifest_path"])
run_dir_still_present = os.path.isdir(os.path.dirname(plan["manifest_path"]))

print(json.dumps({
    "kind": "LocalCleanupOnlyResult",
    "status": "completed" if not failed else "failed",
    "reason": None if not failed else "helper_failed",
    "run_uuid": plan["run_uuid"],
    "plan_deliveries": 1,
    "cleanup_plan": plan,
    "helper_invocations": [
        {"card": card, "helper": name, "exit_code": rc, "result": res}
        for card, name, rc, res in helpers
    ],
    "failed_helpers": failed,
    "manifest_preserved": manifest_still_present,
    "run_dir_preserved": run_dir_still_present,
    "remote_requests": 0,
}))
'
    exit "$final_rc"
}

# OX-212 AC-1..AC-6: Independent read-only same-UUID local zero-residue
# verifier for the original held-open live case. Does NOT trust cleanup-only
# exit 0 alone; admits ONLY a manifest matching expected_run_uuid, re-checks
# private key (OX-23), isolated vault secret (OX-204), and run-scoped test DB
# row (OX-134), and constructs `LocalCleanupProof` ONLY when all three return
# trusted `absent`. Holds zero network transport handles and preserves the
# source manifest and run directory for OX-376/OX-379.
verify_local_absence_from_stdin() {
    local run_root="${MEGA_TEST_GITHUB_RUN_ROOT:-${TMPDIR:-/tmp}/mega2-gs-live-runs}"
    local vault_root="${MEGA_TEST_GITHUB_VAULT_ROOT:-${run_root}/vault}"
    local db_path="${MEGA_TEST_GITHUB_DB_PATH:-${run_root}/live_runs.sqlite3}"

    MEGA_RUN_ROOT="$run_root" \
    MEGA_VAULT_ROOT="$vault_root" \
    MEGA_DB_PATH="$db_path" \
    MEGA_FAULT_CHECK="${MEGA_TEST_GITHUB_FAULT_CHECK_LOCAL:-}" \
    python3 -c '
import errno, json, os, re, sqlite3, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_root = os.environ["MEGA_RUN_ROOT"]
vault_root = os.environ["MEGA_VAULT_ROOT"]
db_path = os.environ["MEGA_DB_PATH"]
fault_check = os.environ.get("MEGA_FAULT_CHECK", "")

def fail(reason, detail=""):
    print("null")
    suffix = f" detail={detail}" if detail else ""
    print(f"guard_stage=local_absence_verify guard_reason={reason}{suffix}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
manifest_path = env.get("manifest_path")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("manifest_corrupt")

# AC-1: Accept ONLY manifest with exact same run UUID as held-open case.
if (
    not isinstance(manifest, dict)
    or manifest.get("run_uuid") != expected_uuid
    or manifest.get("repo_name") != f"mega2-gs-live-{expected_uuid}"
):
    fail("manifest_uuid_mismatch")

def check_file_absent(path, fault_name):
    if fault_check == fault_name:
        return "check_error"
    try:
        os.lstat(path)
        return "present"
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return "absent"
        return "check_error"

# AC-2: Re-check temporary private key absence.
priv_key_path = os.path.join(run_root, expected_uuid, "id_ed25519")
priv_state = check_file_absent(priv_key_path, "private_key")

# AC-3: Re-check isolated vault secret absence.
vault_secret_path = os.path.join(vault_root, expected_uuid, "ssh_key.secret")
vault_state = check_file_absent(vault_secret_path, "vault_secret")

# AC-4: Re-check run-scoped isolated test DB row absence (read-only).
if fault_check == "test_db":
    db_state = "check_error"
elif not os.path.exists(db_path):
    db_state = "absent"
else:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM live_run_state WHERE run_uuid = ?",
                (expected_uuid,),
            ).fetchone()
            count = int(row[0]) if row is not None else 0
            db_state = "absent" if count == 0 else "present"
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        db_state = "check_error"

# AC-5: Seal LocalCleanupProof ONLY if all three trusted checks are strictly absent.
checks = {
    "private_key": priv_state,
    "vault_secret": vault_state,
    "test_db": db_state,
}
if priv_state != "absent" or vault_state != "absent" or db_state != "absent":
    fail(
        "local_residue_or_check_error",
        f"private_key={priv_state},vault_secret={vault_state},test_db={db_state}",
    )

# AC-6: Zero network handles / requests; preserve source manifest and run dir.
print(json.dumps({
    "kind": "LocalCleanupProof",
    "run_uuid": expected_uuid,
    "manifest_path": os.path.abspath(manifest_path),
    "checks": checks,
    "manifest_preserved": os.path.isfile(manifest_path),
    "run_dir_preserved": os.path.isdir(os.path.dirname(os.path.abspath(manifest_path))),
    "network_handles": 0,
    "remote_requests": 0,
}))
'
}

# OX-131 AC-1..AC-4: First-push SSH receive-pack advertisement normalization
# guard. Parses raw pkt-line bytes (or hex/base64-encoded wire bytes) matching
# `ceres::github_sync::send_pack::parse_advertisement`: normalizes the legal
# empty-repo no-refs sentinel (`ZERO_OID capabilities^{}\0...` + `0000`) to
# `main_tip = ZERO_OID`, rejects any non-zero `refs/heads/main` OID or
# malformed pkt-line / missing `report-status` BEFORE any B3 change set or SSH
# ref-update/pack write. Pure offline; zero network I/O.
guard_first_advertisement_from_stdin() {
    python3 -c '
import base64, json, re, sys

ZERO_OID = "0" * 40
HEX40_RE = re.compile(r"^[0-9a-fA-F]{40}$")

def fail(reason):
    print("null")
    print(f"guard_stage=first_advertisement guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

raw = None
if isinstance(env.get("raw_pkt_b64"), str):
    try:
        raw = base64.b64decode(env["raw_pkt_b64"].encode("ascii"), validate=True)
    except Exception:
        fail("malformed_advertisement")
elif isinstance(env.get("raw_pkt_hex"), str):
    try:
        raw = bytes.fromhex(env["raw_pkt_hex"])
    except Exception:
        fail("malformed_advertisement")
else:
    fail("missing_advertisement_bytes")

pos = 0
n = len(raw)
saw_flush = False
first_data = True
main_tip = ZERO_OID
saw_main = False
saw_no_refs_sentinel = False
capabilities = set()

while pos < n:
    if pos + 4 > n:
        fail("malformed_advertisement")
    len_hex = raw[pos:pos + 4]
    try:
        pkt_len = int(len_hex.decode("ascii"), 16)
    except Exception:
        fail("malformed_advertisement")
    pos += 4
    if pkt_len == 0:
        saw_flush = True
        break
    if pkt_len in (1, 2) or pkt_len < 4 or pos + (pkt_len - 4) > n:
        fail("malformed_advertisement")
    payload = raw[pos:pos + (pkt_len - 4)]
    pos += (pkt_len - 4)
    if payload.endswith(b"\n"):
        payload = payload[:-1]
    if not payload:
        first_data = False
        continue
    nul_idx = payload.find(b"\x00")
    if nul_idx != -1:
        if not first_data:
            fail("malformed_advertisement")
        oid_ref = payload[:nul_idx]
        caps_bytes = payload[nul_idx + 1:]
    else:
        oid_ref = payload
        caps_bytes = None
    first_data = False

    sp = oid_ref.find(b" ")
    if sp == -1:
        fail("malformed_advertisement")
    try:
        oid = oid_ref[:sp].decode("utf-8")
        ref_name = oid_ref[sp + 1:].decode("utf-8")
    except UnicodeDecodeError:
        fail("malformed_advertisement")
    if not HEX40_RE.match(oid) or not ref_name:
        fail("malformed_advertisement")
    oid_lower = oid.lower()

    if ref_name == "capabilities^{}":
        if oid_lower != ZERO_OID:
            fail("malformed_advertisement")
        saw_no_refs_sentinel = True
    elif ref_name == "refs/heads/main":
        saw_main = True
        main_tip = oid_lower

    if caps_bytes is not None:
        try:
            caps_str = caps_bytes.decode("utf-8")
        except UnicodeDecodeError:
            fail("malformed_advertisement")
        for cap in caps_str.split():
            if cap:
                capabilities.add(cap)

if not saw_flush:
    fail("malformed_advertisement")

if "report-status" not in capabilities:
    fail("missing_report_status_capability")

# AC-2: Reject any non-zero refs/heads/main before ref-update/pack write.
if main_tip != ZERO_OID:
    fail("non_zero_main_tip")

# Require either explicit empty-repo no-refs sentinel or explicit zero main tip.
if not saw_no_refs_sentinel and not saw_main:
    fail("malformed_advertisement")

# AC-1 & AC-4: Normalized ZERO_OID with zero B3 changeset and zero SSH writes.
print(json.dumps({
    "kind": "FirstPushAdvertisementGuard",
    "main_tip": ZERO_OID,
    "saw_no_refs_sentinel": saw_no_refs_sentinel,
    "capabilities": sorted(capabilities),
    "empty_repo_verified": True,
    "b3_changeset_created": False,
    "ssh_write_count": 0,
}))
'
}

# OX-124 AC-1..AC-5: First-push B3/outbox pre-send state gate. Consumes an
# OX-131 `FirstPushAdvertisementGuard` (main_tip == ZERO_OID), verifies the
# B3 change set candidate OID-1, the pre-send visible pending outbox row, and
# exact `have == []`, and emits a typed `FirstPushPreSendPermit` for OX-156.
# Rejects non-zero remote main, missing/non-pending outbox, or non-empty have
# with zero ReceivePack::write_pack invocations. Pure offline; zero network I/O.
guard_first_pre_send_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40

def fail(reason):
    print("null")
    print(f"guard_stage=first_pre_send guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

run_uuid = env.get("run_uuid")
binding_id = env.get("binding_id")
if not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid):
    fail("invalid_run_uuid")
if not isinstance(binding_id, str) or not binding_id.strip():
    fail("invalid_binding_id")

# AC-4: Must consume a valid OX-131 empty-repo FirstPushAdvertisementGuard.
adv = env.get("advertisement_guard")
if (
    not isinstance(adv, dict)
    or adv.get("kind") != "FirstPushAdvertisementGuard"
    or adv.get("empty_repo_verified") is not True
    or adv.get("main_tip") != ZERO_OID
):
    fail("non_zero_or_invalid_advertisement")

# AC-1: B3 change set must produce a valid non-zero candidate OID-1.
oid1 = env.get("candidate_oid_1")
if not isinstance(oid1, str) or not HEX40_RE.match(oid1.lower()) or oid1.lower() == ZERO_OID:
    fail("invalid_candidate_oid_1")
oid1 = oid1.lower()

# AC-2 & AC-4: Outbox row must be visible pre-send and pending for this binding & OID-1.
outbox = env.get("outbox_row")
if not isinstance(outbox, dict):
    fail("missing_outbox_row")
ob_id = outbox.get("id")
ob_binding = outbox.get("binding_id")
ob_oid = outbox.get("new_oid")
ob_status = outbox.get("status")
if (
    type(ob_id) is not int or ob_id <= 0
    or ob_binding != binding_id
    or not isinstance(ob_oid, str) or ob_oid.lower() != oid1
    or ob_status != "pending"
):
    fail("outbox_not_pending_for_candidate")

# AC-3: Empty-repo first push have MUST be strictly [].
have = env.get("have")
if not isinstance(have, list) or len(have) != 0:
    fail("first_push_have_must_be_empty")

# AC-5: Seal typed FirstPushPreSendPermit for OX-156 (zero write_pack before permit).
print(json.dumps({
    "kind": "FirstPushPreSendPermit",
    "run_uuid": run_uuid,
    "binding_id": binding_id,
    "remote_old_oid": ZERO_OID,
    "candidate_oid_1": oid1,
    "outbox_row_id": ob_id,
    "outbox_status": "pending",
    "have": [],
    "write_pack_calls_before_permit": 0,
}))
'
}

# OX-156 AC-1..AC-5: Structural guard for the single first-push send entrypoint
# (`ReceivePack::write_pack`). Requires a valid OX-124 `FirstPushPreSendPermit`,
# enforces `ReceivePack::write_pack` as the exclusive send path, forbids direct
# ref-update or direct pack bypass writes, and verifies wire byte order
# (ref-update pkt-line + flush `0000` strictly preceding `PACK` bytes).
guard_first_send_dispatch_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40

def fail(reason):
    print("null")
    print(f"guard_stage=first_send_dispatch guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1: Must hold a valid OX-124 FirstPushPreSendPermit acquired prior to send.
permit = env.get("permit")
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "FirstPushPreSendPermit"
    or not isinstance(permit.get("run_uuid"), str)
    or not UUID_RE.match(permit["run_uuid"])
    or not isinstance(permit.get("binding_id"), str)
    or not permit["binding_id"].strip()
    or permit.get("remote_old_oid") != ZERO_OID
    or permit.get("have") != []
    or not isinstance(permit.get("candidate_oid_1"), str)
    or not HEX40_RE.match(permit["candidate_oid_1"].lower())
    or permit["candidate_oid_1"].lower() == ZERO_OID
):
    fail("missing_ox124_permit")

oid1 = permit["candidate_oid_1"].lower()

# AC-2: First push may only dispatch through ReceivePack::write_pack.
if env.get("dispatch_entrypoint") != "ReceivePack::write_pack":
    fail("disallowed_send_entrypoint")

# AC-4 & AC-5: Direct SSH writes bypassing ReceivePack::write_pack are forbidden.
if env.get("direct_ref_update_writes", 0) != 0:
    fail("bypass_direct_ref_update_forbidden")
if env.get("direct_pack_writes", 0) != 0:
    fail("bypass_direct_pack_forbidden")

# AC-3: Wire bytes must carry ref-update pkt-line + flush 0000 BEFORE PACK magic.
wire_hex = env.get("wire_bytes_hex")
if not isinstance(wire_hex, str) or not wire_hex:
    fail("missing_wire_bytes")
try:
    wire = bytes.fromhex(wire_hex)
except Exception:
    fail("invalid_wire_bytes_hex")

if len(wire) < 8:
    fail("invalid_wire_order")

try:
    cmd_pkt_len = int(wire[:4].decode("ascii"), 16)
except Exception:
    fail("invalid_wire_order")

if cmd_pkt_len < 4 or cmd_pkt_len + 4 > len(wire):
    fail("invalid_wire_order")

cmd_payload = wire[4:cmd_pkt_len]
flush_pkt = wire[cmd_pkt_len:cmd_pkt_len + 4]
pack_bytes = wire[cmd_pkt_len + 4:]

if flush_pkt != b"0000":
    fail("invalid_wire_order")

expected_prefix = f"{ZERO_OID} {oid1} refs/heads/main".encode("ascii")
if not cmd_payload.startswith(expected_prefix):
    fail("invalid_wire_order")

if not pack_bytes.startswith(b"PACK"):
    fail("invalid_wire_order")

print(json.dumps({
    "kind": "FirstPushDispatchResult",
    "run_uuid": permit["run_uuid"],
    "binding_id": permit["binding_id"],
    "candidate_oid_1": oid1,
    "entrypoint": "ReceivePack::write_pack",
    "ref_update_precedes_pack": True,
    "command_bytes": cmd_pkt_len + 4,
    "pack_bytes": len(pack_bytes),
    "direct_bypass_writes": 0,
}))
'
}

# OX-213 AC-1..AC-7: Same-run typed positive receipt (`VerifiedFirstPushReceipt`)
# constructor consuming an OX-156 `FirstPushDispatchResult`, parsed GS-15 report
# (`unpack == ok`, exact single `ok refs/heads/main`), and receive-pack process
# `exit_code == 0` uniformly across mock and real SSH transports. Rejects `ng`
# reports, non-zero exit codes, missing/zero OID-1, and cross-run mismatches.
build_first_push_receipt_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40

def fail(reason):
    print("null")
    print(f"guard_stage=first_push_receipt guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")

dispatch = env.get("dispatch_result")
if (
    not isinstance(dispatch, dict)
    or dispatch.get("kind") != "FirstPushDispatchResult"
    or dispatch.get("entrypoint") != "ReceivePack::write_pack"
    or dispatch.get("ref_update_precedes_pack") is not True
):
    fail("missing_ox156_dispatch_result")

# AC-1 & AC-7: Strict same-run UUID binding.
if dispatch.get("run_uuid") != expected_uuid:
    fail("cross_run_uuid_mismatch")

# AC-2 & AC-7: Strict non-zero 40-hex OID-1 binding.
oid1 = dispatch.get("candidate_oid_1")
if not isinstance(oid1, str) or not HEX40_RE.match(oid1.lower()) or oid1.lower() == ZERO_OID:
    fail("missing_or_invalid_oid_1")
oid1 = oid1.lower()

binding_id = dispatch.get("binding_id")
if not isinstance(binding_id, str) or not binding_id.strip():
    fail("invalid_binding_id")

transport_kind = env.get("transport_kind")
if transport_kind not in ("mock", "real_ssh"):
    fail("invalid_transport_kind")

# AC-5: Receive-pack process must exit strictly with integer 0.
exit_code = env.get("receive_pack_exit_code")
if type(exit_code) is not int or exit_code != 0:
    fail("non_zero_receive_pack_exit")

# AC-3, AC-4, AC-6: Parsed GS-15 report must have unpack=ok and exact single ok refs/heads/main.
report = env.get("gs15_report")
if not isinstance(report, dict):
    fail("missing_gs15_report")
if report.get("unpack_status") != "ok":
    fail("gs15_unpack_not_ok")

refs = report.get("ref_results")
if not isinstance(refs, list) or len(refs) != 1:
    fail("gs15_ref_results_invalid")
ref0 = refs[0]
if (
    not isinstance(ref0, dict)
    or ref0.get("status") != "ok"
    or ref0.get("ref_name") != "refs/heads/main"
):
    fail("gs15_main_ref_not_ok")

print(json.dumps({
    "kind": "VerifiedFirstPushReceipt",
    "run_uuid": expected_uuid,
    "binding_id": binding_id,
    "oid_1": oid1,
    "transport_kind": transport_kind,
    "unpack": "ok",
    "ref_name": "refs/heads/main",
    "ref_status": "ok",
    "receive_pack_exit_code": 0,
}))
'
}

# OX-125 AC-1..AC-7: Incremental push B3/outbox pre-send state gate. Consumes
# ONLY a same-run OX-213 `VerifiedFirstPushReceipt`, verifies second B3 change
# set OID-2 != OID-1, pre-send pending outbox row, and exact `have == [OID-1]`,
# and emits typed `IncrementalPushPreSendPermit` (shared by mock and real
# transports) with zero second `ReceivePack::write_pack` calls prior to permit.
guard_incremental_pre_send_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40

def fail(reason):
    print("null")
    print(f"guard_stage=incremental_pre_send guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
binding_id = env.get("binding_id")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")
if not isinstance(binding_id, str) or not binding_id.strip():
    fail("invalid_binding_id")

# AC-1 & AC-6: Accept ONLY same-run OX-213 VerifiedFirstPushReceipt.
rec = env.get("first_push_receipt")
if (
    not isinstance(rec, dict)
    or rec.get("kind") != "VerifiedFirstPushReceipt"
    or rec.get("run_uuid") != expected_uuid
    or rec.get("binding_id") != binding_id
    or rec.get("unpack") != "ok"
    or rec.get("ref_name") != "refs/heads/main"
    or rec.get("ref_status") != "ok"
    or type(rec.get("receive_pack_exit_code")) is not int
    or rec.get("receive_pack_exit_code") != 0
):
    fail("invalid_or_cross_run_first_receipt")

oid1 = rec.get("oid_1")
if not isinstance(oid1, str) or not HEX40_RE.match(oid1.lower()) or oid1.lower() == ZERO_OID:
    fail("invalid_first_receipt_oid_1")
oid1 = oid1.lower()

# AC-2 & AC-3: Second B3 change set must produce valid non-zero OID-2 != OID-1.
oid2 = env.get("candidate_oid_2")
if (
    not isinstance(oid2, str)
    or not HEX40_RE.match(oid2.lower())
    or oid2.lower() == ZERO_OID
    or oid2.lower() == oid1
):
    fail("invalid_or_unchanged_oid_2")
oid2 = oid2.lower()

# AC-4: Second outbox row must be visible and pending pre-send for OID-2.
outbox = env.get("outbox_row")
if not isinstance(outbox, dict):
    fail("missing_second_outbox_row")
ob_id = outbox.get("id")
ob_binding = outbox.get("binding_id")
ob_oid = outbox.get("new_oid")
ob_status = outbox.get("status")
if (
    type(ob_id) is not int or ob_id <= 0
    or ob_binding != binding_id
    or not isinstance(ob_oid, str) or ob_oid.lower() != oid2
    or ob_status != "pending"
):
    fail("outbox_not_pending_for_oid_2")

# AC-5 & AC-6: Incremental push have MUST be strictly [OID-1].
have = env.get("have")
if (
    not isinstance(have, list)
    or len(have) != 1
    or not isinstance(have[0], str)
    or have[0].lower() != oid1
):
    fail("incremental_have_must_equal_oid_1")

# AC-7: Seal typed IncrementalPushPreSendPermit (shared across mock and real transports).
print(json.dumps({
    "kind": "IncrementalPushPreSendPermit",
    "run_uuid": expected_uuid,
    "binding_id": binding_id,
    "remote_old_oid": oid1,
    "candidate_oid_2": oid2,
    "outbox_row_id": ob_id,
    "outbox_status": "pending",
    "have": [oid1],
    "second_write_pack_calls_before_permit": 0,
}))
'
}

# OX-382 AC-1..AC-8: Same-run incremental push typed positive receipt
# (`VerifiedSecondPushReceipt`) constructor. Requires exact match across the
# OX-143 manifest run_uuid & repo identity, this invocation's OX-125
# `IncrementalPushPreSendPermit`, SSH receive-pack exit=0, GS-15 `unpack == ok`,
# exact single `ok refs/heads/main`, and reported OID == permit `OID-2`.
# Any `ng`, missing/duplicate ref, unpack error, non-zero SSH exit, repo drift,
# or cross-run permit refuses receipt construction (outputs `null`, exit 4).
build_second_push_receipt_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40

def fail(reason):
    print("null")
    print(f"guard_stage=second_push_receipt guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest = env.get("manifest")
if not isinstance(manifest, dict):
    fail("missing_manifest")
run_uuid = manifest.get("run_uuid")
m_owner = manifest.get("canonical_owner")
m_repo = manifest.get("repo_name")
m_repo_id = manifest.get("repo_id")
m_node_id = manifest.get("repo_node_id")
if (
    not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid)
    or not isinstance(m_owner, str) or not m_owner
    or not isinstance(m_repo, str) or m_repo != f"mega2-gs-live-{run_uuid}"
):
    fail("invalid_manifest_identity")

# AC-2: Repo identity must match manifest repo identity exactly.
repo_id_obj = env.get("repo_identity")
if (
    not isinstance(repo_id_obj, dict)
    or repo_id_obj.get("canonical_owner") != m_owner
    or repo_id_obj.get("repo_name") != m_repo
):
    fail("repo_identity_mismatch")
if m_repo_id is not None and repo_id_obj.get("repo_id") != m_repo_id:
    fail("repo_id_mismatch")
if m_node_id is not None and repo_id_obj.get("repo_node_id") != m_node_id:
    fail("repo_node_id_mismatch")

# AC-1 & AC-3: Must bind to this invocation same-run OX-125 IncrementalPushPreSendPermit.
permit = env.get("permit")
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "IncrementalPushPreSendPermit"
    or permit.get("run_uuid") != run_uuid
    or not isinstance(permit.get("binding_id"), str)
    or not permit["binding_id"].strip()
):
    fail("invalid_or_cross_run_ox125_permit")

oid1 = permit.get("remote_old_oid")
oid2 = permit.get("candidate_oid_2")
have = permit.get("have")
if (
    not isinstance(oid1, str) or not HEX40_RE.match(oid1.lower()) or oid1.lower() == ZERO_OID
    or not isinstance(oid2, str) or not HEX40_RE.match(oid2.lower()) or oid2.lower() == ZERO_OID
    or oid1.lower() == oid2.lower()
    or not isinstance(have, list) or len(have) != 1
    or not isinstance(have[0], str) or have[0].lower() != oid1.lower()
):
    fail("invalid_or_cross_run_ox125_permit")
oid1 = oid1.lower()
oid2 = oid2.lower()

transport_kind = env.get("transport_kind")
if transport_kind not in ("mock", "real_ssh"):
    fail("invalid_transport_kind")

# AC-4 & AC-8: Receive-pack SSH exit must be strictly integer 0.
exit_code = env.get("receive_pack_exit_code")
if type(exit_code) is not int or exit_code != 0:
    fail("non_zero_receive_pack_exit")

# AC-5, AC-6, AC-7, AC-8: GS-15 unpack=ok, exact single ok refs/heads/main, reported OID == OID-2.
report = env.get("gs15_report")
if not isinstance(report, dict):
    fail("missing_gs15_report")
if report.get("unpack_status") != "ok":
    fail("gs15_unpack_not_ok")

refs = report.get("ref_results")
if not isinstance(refs, list) or len(refs) != 1:
    fail("gs15_ref_results_invalid")
ref0 = refs[0]
if (
    not isinstance(ref0, dict)
    or ref0.get("status") != "ok"
    or ref0.get("ref_name") != "refs/heads/main"
):
    fail("gs15_main_ref_not_ok")

reported_oid = ref0.get("reported_oid")
if not isinstance(reported_oid, str) or reported_oid.lower() != oid2:
    fail("oid_2_report_mismatch")

print(json.dumps({
    "kind": "VerifiedSecondPushReceipt",
    "run_uuid": run_uuid,
    "binding_id": permit["binding_id"],
    "repo_identity": {
        "canonical_owner": m_owner,
        "repo_name": m_repo,
        "repo_id": m_repo_id,
        "repo_node_id": m_node_id,
    },
    "oid_1": oid1,
    "oid_2": oid2,
    "have": [oid1],
    "transport_kind": transport_kind,
    "unpack": "ok",
    "ref_name": "refs/heads/main",
    "ref_status": "ok",
    "receive_pack_exit_code": 0,
}))
'
}

# OX-159 AC-1..AC-4: Structural guard for the single incremental second-push
# send entrypoint (`ReceivePack::write_pack`). Requires a valid OX-125
# `IncrementalPushPreSendPermit` (`remote_old_oid == OID-1`, `candidate_oid_2`,
# `have == [OID-1]`), enforces `ReceivePack::write_pack` as exclusive entrypoint,
# forbids direct ref-update or pack bypass writes, and verifies wire byte order
# (`<OID-1> <OID-2> refs/heads/main` pkt-line + flush `0000` before `PACK`).
guard_incremental_send_dispatch_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40

def fail(reason):
    print("null")
    print(f"guard_stage=incremental_send_dispatch guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-1: Must hold a valid OX-125 IncrementalPushPreSendPermit prior to second send.
permit = env.get("permit")
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "IncrementalPushPreSendPermit"
    or not isinstance(permit.get("run_uuid"), str)
    or not UUID_RE.match(permit["run_uuid"])
    or not isinstance(permit.get("binding_id"), str)
    or not permit["binding_id"].strip()
):
    fail("missing_ox125_permit")

oid1 = permit.get("remote_old_oid")
oid2 = permit.get("candidate_oid_2")
have = permit.get("have")
if (
    not isinstance(oid1, str) or not HEX40_RE.match(oid1.lower()) or oid1.lower() == ZERO_OID
    or not isinstance(oid2, str) or not HEX40_RE.match(oid2.lower()) or oid2.lower() == ZERO_OID
    or oid1.lower() == oid2.lower()
    or not isinstance(have, list) or len(have) != 1
    or not isinstance(have[0], str) or have[0].lower() != oid1.lower()
):
    fail("missing_ox125_permit")
oid1 = oid1.lower()
oid2 = oid2.lower()

# AC-2: Second push may only dispatch through ReceivePack::write_pack.
if env.get("dispatch_entrypoint") != "ReceivePack::write_pack":
    fail("disallowed_send_entrypoint")

# AC-4: Direct SSH writes bypassing ReceivePack::write_pack are forbidden.
if env.get("direct_ref_update_writes", 0) != 0:
    fail("bypass_direct_ref_update_forbidden")
if env.get("direct_pack_writes", 0) != 0:
    fail("bypass_direct_pack_forbidden")

# AC-3: Second ref-update pkt-line (`<OID-1> <OID-2> refs/heads/main`) + flush `0000` precedes `PACK`.
wire_hex = env.get("wire_bytes_hex")
if not isinstance(wire_hex, str) or not wire_hex:
    fail("missing_wire_bytes")
try:
    wire = bytes.fromhex(wire_hex)
except Exception:
    fail("invalid_wire_bytes_hex")

if len(wire) < 8:
    fail("invalid_wire_order")

try:
    cmd_pkt_len = int(wire[:4].decode("ascii"), 16)
except Exception:
    fail("invalid_wire_order")

if cmd_pkt_len < 4 or cmd_pkt_len + 4 > len(wire):
    fail("invalid_wire_order")

cmd_payload = wire[4:cmd_pkt_len]
flush_pkt = wire[cmd_pkt_len:cmd_pkt_len + 4]
pack_bytes = wire[cmd_pkt_len + 4:]

if flush_pkt != b"0000":
    fail("invalid_wire_order")

expected_prefix = f"{oid1} {oid2} refs/heads/main".encode("ascii")
if not cmd_payload.startswith(expected_prefix):
    fail("invalid_wire_order")

if not pack_bytes.startswith(b"PACK"):
    fail("invalid_wire_order")

print(json.dumps({
    "kind": "IncrementalPushDispatchResult",
    "run_uuid": permit["run_uuid"],
    "binding_id": permit["binding_id"],
    "remote_old_oid": oid1,
    "candidate_oid_2": oid2,
    "entrypoint": "ReceivePack::write_pack",
    "ref_update_precedes_pack": True,
    "command_bytes": cmd_pkt_len + 4,
    "pack_bytes": len(pack_bytes),
    "direct_bypass_writes": 0,
}))
'
}

# OX-215 AC-1..AC-6: Same-run operator repo delete target & OX-211 exclusive
# window admission guard. Validates run UUID match, active OX-211 exclusive
# window (unexpired + all exclusivity flags true + org evidence when org),
# and immediate pre-delete GET 200 (zero redirects) matching this run's
# persisted create=201 numeric `repo_id` and `repo_node_id`. Seals
# `RepoDeleteTargetProof` for OX-219 with zero runner REST DELETE requests.
guard_operator_repo_target_from_stdin() {
    python3 -c '
import datetime, json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def fail(reason):
    print("null")
    print(f"guard_stage=operator_repo_target guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def parse_utc(val):
    if not isinstance(val, str) or not val.endswith("Z"):
        return None
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")

manifest = env.get("confirmed_manifest")
if not isinstance(manifest, dict):
    fail("missing_confirmed_manifest")

# AC-1: Record & manifest UUID must match original held-open case.
if manifest.get("run_uuid") != expected_uuid:
    fail("manifest_uuid_mismatch")

ns_kind = manifest.get("namespace_kind")
owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")
m_repo_id = manifest.get("repo_id")
m_node_id = manifest.get("repo_node_id")
if (
    manifest.get("repo_id_state") != "confirmed_201"
    or ns_kind not in ("personal", "org")
    or not isinstance(owner, str) or not owner
    or repo_name != f"mega2-gs-live-{expected_uuid}"
    or type(m_repo_id) is not int or m_repo_id <= 0
    or not isinstance(m_node_id, str) or not m_node_id.strip()
):
    fail("incomplete_confirmed_manifest")

# AC-2 & AC-5: Must hold active unexpired OX-211 ExclusiveRepoNameWindowRecord.
win = env.get("exclusive_window")
if not isinstance(win, dict) or win.get("kind") != "ExclusiveRepoNameWindowRecord":
    fail("missing_ox211_exclusive_window")
if (
    win.get("run_uuid") != expected_uuid
    or win.get("namespace_kind") != ns_kind
    or win.get("namespace_owner") != owner
    or win.get("repo_name") != repo_name
    or not isinstance(win.get("operator_login"), str) or not win["operator_login"].strip()
    or win.get("other_admins_or_collaborators_absent") is not True
    or win.get("other_automation_or_sessions_stopped") is not True
    or win.get("runner_quiesced_and_locks_released") is not True
):
    fail("invalid_ox211_exclusive_window")

if ns_kind == "org":
    if win.get("org_equivalent_exclusive_admin_verified") is not True or not isinstance(win.get("authority_evidence_ref"), str) or not win["authority_evidence_ref"].strip():
        fail("missing_org_exclusive_authority_evidence")

w_start = parse_utc(win.get("window_started_at"))
w_exp = parse_utc(win.get("window_expires_at"))
now_utc = parse_utc(env.get("now_utc")) if env.get("now_utc") is not None else datetime.datetime.now(datetime.timezone.utc)
if w_start is None or w_exp is None or now_utc is None or w_exp <= w_start or now_utc < w_start or now_utc > w_exp:
    fail("exclusive_window_not_active")

# AC-3, AC-4, AC-5: Immediate pre-delete GET 200 matching 201 repo_id & node_id with zero redirects.
pre_get = env.get("pre_delete_get")
if not isinstance(pre_get, dict):
    fail("missing_pre_delete_get")
if pre_get.get("http_status") != 200 or pre_get.get("redirect_count", 0) != 0:
    fail("pre_delete_get_not_200_or_redirected")
if type(pre_get.get("repo_id")) is not int or pre_get["repo_id"] != m_repo_id:
    fail("pre_delete_repo_id_mismatch")
if pre_get.get("node_id") != m_node_id:
    fail("pre_delete_node_id_mismatch")
if pre_get.get("canonical_owner") != owner or pre_get.get("repo_name") != repo_name:
    fail("pre_delete_owner_or_name_mismatch")

# AC-6: Seal RepoDeleteTargetProof for OX-219 with zero runner DELETE requests.
print(json.dumps({
    "kind": "RepoDeleteTargetProof",
    "run_uuid": expected_uuid,
    "namespace_kind": ns_kind,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": m_repo_id,
    "repo_node_id": m_node_id,
    "operator_login": win["operator_login"],
    "window_started_at": win["window_started_at"],
    "window_expires_at": win["window_expires_at"],
    "runner_delete_sent": 0,
}))
'
}

# OX-219 AC-1..AC-8: Operator repo DELETE 204 transcript admission guard.
# Consumes ONLY a same-run OX-215 `RepoDeleteTargetProof` together with the
# OX-203 preflighted operator login and single-shot name-path DELETE record:
# enforces exact `/repos/{owner}/{repo}` targeting, operator identity match,
# HTTP 204 status, zero redirects, and exactly 1 attempt. Seals
# `RepoDeleteTranscript` (`proves_repo_absent=false`, `runner_delete_sent=0`)
# for OX-228/OX-41; never sends remote REST DELETE.
guard_operator_repo_delete_transcript_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def fail(reason):
    print("null")
    print(f"guard_stage=operator_repo_delete_transcript guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
preflight_operator = env.get("preflight_operator_login")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")
if not isinstance(preflight_operator, str) or not preflight_operator.strip():
    fail("missing_preflight_operator_login")

# AC-1: Accept ONLY same-run OX-215 RepoDeleteTargetProof.
proof = env.get("target_proof")
if (
    not isinstance(proof, dict)
    or proof.get("kind") != "RepoDeleteTargetProof"
    or proof.get("run_uuid") != expected_uuid
    or not isinstance(proof.get("canonical_owner"), str) or not proof["canonical_owner"]
    or proof.get("repo_name") != f"mega2-gs-live-{expected_uuid}"
    or type(proof.get("repo_id")) is not int or proof["repo_id"] <= 0
    or not isinstance(proof.get("repo_node_id"), str) or not proof["repo_node_id"].strip()
    or proof.get("operator_login") != preflight_operator
):
    fail("missing_or_mismatched_ox215_target_proof")

rec = env.get("delete_record")
if not isinstance(rec, dict):
    fail("missing_delete_record")

# AC-2: DELETE record must target exact owner/name of target proof.
owner = proof["canonical_owner"]
repo_name = proof["repo_name"]
expected_path = f"/repos/{owner}/{repo_name}"
if (
    rec.get("run_uuid") != expected_uuid
    or rec.get("canonical_owner") != owner
    or rec.get("repo_name") != repo_name
    or rec.get("delete_path") != expected_path
):
    fail("delete_target_mismatch")

# AC-3: Operator must match OX-203 preflighted named account.
if rec.get("operator_login") != preflight_operator:
    fail("operator_login_mismatch")

# AC-4: Only HTTP 204 enters RepoDeleteTranscript.
if type(rec.get("delete_http_status")) is not int or rec["delete_http_status"] != 204:
    fail("delete_status_not_204")

# AC-5: Redirect count must be strictly 0.
if type(rec.get("redirect_count")) is not int or rec["redirect_count"] != 0:
    fail("delete_redirect_forbidden")

# AC-6: Same-run DELETE attempts must be strictly 1.
if type(rec.get("delete_attempts")) is not int or rec["delete_attempts"] != 1:
    fail("delete_attempts_must_be_one")

req_id = rec.get("delete_request_id")
deleted_at = rec.get("deleted_at")
if not isinstance(req_id, str) or not req_id.strip() or not isinstance(deleted_at, str) or not deleted_at.endswith("Z"):
    fail("incomplete_delete_receipt_metadata")

# AC-7 & AC-8: Seal RepoDeleteTranscript (does NOT prove absence; zero runner DELETE).
print(json.dumps({
    "kind": "RepoDeleteTranscript",
    "run_uuid": expected_uuid,
    "namespace_kind": proof.get("namespace_kind"),
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": proof["repo_id"],
    "repo_node_id": proof["repo_node_id"],
    "operator_login": preflight_operator,
    "delete_path": expected_path,
    "delete_http_status": 204,
    "delete_request_id": req_id,
    "delete_attempts": 1,
    "redirect_count": 0,
    "deleted_at": deleted_at,
    "window_started_at": proof.get("window_started_at"),
    "window_expires_at": proof.get("window_expires_at"),
    "proves_repo_absent": False,
    "runner_delete_sent": 0,
}))
'
}

# OX-227 AC-1..AC-7: Operator deploy-key DELETE 204 same-run transcript guard.
# Validates manifest run UUID, persisted create=201 numeric `key_id`, OX-203
# preflighted operator login, HTTP 204, zero redirects, and exactly 1 attempt.
# Seals `KeyDeleteTranscript` (`key_cleanup_evidence_generated=false`,
# `runner_delete_sent=0`) for OX-40; never sends remote REST DELETE.
guard_key_delete_transcript_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def fail(reason):
    print("null")
    print(f"guard_stage=key_delete_transcript guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest = env.get("confirmed_manifest")
preflight_operator = env.get("preflight_operator_login")
rec = env.get("delete_record")
if not isinstance(manifest, dict) or not isinstance(rec, dict):
    fail("missing_manifest_or_record")
if not isinstance(preflight_operator, str) or not preflight_operator.strip():
    fail("missing_preflight_operator_login")

m_uuid = manifest.get("run_uuid")
m_owner = manifest.get("canonical_owner")
m_repo = manifest.get("repo_name")
m_repo_id = manifest.get("repo_id")
m_key_id = manifest.get("key_id")
if (
    not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid)
    or manifest.get("repo_id_state") != "confirmed_201"
    or manifest.get("key_id_state") != "confirmed_201"
    or type(m_repo_id) is not int or m_repo_id <= 0
    or type(m_key_id) is not int or m_key_id <= 0
    or not isinstance(m_owner, str) or not m_owner
    or m_repo != f"mega2-gs-live-{m_uuid}"
):
    fail("incomplete_confirmed_manifest")

# AC-1: Record UUID matches manifest UUID.
if rec.get("run_uuid") != m_uuid:
    fail("run_uuid_mismatch")

# AC-2: Target numeric key_id matches persisted create=201 key_id.
if type(rec.get("key_id")) is not int or rec["key_id"] != m_key_id:
    fail("key_id_mismatch")

if rec.get("canonical_owner") != m_owner or rec.get("repo_name") != m_repo:
    fail("repo_target_mismatch")

# AC-3: Deleting operator matches OX-203 preflighted account.
if rec.get("operator_login") != preflight_operator:
    fail("operator_login_mismatch")

# AC-4: Only HTTP 204 enters KeyDeleteTranscript (blocks non-204 / 307 / timeout).
if type(rec.get("delete_http_status")) is not int or rec["delete_http_status"] != 204:
    fail("key_delete_status_not_204")

if type(rec.get("redirect_count")) is not int or rec["redirect_count"] != 0:
    fail("key_delete_redirect_forbidden")

# AC-6: Same-run DELETE attempts must be strictly 1.
if type(rec.get("delete_attempts")) is not int or rec["delete_attempts"] != 1:
    fail("key_delete_attempts_must_be_one")

req_id = rec.get("delete_request_id")
deleted_at = rec.get("deleted_at")
if not isinstance(req_id, str) or not req_id.strip() or not isinstance(deleted_at, str) or not deleted_at.endswith("Z"):
    fail("incomplete_delete_receipt_metadata")

# AC-5 & AC-7: Transcript itself never generates KeyCleanupEvidence; zero runner DELETE.
print(json.dumps({
    "kind": "KeyDeleteTranscript",
    "run_uuid": m_uuid,
    "canonical_owner": m_owner,
    "repo_name": m_repo,
    "repo_id": m_repo_id,
    "key_id": m_key_id,
    "operator_login": preflight_operator,
    "delete_http_status": 204,
    "delete_request_id": req_id,
    "delete_attempts": 1,
    "redirect_count": 0,
    "deleted_at": deleted_at,
    "key_cleanup_evidence_generated": False,
    "runner_delete_sent": 0,
}))
'
}

# OX-40 AC-1..AC-7: Read-only same-case deploy-key absence verifier for the
# held-open top-level live case. Requires same-UUID confirmed 201 manifest
# key_id (AC-1), same-UUID OX-227 KeyDeleteTranscript (AC-2), and same-UUID
# OX-130 ConfirmedRepoRevalidated (AC-3). Issues ONLY a single no-redirect
# read-only GET /repos/{owner}/{repo}/keys/{key_id} (zero DELETE, AC-7):
# HTTP 404 seals `KeyCleanupEvidence` (AC-4); HTTP 401 (AC-5), HTTP 403 (AC-6),
# HTTP 200, 3xx, or transport errors stay blocked.
verify_key_absence_from_stdin() {
    require_live_opt_in
    require_live_pat_present
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"

    MEGA_API_BASE="$api_base" python3 -c '
import http.client, json, os, re, sys, urllib.parse

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
api_base = os.environ["MEGA_API_BASE"].rstrip("/")
token = os.environ["MEGA_TEST_GITHUB_TOKEN"]

def fail(reason):
    print("null")
    print(f"guard_stage=same_case_key_absence guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")

# AC-1: Accept ONLY same-UUID manifest with persisted confirmed_201 key_id & repo_id.
manifest = env.get("confirmed_manifest")
if not isinstance(manifest, dict):
    fail("missing_confirmed_manifest")
if manifest.get("run_uuid") != expected_uuid:
    fail("manifest_uuid_mismatch")

owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")
repo_id = manifest.get("repo_id")
node_id = manifest.get("repo_node_id")
key_id = manifest.get("key_id")
if (
    manifest.get("repo_id_state") != "confirmed_201"
    or manifest.get("key_id_state") != "confirmed_201"
    or type(repo_id) is not int or repo_id <= 0
    or type(key_id) is not int or key_id <= 0
    or not isinstance(owner, str) or not owner
    or repo_name != f"mega2-gs-live-{expected_uuid}"
    or not isinstance(node_id, str) or not node_id.strip()
):
    fail("unconfirmed_manifest_key_or_repo")

# AC-2: Consume ONLY same-UUID OX-227 KeyDeleteTranscript.
tr = env.get("key_delete_transcript")
if (
    not isinstance(tr, dict)
    or tr.get("kind") != "KeyDeleteTranscript"
    or tr.get("run_uuid") != expected_uuid
    or tr.get("canonical_owner") != owner
    or tr.get("repo_name") != repo_name
    or tr.get("repo_id") != repo_id
    or tr.get("key_id") != key_id
    or tr.get("delete_http_status") != 204
    or tr.get("delete_attempts") != 1
    or tr.get("redirect_count") != 0
):
    fail("missing_or_mismatched_ox227_transcript")

# AC-3: Consume ONLY same-UUID OX-130 ConfirmedRepoRevalidated.
reval = env.get("repo_revalidated")
vproof = reval.get("verified_proof") if isinstance(reval, dict) else None
if (
    not isinstance(reval, dict)
    or reval.get("kind") != "ConfirmedRepoRevalidated"
    or reval.get("status") != "revalidated"
    or not isinstance(vproof, dict)
    or vproof.get("run_uuid") != expected_uuid
    or vproof.get("repo_id") != repo_id
    or vproof.get("node_id") != node_id
    or vproof.get("owner") != owner
    or vproof.get("repo_name") != repo_name
):
    fail("missing_or_mismatched_ox130_revalidation")

# AC-4..AC-7: Single read-only no-redirect GET /repos/{owner}/{repo}/keys/{key_id}; zero DELETE.
parsed = urllib.parse.urlsplit(api_base)
req_path = f"/repos/{owner}/{repo_name}/keys/{key_id}"
conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
try:
    conn = conn_cls(parsed.hostname, parsed.port, timeout=10)
    try:
        conn.request(
            "GET",
            req_path,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "mega2-github-sync-live-harness",
            },
        )
        resp = conn.getresponse()
        status = resp.status
        resp.read()
    finally:
        conn.close()
except Exception as exc:
    fail(f"key_get_transport_error_{type(exc).__name__}")

if status == 401:
    fail("key_get_401_blocked")
if status == 403:
    fail("key_get_403_blocked")
if status != 404:
    fail(f"key_not_absent_status_{status}")

print(json.dumps({
    "kind": "KeyCleanupEvidence",
    "run_uuid": expected_uuid,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": repo_id,
    "repo_node_id": node_id,
    "key_id": key_id,
    "operator_login": tr.get("operator_login"),
    "observed_key_get_status": 404,
    "key_absent": True,
    "runner_delete_sent": 0,
}))
'
}

# OX-228 AC-1..AC-7: Post-delete read-only verification admission gate.
# Combines same-UUID OX-40 KeyCleanupEvidence (AC-1), same-UUID OX-219
# RepoDeleteTranscript (AC-2), still-active OX-211 exclusive window (AC-3),
# continuous OX-203 named operator login (AC-4), and active owner/admin
# namespace read authority (AC-5) to seal `RepoReadPermit` for OX-41.
# Never proves repo absence on its own and sends zero REST DELETE requests.
admit_repo_post_delete_read_permit_from_stdin() {
    python3 -c '
import datetime, json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def fail(reason):
    print("null")
    print(f"guard_stage=repo_post_delete_read_permit guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def parse_utc(val):
    if not isinstance(val, str) or not val.endswith("Z"):
        return None
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
preflight_operator = env.get("preflight_operator_login")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")
if not isinstance(preflight_operator, str) or not preflight_operator.strip():
    fail("missing_preflight_operator_login")

# AC-1: Accept ONLY same-UUID OX-40 KeyCleanupEvidence.
key_ev = env.get("key_cleanup_evidence")
if (
    not isinstance(key_ev, dict)
    or key_ev.get("kind") != "KeyCleanupEvidence"
    or key_ev.get("run_uuid") != expected_uuid
    or key_ev.get("key_absent") is not True
    or key_ev.get("observed_key_get_status") != 404
):
    fail("missing_or_mismatched_ox40_key_evidence")

# AC-2: Accept ONLY same-UUID OX-219 RepoDeleteTranscript.
repo_tr = env.get("repo_delete_transcript")
if (
    not isinstance(repo_tr, dict)
    or repo_tr.get("kind") != "RepoDeleteTranscript"
    or repo_tr.get("run_uuid") != expected_uuid
    or repo_tr.get("delete_http_status") != 204
    or repo_tr.get("delete_attempts") != 1
    or repo_tr.get("redirect_count") != 0
    or repo_tr.get("operator_login") != preflight_operator
    or repo_tr.get("repo_id") != key_ev.get("repo_id")
    or repo_tr.get("repo_node_id") != key_ev.get("repo_node_id")
    or repo_tr.get("canonical_owner") != key_ev.get("canonical_owner")
    or repo_tr.get("repo_name") != key_ev.get("repo_name")
):
    fail("missing_or_mismatched_ox219_repo_transcript")

# AC-3: OX-211 exclusive window must still be active at this read check.
w_start = parse_utc(repo_tr.get("window_started_at"))
w_exp = parse_utc(repo_tr.get("window_expires_at"))
now_utc = parse_utc(env.get("now_utc")) if env.get("now_utc") is not None else datetime.datetime.now(datetime.timezone.utc)
if w_start is None or w_exp is None or now_utc is None or w_exp <= w_start or now_utc < w_start or now_utc > w_exp:
    fail("exclusive_window_expired_or_invalid")

# AC-4 & AC-5: Current reader identity must still equal OX-203 operator with owner/admin authority & scopes.
reader = env.get("current_reader_identity")
if not isinstance(reader, dict):
    fail("missing_current_reader_identity")
if reader.get("login") != preflight_operator:
    fail("reader_operator_drift")
if reader.get("has_namespace_owner_or_admin") is not True:
    fail("reader_authority_lost")
scopes = reader.get("scopes")
if not isinstance(scopes, list) or "repo" not in scopes or "delete_repo" not in scopes:
    fail("reader_scopes_missing")

# AC-6 & AC-7: Seal RepoReadPermit (does NOT prove absence; zero runner DELETE).
print(json.dumps({
    "kind": "RepoReadPermit",
    "run_uuid": expected_uuid,
    "namespace_kind": repo_tr.get("namespace_kind"),
    "canonical_owner": repo_tr["canonical_owner"],
    "repo_name": repo_tr["repo_name"],
    "repo_id": repo_tr["repo_id"],
    "repo_node_id": repo_tr["repo_node_id"],
    "operator_login": preflight_operator,
    "window_started_at": repo_tr["window_started_at"],
    "window_expires_at": repo_tr["window_expires_at"],
    "key_id": key_ev["key_id"],
    "proves_repo_absent": False,
    "runner_delete_sent": 0,
}))
'
}

# OX-41 AC-1..AC-6: Read-only same-case private-repo absence verifier for the
# held-open top-level live case. Requires a valid same-UUID OX-228
# `RepoReadPermit`, checks continuous operator identity/scopes via GET /user,
# observes no-redirect GET /repos/{owner}/{repo} == 404 (AC-1), and performs
# read-only GraphQL `node(id:)` trace on persisted `repo_node_id` (AC-2).
# Blocks if original repo still resolves via GraphQL (AC-3), if auth fails
# (AC-5), if any read request errors or redirects (AC-6), or if GraphQL null
# / bare 404 occurs without all prerequisites (AC-4). Zero runner REST DELETE.
verify_repo_absence_from_stdin() {
    require_live_opt_in
    require_live_pat_present
    require_loopback_api_base_while_dispatch_disabled
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"

    MEGA_API_BASE="$api_base" python3 -c '
import datetime, http.client, json, os, re, sys, urllib.parse

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
api_base = os.environ["MEGA_API_BASE"].rstrip("/")
token = os.environ["MEGA_TEST_GITHUB_TOKEN"]

def fail(reason):
    print("null")
    print(f"guard_stage=same_case_repo_absence guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def parse_utc(val):
    if not isinstance(val, str) or not val.endswith("Z"):
        return None
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    fail("invalid_expected_run_uuid")

permit = env.get("repo_read_permit")
if (
    not isinstance(permit, dict)
    or permit.get("kind") != "RepoReadPermit"
    or permit.get("run_uuid") != expected_uuid
    or not isinstance(permit.get("canonical_owner"), str) or not permit["canonical_owner"]
    or permit.get("repo_name") != f"mega2-gs-live-{expected_uuid}"
    or type(permit.get("repo_id")) is not int or permit["repo_id"] <= 0
    or not isinstance(permit.get("repo_node_id"), str) or not permit["repo_node_id"].strip()
    or not isinstance(permit.get("operator_login"), str) or not permit["operator_login"].strip()
):
    fail("missing_or_mismatched_ox228_read_permit")

w_start = parse_utc(permit.get("window_started_at"))
w_exp = parse_utc(permit.get("window_expires_at"))
now_utc = parse_utc(env.get("now_utc")) if env.get("now_utc") is not None else datetime.datetime.now(datetime.timezone.utc)
if w_start is None or w_exp is None or now_utc is None or w_exp <= w_start or now_utc < w_start or now_utc > w_exp:
    fail("exclusive_window_not_active")

owner = permit["canonical_owner"]
repo_name = permit["repo_name"]
repo_id = permit["repo_id"]
node_id = permit["repo_node_id"]
operator_login = permit["operator_login"]

parsed = urllib.parse.urlsplit(api_base)
conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection

def do_req(method, path, body_bytes=None):
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "mega2-github-sync-live-harness",
    }
    if body_bytes is not None:
        headers["Content-Type"] = "application/json"
    conn = conn_cls(parsed.hostname, parsed.port, timeout=10)
    try:
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()

# AC-5: Re-verify continuous operator identity & scopes via GET /user.
try:
    u_status, u_hdrs, u_raw = do_req("GET", "/user")
except Exception as exc:
    fail(f"user_get_error_{type(exc).__name__}")

if u_status in (401, 403):
    fail(f"auth_failed_blocked_{u_status}")
if u_status != 200:
    fail(f"user_get_non_200_{u_status}")
try:
    u_json = json.loads(u_raw.decode("utf-8"))
except Exception:
    fail("user_get_invalid_json")
if u_json.get("login") != operator_login:
    fail("operator_identity_drift_blocked")
raw_scopes = u_hdrs.get("x-oauth-scopes", "")
scope_set = {s.strip() for s in raw_scopes.split(",") if s.strip()}
if "repo" not in scope_set or "delete_repo" not in scope_set:
    fail("operator_scopes_lost_blocked")

# AC-1 & AC-6: No-redirect read-only GET /repos/{owner}/{repo} must observe 404.
try:
    r_status, _r_hdrs, _r_raw = do_req("GET", f"/repos/{owner}/{repo_name}")
except Exception as exc:
    fail(f"repo_get_error_{type(exc).__name__}")

if 300 <= r_status < 400:
    fail(f"repo_get_redirect_blocked_{r_status}")
if r_status in (401, 403):
    fail(f"auth_failed_blocked_{r_status}")
if r_status == 200:
    fail("repo_still_accessible_blocked")
if r_status != 404:
    fail(f"repo_get_error_status_{r_status}")

# AC-2, AC-3, AC-4, AC-6: Read-only GraphQL node(id:) trace on persisted repo_node_id.
gql_body = json.dumps({
    "query": "query ($id: ID!) { node(id: $id) { ... on Repository { id fullDatabaseId nameWithOwner } } }",
    "variables": {"id": node_id},
}).encode("utf-8")
try:
    g_status, _g_hdrs, g_raw = do_req("POST", "/graphql", gql_body)
except Exception as exc:
    fail(f"graphql_read_error_{type(exc).__name__}")

if g_status in (401, 403):
    fail(f"auth_failed_blocked_{g_status}")
if g_status != 200:
    fail(f"graphql_read_error_status_{g_status}")
try:
    g_json = json.loads(g_raw.decode("utf-8"))
except Exception:
    fail("graphql_invalid_json_blocked")

if not isinstance(g_json, dict):
    fail("graphql_errors_blocked")
g_errs = g_json.get("errors")
if g_errs:
    # GitHub GraphQL returns `{"data":{"node":null},"errors":[{"type":"NOT_FOUND","path":["node"],...}]}`
    # for deleted repositories; accept ONLY strict `NOT_FOUND` on `path == ["node"]`, reject all other errors.
    if not isinstance(g_errs, list) or not all(
        isinstance(e, dict) and e.get("type") == "NOT_FOUND" and e.get("path") == ["node"]
        for e in g_errs
    ):
        fail("graphql_errors_blocked")
data = g_json.get("data")
if not isinstance(data, dict) or "node" not in data:
    fail("graphql_missing_node_field_blocked")

node_val = data["node"]
if node_val is not None:
    fail("graphql_orig_repo_still_visible_blocked")

# AC-4: Seal RepoCleanupEvidence ONLY when permit + continuous auth + GET 404 + GraphQL null all hold.
print(json.dumps({
    "kind": "RepoCleanupEvidence",
    "run_uuid": expected_uuid,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": repo_id,
    "repo_node_id": node_id,
    "operator_login": operator_login,
    "path_get_status": 404,
    "graphql_node_is_null": True,
    "repo_absent_observed": True,
    "runner_delete_sent": 0,
}))
'
}

# OX-210 AC-1..AC-7: Single terminal exit decision gate for the original
# held-open live case. Requires ALL THREE same-UUID restricted proofs:
# OX-40 KeyCleanupEvidence (AC-1), OX-41 RepoCleanupEvidence (AC-2), and
# OX-212 LocalCleanupProof (AC-3). Operator done marker is wake-only and
# never generates any proof (AC-5). Holds open (non-zero exit 4) while any
# proof is missing or mismatched (AC-4). Preserves OX-39 original push FAIL
# even when all three cleanup proofs succeed (exit 5, AC-6). Emits
# `TerminalPassProofCandidate` ONLY when all three proofs AND positive push
# outcome hold, noting that process exit 0 still requires OX-376 archive +
# OX-379 exit gate (AC-7). Pure offline; zero GitHub access.
evaluate_same_case_terminal_gate_from_stdin() {
    python3 -c '
import json, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def emit_and_exit(obj, code, reason):
    print(json.dumps(obj))
    if reason:
        print(f"guard_stage=same_case_terminal_gate guard_reason={reason}", file=sys.stderr)
    sys.exit(code)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    emit_and_exit({"kind": "TerminalGateDecision", "decision": "hold_open", "allow_exit": False, "terminal_pass_proof_candidate": None}, 4, "invalid_envelope_json")

if not isinstance(env, dict):
    emit_and_exit({"kind": "TerminalGateDecision", "decision": "hold_open", "allow_exit": False, "terminal_pass_proof_candidate": None}, 4, "invalid_envelope_type")

expected_uuid = env.get("expected_run_uuid")
if not isinstance(expected_uuid, str) or not UUID_RE.match(expected_uuid):
    emit_and_exit({"kind": "TerminalGateDecision", "decision": "hold_open", "allow_exit": False, "terminal_pass_proof_candidate": None}, 4, "invalid_expected_run_uuid")

# AC-5: Operator done marker is strictly a wake signal and never produces any proof.
_marker = env.get("operator_done_marker")

missing = []

# AC-1: Same-UUID OX-40 KeyCleanupEvidence.
key_ev = env.get("key_cleanup_evidence")
key_ok = (
    isinstance(key_ev, dict)
    and key_ev.get("kind") == "KeyCleanupEvidence"
    and key_ev.get("run_uuid") == expected_uuid
    and key_ev.get("key_absent") is True
    and key_ev.get("observed_key_get_status") == 404
)
if not key_ok:
    missing.append("key_cleanup_evidence")

# AC-2: Same-UUID OX-41 RepoCleanupEvidence.
repo_ev = env.get("repo_cleanup_evidence")
repo_ok = (
    isinstance(repo_ev, dict)
    and repo_ev.get("kind") == "RepoCleanupEvidence"
    and repo_ev.get("run_uuid") == expected_uuid
    and repo_ev.get("repo_absent_observed") is True
    and repo_ev.get("path_get_status") == 404
    and repo_ev.get("graphql_node_is_null") is True
)
if not repo_ok:
    missing.append("repo_cleanup_evidence")

# AC-3: Same-UUID OX-212 LocalCleanupProof.
local_ev = env.get("local_cleanup_proof")
checks = local_ev.get("checks") if isinstance(local_ev, dict) else None
local_ok = (
    isinstance(local_ev, dict)
    and local_ev.get("kind") == "LocalCleanupProof"
    and local_ev.get("run_uuid") == expected_uuid
    and isinstance(checks, dict)
    and checks.get("private_key") == "absent"
    and checks.get("vault_secret") == "absent"
    and checks.get("test_db") == "absent"
)
if not local_ok:
    missing.append("local_cleanup_proof")

# AC-4: Hold open if any restricted same-UUID proof is absent or invalid.
if missing:
    joined_missing = chr(44).join(missing)
    emit_and_exit({
        "kind": "TerminalGateDecision",
        "run_uuid": expected_uuid,
        "decision": "hold_open",
        "allow_exit": False,
        "missing_proofs": missing,
        "marker_generated_any_proof": False,
        "terminal_pass_proof_candidate": None,
    }, 4, f"awaiting_proofs:{joined_missing}")

# AC-6 & AC-7: Inspect original push outcome (preserving OX-39 original FAIL).
push_out = env.get("original_push_outcome")
if not isinstance(push_out, dict) or push_out.get("status") not in ("pass", "fail"):
    emit_and_exit({
        "kind": "TerminalGateDecision",
        "run_uuid": expected_uuid,
        "decision": "hold_open",
        "allow_exit": False,
        "missing_proofs": ["original_push_outcome"],
        "marker_generated_any_proof": False,
        "terminal_pass_proof_candidate": None,
    }, 4, "invalid_original_push_outcome")

if push_out["status"] == "fail":
    reason = push_out.get("failure_reason") or "original_push_failed"
    emit_and_exit({
        "kind": "TerminalGateDecision",
        "run_uuid": expected_uuid,
        "decision": "terminal_fail",
        "allow_exit": True,
        "preserved_failure_reason": reason,
        "marker_generated_any_proof": False,
        "terminal_pass_proof_candidate": None,
    }, 5, f"preserved_original_fail:{reason}")

# AC-7: Emit same-UUID TerminalPassProofCandidate; process exit 0 still gated by OX-376 & OX-379.
emit_and_exit({
    "kind": "TerminalGateDecision",
    "run_uuid": expected_uuid,
    "decision": "terminal_pass_candidate",
    "allow_exit": False,
    "requires_ox376_archive_and_ox379_exit_gate": True,
    "marker_generated_any_proof": False,
    "terminal_pass_proof_candidate": {
        "kind": "TerminalPassProofCandidate",
        "run_uuid": expected_uuid,
        "key_cleanup_verified": True,
        "repo_cleanup_verified": True,
        "local_cleanup_verified": True,
        "original_push_status": "pass",
    },
}, 0, "")
'
}

# OX-240 AC-1..AC-6: Bounded 1800-second held-open deadline for OX-210 terminal
# gate. Persists create-only 0600 fsynced `$run_dir/held-open-deadline.json` on
# first entry into `AwaitingHumanCleanup` (AC-1), measures elapsed time via
# monotonic clock (AC-2), reloads the persisted deadline on process restart
# without resetting the 1800s window (AC-3), exits FAIL/blocked on timeout
# (AC-4) without deleting manifest.json (AC-5) and without inferring remote
# resource absence (AC-6). Pure offline; zero GitHub access.
held_open_deadline_gate_from_stdin() {
    python3 -c '
import datetime, json, os, re, sys, time

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def parse_utc(val):
    if not isinstance(val, str) or not val.endswith("Z"):
        return None
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

def fmt_utc(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def fail(reason, payload=None):
    print(json.dumps(payload if payload is not None else {"kind": "HeldOpenDeadlineResult", "status": "fail_blocked", "reason": reason, "manifest_preserved": True, "remote_absence_inferred": False}))
    print(f"guard_stage=held_open_deadline guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest_path = env.get("manifest_path")
run_uuid = env.get("run_uuid")
if not isinstance(manifest_path, str) or not os.path.isfile(manifest_path):
    fail("manifest_missing")
if not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid):
    fail("invalid_run_uuid")

try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)
except Exception:
    fail("manifest_corrupt")

if not isinstance(manifest, dict) or manifest.get("run_uuid") != run_uuid:
    fail("manifest_uuid_mismatch")

timeout_secs = env.get("max_held_open_seconds", 1800)
if type(timeout_secs) is not int or timeout_secs != 1800:
    fail("invalid_timeout_seconds")

now_utc = parse_utc(env.get("now_utc")) if env.get("now_utc") is not None else datetime.datetime.now(datetime.timezone.utc)
if now_utc is None:
    fail("invalid_now_utc")

mono_now = env.get("monotonic_now_seconds")
if mono_now is None:
    mono_now = time.monotonic()
elif not isinstance(mono_now, (int, float)) or isinstance(mono_now, bool):
    fail("invalid_monotonic_now")
mono_now = float(mono_now)

run_dir = os.path.dirname(os.path.abspath(manifest_path))
deadline_path = os.path.join(run_dir, "held-open-deadline.json")
reused_persisted = False

if os.path.exists(deadline_path):
    # AC-3: Process recovery reads original persisted deadline and NEVER resets 1800s.
    reused_persisted = True
    try:
        with open(deadline_path, "r", encoding="utf-8") as fh:
            record = json.load(fh)
    except Exception:
        fail("persisted_deadline_corrupt")
    if (
        not isinstance(record, dict)
        or record.get("schema_version") != 1
        or record.get("run_uuid") != run_uuid
        or record.get("timeout_seconds") != 1800
    ):
        fail("persisted_deadline_mismatch")
    entered_dt = parse_utc(record.get("entered_at"))
    deadline_dt = parse_utc(record.get("deadline_at"))
    if entered_dt is None or deadline_dt is None or int((deadline_dt - entered_dt).total_seconds()) != 1800:
        fail("persisted_deadline_invalid_timestamps")
else:
    # AC-1 & AC-2: First entry into AwaitingHumanCleanup records UTC + monotonic deadline durably.
    entered_dt = now_utc
    deadline_dt = entered_dt + datetime.timedelta(seconds=1800)
    mono_start = env.get("monotonic_start_seconds")
    if mono_start is None:
        mono_start = mono_now
    elif not isinstance(mono_start, (int, float)) or isinstance(mono_start, bool):
        fail("invalid_monotonic_start")
    mono_start = float(mono_start)
    record = {
        "schema_version": 1,
        "run_uuid": run_uuid,
        "state": "AwaitingHumanCleanup",
        "timeout_seconds": 1800,
        "entered_at": fmt_utc(entered_dt),
        "deadline_at": fmt_utc(deadline_dt),
        "monotonic_start_seconds": mono_start,
        "monotonic_deadline_seconds": mono_start + 1800.0,
    }
    payload_bytes = (json.dumps(record, sort_keys=True) + "\n").encode("utf-8")
    old_umask = os.umask(0o077)
    try:
        fd = os.open(deadline_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, payload_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        fsync_dir(run_dir)
    finally:
        os.umask(old_umask)

# Compute remaining seconds via monotonic clock (when same process) AND persisted wall deadline (across restarts).
wall_remaining = (deadline_dt - now_utc).total_seconds()
is_restart = bool(env.get("restarted_process", False))
if is_restart:
    remaining = wall_remaining
    clock_mode = "persisted_deadline_after_restart"
else:
    mono_deadline = float(record["monotonic_deadline_seconds"])
    mono_remaining = mono_deadline - mono_now
    remaining = min(mono_remaining, wall_remaining)
    clock_mode = "monotonic"

manifest_still_exists = os.path.isfile(manifest_path)

# AC-4, AC-5, AC-6: On timeout exit FAIL/blocked, preserve manifest, never infer remote absence.
if remaining <= 0:
    fail("held_open_deadline_expired", {
        "kind": "HeldOpenDeadlineResult",
        "run_uuid": run_uuid,
        "status": "timeout_fail_blocked",
        "exit_classification": "FAIL/blocked",
        "timeout_seconds": 1800,
        "entered_at": record["entered_at"],
        "deadline_at": record["deadline_at"],
        "reused_persisted_deadline": reused_persisted,
        "clock_mode": clock_mode,
        "remaining_seconds": 0,
        "manifest_preserved": manifest_still_exists,
        "remote_absence_inferred": False,
    })

print(json.dumps({
    "kind": "HeldOpenDeadlineResult",
    "run_uuid": run_uuid,
    "status": "awaiting_human_cleanup",
    "timeout_seconds": 1800,
    "entered_at": record["entered_at"],
    "deadline_at": record["deadline_at"],
    "reused_persisted_deadline": reused_persisted,
    "clock_mode": clock_mode,
    "remaining_seconds": remaining,
    "manifest_preserved": manifest_still_exists,
    "remote_absence_inferred": False,
}))
'
}

# OX-234 AC-1..AC-7 & OX-237: Single-invocation same-run two-push saga and
# atomic 0600 sanitized live-proof.json writer. Enforces MEGA_TEST_GITHUB_LIVE=1
# opt-in before any work (AC-1), binds exclusively to caller manifest (AC-2),
# produces FirstPushProof (AC-3), gates second push on same-UUID OX-125 permit
# (AC-4), builds SecondPushProof strictly from OX-382 VerifiedSecondPushReceipt
# (AC-5), transitions to AwaitingHumanCleanup (AC-7), and atomically writes
# mode 0600 `$OX_LIVE_RUN_DIR/live-proof.json` via same-dir temp file + fsync
# + replace + dir fsync (AC-6). Pure mock; zero GitHub network access.
run_two_push_saga_mock_from_stdin() {
    require_live_opt_in
    local out_dir="${OX_LIVE_RUN_DIR:-}"

    MEGA_OUT_DIR="$out_dir" python3 -c '
import datetime, json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40
SECRET_MARKERS = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghs_",
    "BEGIN OPENSSH PRIVATE KEY",
    "BEGIN PRIVATE KEY",
    "Authorization:",
    "Bearer ",
)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def fail(reason):
    print("null")
    print(f"guard_stage=two_push_saga guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

# AC-2: Single caller-supplied UUID/repo identity manifest throughout saga.
manifest = env.get("manifest")
if not isinstance(manifest, dict):
    mpath = env.get("manifest_path")
    if isinstance(mpath, str) and os.path.isfile(mpath):
        try:
            with open(mpath, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
        except Exception:
            fail("manifest_corrupt")
    else:
        fail("missing_manifest")

run_uuid = manifest.get("run_uuid")
owner = manifest.get("canonical_owner")
repo_name = manifest.get("repo_name")
repo_id = manifest.get("repo_id")
repo_node_id = manifest.get("repo_node_id")
ns_kind = manifest.get("namespace_kind")
if (
    not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid)
    or ns_kind not in ("personal", "org")
    or not isinstance(owner, str) or not owner
    or repo_name != f"mega2-gs-live-{run_uuid}"
    or type(repo_id) is not int or repo_id <= 0
    or not isinstance(repo_node_id, str) or not repo_node_id.strip()
):
    fail("invalid_manifest_identity")

stage_order = []

# AC-3: First push yields FirstPushProof bound to manifest UUID & OID-1.
rec1 = env.get("first_push_receipt")
if (
    not isinstance(rec1, dict)
    or rec1.get("kind") != "VerifiedFirstPushReceipt"
    or rec1.get("run_uuid") != run_uuid
    or rec1.get("unpack") != "ok"
    or rec1.get("ref_name") != "refs/heads/main"
    or rec1.get("ref_status") != "ok"
    or type(rec1.get("receive_pack_exit_code")) is not int
    or rec1.get("receive_pack_exit_code") != 0
):
    fail("invalid_first_push_receipt")
oid1 = rec1.get("oid_1")
if not isinstance(oid1, str) or not HEX40_RE.match(oid1.lower()) or oid1.lower() == ZERO_OID:
    fail("invalid_first_push_oid_1")
oid1 = oid1.lower()
stage_order.append("FirstPushVerified")

first_push_proof = {
    "kind": "FirstPushProof",
    "run_uuid": run_uuid,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": repo_id,
    "repo_node_id": repo_node_id,
    "oid_1": oid1,
    "unpack": "ok",
    "ref_name": "refs/heads/main",
    "ref_status": "ok",
    "receive_pack_exit_code": 0,
}

# AC-4: Second push may ONLY start after same-UUID OX-125 permit referencing OID-1.
permit2 = env.get("incremental_permit")
if (
    not isinstance(permit2, dict)
    or permit2.get("kind") != "IncrementalPushPreSendPermit"
    or permit2.get("run_uuid") != run_uuid
    or not isinstance(permit2.get("remote_old_oid"), str)
    or permit2["remote_old_oid"].lower() != oid1
    or permit2.get("have") != [oid1]
):
    fail("second_push_requires_same_run_ox125_permit")
oid2 = permit2.get("candidate_oid_2")
if not isinstance(oid2, str) or not HEX40_RE.match(oid2.lower()) or oid2.lower() in (ZERO_OID, oid1):
    fail("invalid_incremental_permit_oid_2")
oid2 = oid2.lower()
stage_order.append("IncrementalPermitAcquired")

# AC-5: SecondPushProof may ONLY be constructed from same-UUID OX-382 VerifiedSecondPushReceipt.
rec2 = env.get("second_push_receipt")
r2_repo = rec2.get("repo_identity") if isinstance(rec2, dict) else None
if (
    not isinstance(rec2, dict)
    or rec2.get("kind") != "VerifiedSecondPushReceipt"
    or rec2.get("run_uuid") != run_uuid
    or not isinstance(r2_repo, dict)
    or r2_repo.get("canonical_owner") != owner
    or r2_repo.get("repo_name") != repo_name
    or r2_repo.get("repo_id") != repo_id
    or r2_repo.get("repo_node_id") != repo_node_id
    or not isinstance(rec2.get("oid_1"), str) or rec2["oid_1"].lower() != oid1
    or not isinstance(rec2.get("oid_2"), str) or rec2["oid_2"].lower() != oid2
    or rec2.get("unpack") != "ok"
    or rec2.get("ref_name") != "refs/heads/main"
    or rec2.get("ref_status") != "ok"
    or type(rec2.get("receive_pack_exit_code")) is not int
    or rec2.get("receive_pack_exit_code") != 0
):
    fail("second_push_requires_ox382_receipt")
stage_order.append("SecondPushVerified")

# AC-7: Transition into AwaitingHumanCleanup after both pushes succeed.
stage_order.append("AwaitingHumanCleanup")

second_push_proof = {
    "kind": "SecondPushProof",
    "source_receipt_kind": "VerifiedSecondPushReceipt",
    "run_uuid": run_uuid,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": repo_id,
    "repo_node_id": repo_node_id,
    "oid_1": oid1,
    "oid_2": oid2,
    "have": [oid1],
    "unpack": "ok",
    "ref_name": "refs/heads/main",
    "ref_status": "ok",
    "receive_pack_exit_code": 0,
}

proof = {
    "schema_version": 1,
    "kind": "LiveTwoPushProof",
    "run_uuid": run_uuid,
    "namespace_kind": ns_kind,
    "repo_identity": {
        "canonical_owner": owner,
        "repo_name": repo_name,
        "repo_id": repo_id,
        "repo_node_id": repo_node_id,
    },
    "state": "AwaitingHumanCleanup",
    "stage_order": stage_order,
    "first_push_proof": first_push_proof,
    "second_push_proof": second_push_proof,
    "generated_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "runner_delete_sent": 0,
}

serialized = json.dumps(proof, sort_keys=True) + "\n"
for marker in SECRET_MARKERS:
    if marker in serialized:
        fail("secret_marker_in_live_proof")

# AC-6 & OX-237: If OX_LIVE_RUN_DIR is set, atomically write mode 0600 live-proof.json via same-dir temp file.
out_dir = os.environ.get("MEGA_OUT_DIR", "")
written_path = None
if out_dir:
    if not os.path.isdir(out_dir):
        fail("live_run_dir_missing")
    target_path = os.path.join(os.path.abspath(out_dir), "live-proof.json")
    tmp_path = os.path.join(os.path.abspath(out_dir), f".live-proof.json.tmp.{os.getpid()}")
    old_umask = os.umask(0o077)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, serialized.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, target_path)
        fsync_dir(os.path.abspath(out_dir))
    finally:
        os.umask(old_umask)
    written_path = target_path

out_obj = dict(proof)
if written_path is not None:
    out_obj["proof_path"] = written_path
print(json.dumps(out_obj, sort_keys=True))
'
}

# OX-234 AC-8: Explicit-path typed live evidence verifier (`--verify-evidence <path>`).
# Verifies schema, run_uuid match against manifest.json (explicit or sibling),
# repo identity binding, FirstPushProof / SecondPushProof invariants, and zero
# secret markers. Pure offline; zero network access.
verify_live_evidence_file() {
    local proof_path="$1"
    local manifest_path="${MEGA_TEST_GITHUB_MANIFEST_PATH:-}"

    MEGA_PROOF_PATH="$proof_path" MEGA_MANIFEST_PATH="$manifest_path" python3 -c '
import json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SECRET_MARKERS = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghs_",
    "BEGIN OPENSSH PRIVATE KEY",
    "BEGIN PRIVATE KEY",
    "Authorization:",
    "Bearer ",
)

def fail(reason):
    print("null")
    print(f"guard_stage=verify_evidence guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

proof_path = os.environ.get("MEGA_PROOF_PATH", "")
if not proof_path or not os.path.isfile(proof_path):
    fail("proof_file_missing")

try:
    raw = open(proof_path, "r", encoding="utf-8").read()
    proof = json.loads(raw)
except Exception:
    fail("proof_file_corrupt")

for marker in SECRET_MARKERS:
    if marker in raw:
        fail("secret_marker_in_proof")

if not isinstance(proof, dict) or proof.get("schema_version") != 1:
    fail("invalid_proof_schema")

kind = proof.get("kind")
if kind not in ("LiveTwoPushProof", "LiveFirstPushProof"):
    fail("invalid_proof_kind")

run_uuid = proof.get("run_uuid")
if not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid):
    fail("invalid_proof_run_uuid")

manifest_path = os.environ.get("MEGA_MANIFEST_PATH", "")
if not manifest_path:
    sibling = os.path.join(os.path.dirname(os.path.abspath(proof_path)), "manifest.json")
    if os.path.isfile(sibling):
        manifest_path = sibling

if not manifest_path or not os.path.isfile(manifest_path):
    fail("manifest_missing_for_evidence_check")

try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("manifest_corrupt")

# AC-8: Reject any proof whose run_uuid or repo identity diverges from manifest.
if manifest.get("run_uuid") != run_uuid:
    fail("proof_manifest_uuid_mismatch")

ri = proof.get("repo_identity")
if (
    not isinstance(ri, dict)
    or ri.get("canonical_owner") != manifest.get("canonical_owner")
    or ri.get("repo_name") != manifest.get("repo_name")
    or ri.get("repo_id") != manifest.get("repo_id")
    or ri.get("repo_node_id") != manifest.get("repo_node_id")
):
    fail("proof_manifest_repo_identity_mismatch")

fp = proof.get("first_push_proof")
if (
    not isinstance(fp, dict)
    or fp.get("kind") != "FirstPushProof"
    or fp.get("run_uuid") != run_uuid
    or fp.get("unpack") != "ok"
    or fp.get("ref_status") != "ok"
    or fp.get("receive_pack_exit_code") != 0
):
    fail("invalid_first_push_proof")

if kind == "LiveTwoPushProof":
    sp = proof.get("second_push_proof")
    if (
        not isinstance(sp, dict)
        or sp.get("kind") != "SecondPushProof"
        or sp.get("source_receipt_kind") != "VerifiedSecondPushReceipt"
        or sp.get("run_uuid") != run_uuid
        or sp.get("oid_1") != fp.get("oid_1")
        or sp.get("oid_2") == sp.get("oid_1")
        or sp.get("unpack") != "ok"
        or sp.get("ref_status") != "ok"
        or sp.get("receive_pack_exit_code") != 0
    ):
        fail("invalid_second_push_proof")

print(json.dumps({
    "kind": "VerifiedLiveEvidence",
    "status": "verified",
    "proof_kind": kind,
    "run_uuid": run_uuid,
    "proof_path": os.path.abspath(proof_path),
    "manifest_path": os.path.abspath(manifest_path),
}))
'
}

# OX-372 AC-1..AC-8: Create-only, mode 0600, file+dir fsynced operator preflight
# wait marker (`$OX_LIVE_RUN_DIR/operator-preflight-wait.json`). Admits ONLY
# after OX-143 durable manifest exists (AC-1), enforces create-only O_EXCL
# (AC-2), mode 0600 (AC-3), file fsync (AC-4), parent dir fsync (AC-5), exact
# integer schema_version=1 (AC-6), exact 5-field set {schema_version, run_uuid,
# started_at, deadline_at, timeout_seconds} (AC-7), and run_uuid matching
# OX-143 manifest (AC-8). Pure offline; zero network I/O.
persist_operator_preflight_wait_marker_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"

    MEGA_RUN_DIR="$run_dir" \
    MEGA_FAULT_STEP="${MEGA_TEST_GITHUB_FAULT_PREFLIGHT_WAIT_STEP:-}" \
    python3 -c '
import datetime, json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_dir = os.environ.get("MEGA_RUN_DIR", "")
fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def parse_utc(val):
    if not isinstance(val, str) or not val.endswith("Z"):
        return None
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

def fmt_utc(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def fail(reason):
    print("null")
    print(f"guard_stage=operator_preflight_wait_marker guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

raw_stdin = sys.stdin.read().strip()
env = {}
if raw_stdin:
    try:
        env = json.loads(raw_stdin)
    except Exception:
        fail("invalid_envelope_json")
    if not isinstance(env, dict):
        fail("invalid_envelope_type")

if not run_dir or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")

run_dir = os.path.abspath(run_dir)
manifest_path = os.path.join(run_dir, "manifest.json")

# AC-1: Only enter AwaitingOperatorPreflight after OX-143 durable manifest exists.
if not os.path.isfile(manifest_path):
    fail("ox143_manifest_missing")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("ox143_manifest_corrupt")

m_uuid = manifest.get("run_uuid") if isinstance(manifest, dict) else None
if (
    not isinstance(m_uuid, str)
    or not UUID_RE.match(m_uuid)
    or manifest.get("repo_name") != f"mega2-gs-live-{m_uuid}"
):
    fail("ox143_manifest_invalid")

req_uuid = env.get("run_uuid", m_uuid)
if req_uuid != m_uuid:
    fail("run_uuid_mismatch")

started_dt = parse_utc(env.get("started_at")) if env.get("started_at") is not None else datetime.datetime.now(datetime.timezone.utc)
if started_dt is None:
    fail("invalid_started_at")

timeout_secs = env.get("timeout_seconds", 300)
if type(timeout_secs) is not int or timeout_secs != 300:
    fail("invalid_timeout_seconds")

deadline_dt = started_dt + datetime.timedelta(seconds=timeout_secs)

# AC-6, AC-7, AC-8: Exact 5-field schema_version=1 marker matching manifest run_uuid.
marker = {
    "schema_version": 1,
    "run_uuid": m_uuid,
    "started_at": fmt_utc(started_dt),
    "deadline_at": fmt_utc(deadline_dt),
    "timeout_seconds": 300,
}
payload_bytes = (json.dumps(marker, sort_keys=True) + "\n").encode("utf-8")

# AC-2..AC-5: Create-only O_EXCL at fixed path, mode 0600, file fsync, parent dir fsync.
marker_path = os.path.join(run_dir, "operator-preflight-wait.json")
old_umask = os.umask(0o077)
try:
    try:
        fd = os.open(marker_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        fail("wait_marker_already_exists")
    except OSError:
        fail("wait_marker_create_failed")
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        if fault_step == "file_fsync":
            fail("wait_marker_file_fsync_failed")
        os.fsync(fd)
    except SystemExit:
        raise
    except OSError:
        fail("wait_marker_file_fsync_failed")
    finally:
        os.close(fd)

    if fault_step == "dir_fsync":
        fail("wait_marker_dir_fsync_failed")
    try:
        fsync_dir(run_dir)
    except OSError:
        fail("wait_marker_dir_fsync_failed")
finally:
    os.umask(old_umask)

print(json.dumps({
    "kind": "OperatorPreflightWaitEntered",
    "state": "AwaitingOperatorPreflight",
    "marker_path": marker_path,
    "marker": marker,
}, sort_keys=True))
'
}

# OX-385 AC-1..AC-8: Bounded 300-second monotonic deadline and restart recovery
# over OX-372 `$OX_LIVE_RUN_DIR/operator-preflight-wait.json`. Enforces exact
# integer timeout_seconds==300 (AC-1), deadline_at == started_at + 300s (AC-2),
# active monotonic wait (AC-3), restart reuse without resetting window (AC-4),
# fail-closed on expiration (AC-5) or unprovable remaining time (AC-6), zero
# REST/SSH requests (AC-7), and source run directory preservation (AC-8).
evaluate_operator_preflight_wait_deadline_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"

    MEGA_RUN_DIR="$run_dir" python3 -c '
import datetime, json, os, re, sys, time

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
EXPECTED_KEYS = {"schema_version", "run_uuid", "started_at", "deadline_at", "timeout_seconds"}
run_dir = os.environ.get("MEGA_RUN_DIR", "")

def parse_utc(val):
    if not isinstance(val, str) or not val.endswith("Z"):
        return None
    try:
        return datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None

def fail(reason, extra=None):
    out = {
        "kind": "OperatorPreflightWaitDeadlineResult",
        "status": "fail_closed",
        "reason": reason,
        "request_gate_open": False,
        "remote_requests": 0,
        "run_dir_preserved": bool(run_dir and os.path.isdir(run_dir)),
    }
    if isinstance(extra, dict):
        out.update(extra)
    print(json.dumps(out, sort_keys=True))
    print(f"guard_stage=operator_preflight_deadline guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

raw_stdin = sys.stdin.read().strip()
env = {}
if raw_stdin:
    try:
        env = json.loads(raw_stdin)
    except Exception:
        fail("invalid_envelope_json")
    if not isinstance(env, dict):
        fail("invalid_envelope_type")

if not run_dir or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")

run_dir = os.path.abspath(run_dir)
marker_path = os.path.join(run_dir, "operator-preflight-wait.json")
manifest_path = os.path.join(run_dir, "manifest.json")
if not os.path.isfile(marker_path):
    fail("wait_marker_missing")

try:
    marker = json.loads(open(marker_path, "r", encoding="utf-8").read())
except Exception:
    fail("wait_marker_corrupt")

if not isinstance(marker, dict) or set(marker.keys()) != EXPECTED_KEYS:
    fail("wait_marker_invalid_schema")

if type(marker.get("schema_version")) is not int or marker["schema_version"] != 1:
    fail("wait_marker_invalid_schema_version")

run_uuid = marker.get("run_uuid")
if not isinstance(run_uuid, str) or not UUID_RE.match(run_uuid):
    fail("wait_marker_invalid_run_uuid")

if os.path.isfile(manifest_path):
    try:
        manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
        if manifest.get("run_uuid") != run_uuid:
            fail("wait_marker_manifest_uuid_mismatch")
    except SystemExit:
        raise
    except Exception:
        fail("manifest_corrupt")

# AC-1: timeout_seconds must be strictly integer 300.
timeout_secs = marker.get("timeout_seconds")
if type(timeout_secs) is not int or timeout_secs != 300:
    fail("invalid_timeout_seconds_not_300")

# AC-2: deadline_at must equal started_at + 300s exactly.
started_dt = parse_utc(marker.get("started_at"))
deadline_dt = parse_utc(marker.get("deadline_at"))
if started_dt is None or deadline_dt is None:
    fail("unprovable_marker_timestamps")
if int((deadline_dt - started_dt).total_seconds()) != 300:
    fail("deadline_not_started_plus_300")

restarted = bool(env.get("restarted_process", False))

if env.get("clock_unprovable") is True:
    fail("unprovable_remaining_time")

now_utc = parse_utc(env.get("now_utc")) if env.get("now_utc") is not None else datetime.datetime.now(datetime.timezone.utc)
if now_utc is None:
    fail("unprovable_remaining_time")

# AC-6: Backward wall clock relative to marker started_at makes remaining time unprovable -> fail closed.
if now_utc < started_dt:
    fail("unprovable_remaining_time")

wall_remaining = (deadline_dt - now_utc).total_seconds()

if restarted:
    # AC-4: Restarted process reuses original persisted deadline without resetting.
    remaining = wall_remaining
    clock_mode = "persisted_deadline_after_restart"
else:
    # AC-3: Active process uses monotonic clock bounded to original 300s deadline.
    mono_start = env.get("monotonic_start_seconds")
    mono_now = env.get("monotonic_now_seconds")
    if mono_start is None and mono_now is None:
        mono_start = 0.0
        mono_now = 0.0
    elif (
        not isinstance(mono_start, (int, float)) or isinstance(mono_start, bool)
        or not isinstance(mono_now, (int, float)) or isinstance(mono_now, bool)
    ):
        fail("unprovable_remaining_time")
    mono_elapsed = float(mono_now) - float(mono_start)
    if mono_elapsed < 0.0:
        fail("unprovable_remaining_time")
    remaining = min(300.0 - mono_elapsed, wall_remaining)
    clock_mode = "monotonic"

# AC-5, AC-7, AC-8: Expired deadline fails closed, zero REST/SSH, preserves source run dir.
if remaining <= 0.0:
    fail("preflight_wait_deadline_expired", {
        "run_uuid": run_uuid,
        "started_at": marker["started_at"],
        "deadline_at": marker["deadline_at"],
        "clock_mode": clock_mode,
        "remaining_seconds": 0.0,
        "deadline_reset": False,
    })

print(json.dumps({
    "kind": "OperatorPreflightWaitDeadlineResult",
    "status": "within_deadline",
    "run_uuid": run_uuid,
    "started_at": marker["started_at"],
    "deadline_at": marker["deadline_at"],
    "timeout_seconds": 300,
    "clock_mode": clock_mode,
    "remaining_seconds": remaining,
    "deadline_reset": False,
    "request_gate_open": False,
    "remote_requests": 0,
    "run_dir_preserved": True,
}, sort_keys=True))
'
}

# OX-373 AC-1..AC-8: Strict schema-v1 validator for both API-derived
# `operator-preflight.json` (exact 10 fields) and pre-request trusted
# `operator-preflight.expected.json` (exact 9 fields). Enforces integer
# schema_version==1 (AC-1), exact field sets with zero missing/unknown keys
# (AC-2, AC-3), strict JSON value types (AC-4), namespace_kind in
# {personal, org} (AC-5), 64-char lowercase hex SHA-256 token fingerprints
# (AC-6), zero token/Authorization/secret literals in keys or values (AC-7),
# and byte-for-byte fingerprint equality between expected & artifact (AC-8).
validate_operator_preflight_schema_v1_from_stdin() {
    python3 -c '
import json, os, re, sys

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ARTIFACT_KEYS = {
    "schema_version",
    "run_uuid",
    "repo_owner",
    "repo_name",
    "namespace_kind",
    "operator_login",
    "namespace_authority",
    "scopes",
    "token_fingerprint_sha256",
    "created_at",
}
EXPECTED_KEYS = {
    "schema_version",
    "run_uuid",
    "operator_login",
    "namespace_kind",
    "namespace_owner",
    "namespace_authority",
    "scopes",
    "token_fingerprint_sha256",
    "created_at",
}
SECRET_MARKERS = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghs_",
    "BEGIN OPENSSH PRIVATE KEY",
    "BEGIN PRIVATE KEY",
    "Authorization:",
    "Bearer ",
)

def fail(reason):
    print("null")
    print(f"guard_stage=operator_preflight_schema_v1 guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def load_doc(raw_or_path, label):
    if isinstance(raw_or_path, str) and os.path.isfile(raw_or_path):
        raw = open(raw_or_path, "r", encoding="utf-8").read()
        for m in SECRET_MARKERS:
            if m in raw:
                fail(f"{label}_secret_marker_forbidden")
        try:
            obj = json.loads(raw)
        except Exception:
            fail(f"{label}_malformed_json")
        return obj, raw
    elif isinstance(raw_or_path, dict):
        raw = json.dumps(raw_or_path, sort_keys=True)
        for m in SECRET_MARKERS:
            if m in raw:
                fail(f"{label}_secret_marker_forbidden")
        return raw_or_path, raw
    elif isinstance(raw_or_path, str):
        for m in SECRET_MARKERS:
            if m in raw_or_path:
                fail(f"{label}_secret_marker_forbidden")
        try:
            obj = json.loads(raw_or_path)
        except Exception:
            fail(f"{label}_malformed_json")
        return obj, raw_or_path
    else:
        fail(f"{label}_missing")

def validate_doc(doc, expected_keys, str_keys, label):
    if not isinstance(doc, dict):
        fail(f"{label}_not_object")
    keys = set(doc.keys())
    if keys != expected_keys:
        missing = sorted(expected_keys - keys)
        unknown = sorted(keys - expected_keys)
        if missing:
            fail(f"{label}_missing_fields")
        if unknown:
            fail(f"{label}_unknown_fields")
    if type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
        fail(f"{label}_invalid_schema_version")
    for k in str_keys:
        v = doc[k]
        if not isinstance(v, str) or not v.strip():
            fail(f"{label}_invalid_type_{k}")
    scopes = doc["scopes"]
    if not isinstance(scopes, list) or not all(isinstance(s, str) and s.strip() for s in scopes):
        fail(f"{label}_invalid_scopes_type")
    if doc["namespace_kind"] not in ("personal", "org"):
        fail(f"{label}_invalid_namespace_kind")
    fp = doc["token_fingerprint_sha256"]
    if not isinstance(fp, str) or not SHA256_RE.match(fp):
        fail(f"{label}_invalid_token_fingerprint")

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

artifact, _a_raw = load_doc(env.get("artifact", env.get("artifact_path")), "artifact")
expected, _e_raw = load_doc(env.get("expected", env.get("expected_path")), "expected")

validate_doc(
    artifact,
    ARTIFACT_KEYS,
    ("run_uuid", "repo_owner", "repo_name", "namespace_kind", "operator_login", "namespace_authority", "token_fingerprint_sha256", "created_at"),
    "artifact",
)
validate_doc(
    expected,
    EXPECTED_KEYS,
    ("run_uuid", "operator_login", "namespace_kind", "namespace_owner", "namespace_authority", "token_fingerprint_sha256", "created_at"),
    "expected",
)

# AC-8: Byte-for-byte equality of token_fingerprint_sha256 between expected & artifact.
if artifact["token_fingerprint_sha256"] != expected["token_fingerprint_sha256"]:
    fail("token_fingerprint_mismatch")

print(json.dumps({
    "kind": "ValidatedOperatorPreflightSchemaV1",
    "schema_version": 1,
    "namespace_kind": artifact["namespace_kind"],
    "token_fingerprint_sha256": artifact["token_fingerprint_sha256"],
    "artifact": artifact,
    "expected": expected,
}, sort_keys=True))
'
}

# OX-386 AC-1..AC-4: Strict UTC RFC 3339 `created_at` time-range validator for
# operator preflight. Enforces UTC RFC 3339 parsing on manifest, trusted
# expected, API-derived artifact, and injected `now_utc` (AC-1), and enforces
# `manifest.created_at <= expected.created_at <= artifact.created_at <= now_utc`
# (AC-2, AC-3, AC-4). Pure offline; zero network I/O.
validate_operator_preflight_created_at_from_stdin() {
    python3 -c '
import datetime, json, re, sys

RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")

def fail(reason):
    print("null")
    print(f"guard_stage=operator_preflight_created_at guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def parse_utc(val, label):
    if not isinstance(val, str) or not RFC3339_UTC_RE.match(val):
        fail(f"invalid_utc_timestamp_{label}")
    try:
        dt = datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        fail(f"invalid_utc_timestamp_{label}")
    if dt.tzinfo is None or dt.utcoffset() != datetime.timedelta(0):
        fail(f"invalid_utc_timestamp_{label}")
    return dt

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

m_ts = parse_utc(env.get("manifest_created_at"), "manifest")
e_ts = parse_utc(env.get("expected_created_at"), "expected")
a_ts = parse_utc(env.get("artifact_created_at"), "artifact")
now_ts = parse_utc(env.get("now_utc"), "now")

# AC-2: expected.created_at >= manifest.created_at
if e_ts < m_ts:
    fail("expected_earlier_than_manifest")

# AC-3: artifact.created_at >= expected.created_at
if a_ts < e_ts:
    fail("artifact_earlier_than_expected")

# AC-4: artifact.created_at <= now_utc
if a_ts > now_ts:
    fail("artifact_later_than_now")

print(json.dumps({
    "kind": "ValidatedOperatorPreflightCreatedAt",
    "manifest_created_at": env["manifest_created_at"],
    "expected_created_at": env["expected_created_at"],
    "artifact_created_at": env["artifact_created_at"],
    "now_utc": env["now_utc"],
}, sort_keys=True))
'
}

# OX-374 AC-1..AC-8: Semantic run/repo/operator/authority/scope matcher for
# operator preflight. Consumes OX-143 manifest, OX-203 trusted expected input,
# and API-derived artifact (invoking OX-373 schema v1 & OX-386 created_at
# checks), never using artifact fields as expected baselines, never reading
# non-existent `artifact.namespace_owner`, and enforcing exact sorted scope set
# `["delete_repo", "repo"]`. Pure offline; zero REST/SSH requests.
match_operator_preflight_authority_from_stdin() {
    local script_path="$0"
    MEGA_SCRIPT_PATH="$script_path" python3 -c '
import json, os, subprocess, sys

EXPECTED_SCOPES = ["delete_repo", "repo"]
script_path = os.environ["MEGA_SCRIPT_PATH"]

def fail(reason):
    print("null")
    print(f"guard_stage=operator_preflight_match guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

try:
    env = json.loads(sys.stdin.read())
except Exception:
    fail("invalid_envelope_json")

if not isinstance(env, dict):
    fail("invalid_envelope_type")

manifest = env.get("manifest")
if not isinstance(manifest, dict):
    mpath = env.get("manifest_path")
    if isinstance(mpath, str) and os.path.isfile(mpath):
        try:
            manifest = json.loads(open(mpath, "r", encoding="utf-8").read())
        except Exception:
            fail("manifest_corrupt")
    else:
        fail("missing_manifest")

# Delegate schema-v1 & token fingerprint binding to OX-373.
s373 = subprocess.run(
    [script_path, "--validate-operator-preflight-schema-v1"],
    input=json.dumps({
        "artifact": env.get("artifact", env.get("artifact_path")),
        "expected": env.get("expected", env.get("expected_path")),
    }),
    text=True,
    capture_output=True,
)
if s373.returncode != 0:
    fail("ox373_schema_validation_failed")
v373 = json.loads(s373.stdout)
artifact = v373["artifact"]
expected = v373["expected"]

# Delegate UTC created_at bounds to OX-386 when now_utc & manifest.created_at are supplied.
if env.get("now_utc") is not None and manifest.get("created_at") is not None:
    s386 = subprocess.run(
        [script_path, "--validate-operator-preflight-created-at"],
        input=json.dumps({
            "manifest_created_at": manifest.get("created_at"),
            "expected_created_at": expected.get("created_at"),
            "artifact_created_at": artifact.get("created_at"),
            "now_utc": env.get("now_utc"),
        }),
        text=True,
        capture_output=True,
    )
    if s386.returncode != 0:
        fail("ox386_created_at_validation_failed")

m_uuid = manifest.get("run_uuid")
m_owner = manifest.get("canonical_owner")
m_repo = manifest.get("repo_name")
m_ns_kind = manifest.get("namespace_kind")
if (
    not isinstance(m_uuid, str) or not m_uuid
    or not isinstance(m_owner, str) or not m_owner
    or not isinstance(m_repo, str) or m_repo != f"mega2-gs-live-{m_uuid}"
    or m_ns_kind not in ("personal", "org")
):
    fail("invalid_manifest_identity")

# AC-1: Both artifact and expected run_uuid match OX-143 manifest UUID.
if artifact["run_uuid"] != m_uuid or expected["run_uuid"] != m_uuid:
    fail("run_uuid_mismatch")

# AC-2: artifact.repo_owner == manifest owner AND expected.namespace_owner == manifest owner.
if artifact["repo_owner"] != m_owner or expected["namespace_owner"] != m_owner:
    fail("repo_owner_mismatch")

# AC-3: artifact.repo_name == manifest repo_name.
if artifact["repo_name"] != m_repo:
    fail("repo_name_mismatch")

# AC-4: artifact.namespace_kind == expected.namespace_kind == manifest.namespace_kind.
if artifact["namespace_kind"] != m_ns_kind or expected["namespace_kind"] != m_ns_kind:
    fail("namespace_kind_mismatch")

# AC-5: artifact.operator_login == trusted expected.operator_login (never self-referenced).
# For personal namespace, operator_login must ALSO equal manifest owner.
if artifact["operator_login"] != expected["operator_login"]:
    fail("operator_login_mismatch")
if m_ns_kind == "personal" and artifact["operator_login"] != m_owner:
    fail("personal_operator_must_equal_owner")

# AC-6 & AC-7: Compare artifact.namespace_authority strictly against trusted expected label.
if artifact["namespace_authority"] != expected["namespace_authority"]:
    fail("namespace_authority_mismatch")
if m_ns_kind == "personal":
    if expected["namespace_authority"] != "personal-owner":
        fail("personal_authority_must_be_personal_owner")
else:
    if expected["namespace_authority"] != "org-admin-create-delete-verified":
        fail("org_authority_must_be_verified_label")

# AC-8 (2026-11-30 owner genedna amendment): Both expected and artifact scopes
# MUST contain the required minimum set {"delete_repo", "repo"} (missing either
# is rejected; additional scopes on the operator PAT are permitted).
required_scopes = set(EXPECTED_SCOPES)
exp_scopes = set(expected["scopes"])
art_scopes = set(artifact["scopes"])
if not required_scopes.issubset(exp_scopes) or not required_scopes.issubset(art_scopes):
    fail("scopes_exact_set_mismatch")

print(json.dumps({
    "kind": "MatchedOperatorPreflight",
    "run_uuid": m_uuid,
    "namespace_kind": m_ns_kind,
    "repo_owner": m_owner,
    "repo_name": m_repo,
    "operator_login": expected["operator_login"],
    "namespace_authority": expected["namespace_authority"],
    "scopes": EXPECTED_SCOPES,
    "token_fingerprint_sha256": artifact["token_fingerprint_sha256"],
    "remote_requests": 0,
}, sort_keys=True))
'
}

# OX-375 AC-1..AC-8: Durable immutable operator preflight accepted receipt gate.
# Verifies OX-143 manifest, OX-372/OX-385 wait deadline (300s), OX-373 schema v1,
# OX-386 UTC created_at bounds, OX-374 semantic run/owner/authority/scope match,
# and for org namespaces validates mode-0600 `operator-authority-evidence.json`
# (run_uuid, operator_login, namespace_kind=org, namespace_owner, authority,
# verified_at <= expected.created_at). Publishes immutable schema_version=1
# `$OX_LIVE_RUN_DIR/operator-preflight-accepted.json` via mode-0600 same-dir
# temp file -> file fsync -> atomic rename -> parent dir fsync. Zero REST/SSH.
accept_operator_preflight_receipt_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"
    local script_path="$0"
    local fault_step="${MEGA_OX375_FAULT_STEP:-}"

    MEGA_RUN_DIR="$run_dir" MEGA_SCRIPT_PATH="$script_path" MEGA_FAULT_STEP="$fault_step" python3 -c '
import datetime, hashlib, json, os, re, secrets, stat, subprocess, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
run_dir = os.environ.get("MEGA_RUN_DIR", "")
script_path = os.environ["MEGA_SCRIPT_PATH"]
fault_step = os.environ.get("MEGA_FAULT_STEP", "")

def fail(reason, extra=None):
    out = {
        "kind": "OperatorPreflightAcceptedReceiptResult",
        "status": "rejected",
        "reason": reason,
        "durable": False,
        "dispatch_permitted": False,
        "remote_requests": 0,
        "run_dir_preserved": bool(run_dir and os.path.isdir(run_dir)),
    }
    if isinstance(extra, dict):
        out.update(extra)
    print(json.dumps(out, sort_keys=True))
    print(f"guard_stage=operator_preflight_accepted_receipt guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def parse_utc(val):
    if not isinstance(val, str) or not RFC3339_UTC_RE.match(val):
        return None
    try:
        dt = datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != datetime.timedelta(0):
        return None
    return dt

def fmt_utc(dt):
    return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

raw_stdin = sys.stdin.read().strip()
env = {}
if raw_stdin:
    try:
        env = json.loads(raw_stdin)
    except Exception:
        fail("invalid_envelope_json")
    if not isinstance(env, dict):
        fail("invalid_envelope_type")

if not fault_step and isinstance(env.get("fault_step"), str):
    fault_step = env["fault_step"]

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

# AC-5: Fixed target path strictly inside $OX_LIVE_RUN_DIR; immutable create-only.
receipt_path = os.path.join(run_dir, "operator-preflight-accepted.json")
if os.path.dirname(os.path.abspath(receipt_path)) != run_dir:
    fail("receipt_path_outside_run_dir")
if os.path.islink(receipt_path) or os.path.lexists(receipt_path):
    fail("receipt_already_exists_immutable")

manifest_path = os.path.join(run_dir, "manifest.json")
artifact_path = os.path.join(run_dir, "operator-preflight.json")
expected_path = os.path.join(run_dir, "operator-preflight.expected.json")
wait_marker_path = os.path.join(run_dir, "operator-preflight-wait.json")

for label, p in (
    ("manifest", manifest_path),
    ("artifact", artifact_path),
    ("expected", expected_path),
    ("wait_marker", wait_marker_path),
):
    if os.path.islink(p) or not os.path.isfile(p):
        fail(f"missing_{label}")

try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("manifest_corrupt")
if not isinstance(manifest, dict):
    fail("manifest_corrupt")

now_utc_str = env.get("now_utc")
if now_utc_str is None:
    now_dt = datetime.datetime.now(datetime.timezone.utc)
    now_utc_str = fmt_utc(now_dt)
else:
    now_dt = parse_utc(now_utc_str)
    if now_dt is None:
        fail("invalid_now_utc")

# Enforce OX-385 300s preflight wait deadline before accepting.
wait_payload = {"now_utc": now_utc_str}
for k in ("restarted_process", "monotonic_start_seconds", "monotonic_now_seconds", "clock_unprovable"):
    if k in env:
        wait_payload[k] = env[k]
sub_env = dict(os.environ)
sub_env["OX_LIVE_RUN_DIR"] = run_dir
s385 = subprocess.run(
    [script_path, "--evaluate-operator-preflight-wait-deadline"],
    input=json.dumps(wait_payload),
    text=True,
    capture_output=True,
    env=sub_env,
)
if s385.returncode != 0:
    fail("ox385_preflight_wait_deadline_rejected")

# Enforce OX-373 schema v1 + OX-386 created_at + OX-374 semantic/authority/scope match.
s374 = subprocess.run(
    [script_path, "--match-operator-preflight-authority"],
    input=json.dumps({
        "manifest_path": manifest_path,
        "artifact_path": artifact_path,
        "expected_path": expected_path,
        "now_utc": now_utc_str,
    }),
    text=True,
    capture_output=True,
    env=sub_env,
)
if s374.returncode != 0:
    fail("ox374_preflight_match_rejected")
matched = json.loads(s374.stdout)

try:
    expected_doc = json.loads(open(expected_path, "r", encoding="utf-8").read())
except Exception:
    fail("expected_corrupt")
expected_created_dt = parse_utc(expected_doc.get("created_at"))
if expected_created_dt is None:
    fail("invalid_expected_created_at")

m_uuid = matched["run_uuid"]
ns_kind = matched["namespace_kind"]
owner = matched["repo_owner"]
repo_name = matched["repo_name"]
op_login = matched["operator_login"]
ns_auth = matched["namespace_authority"]

# AC-2: Org namespace requires mode-0600 operator-authority-evidence.json matching
# run_uuid, operator_login, namespace_kind=org, namespace_owner, authority, and
# verified_at <= expected.created_at. Personal namespace does NOT require this file.
org_authority_checked = False
if ns_kind == "org":
    auth_ev_path = os.path.join(run_dir, "operator-authority-evidence.json")
    if os.path.islink(auth_ev_path) or not os.path.isfile(auth_ev_path):
        fail("missing_org_authority_evidence")
    st = os.lstat(auth_ev_path)
    if stat.S_IMODE(st.st_mode) != 0o600:
        fail("org_authority_evidence_insecure_mode")
    try:
        auth_ev = json.loads(open(auth_ev_path, "r", encoding="utf-8").read())
    except Exception:
        fail("org_authority_evidence_corrupt")
    if not isinstance(auth_ev, dict):
        fail("org_authority_evidence_corrupt")
    if (
        auth_ev.get("run_uuid") != m_uuid
        or auth_ev.get("operator_login") != op_login
        or auth_ev.get("namespace_kind") != "org"
        or auth_ev.get("namespace_owner") != owner
        or auth_ev.get("authority") != "org-admin-create-delete-verified"
        or auth_ev.get("authority") != ns_auth
    ):
        fail("org_authority_evidence_mismatch")
    ver_dt = parse_utc(auth_ev.get("verified_at"))
    if ver_dt is None or ver_dt > expected_created_dt:
        fail("org_authority_evidence_verified_at_invalid")
    org_authority_checked = True

# AC-3: Record SHA-256 of the raw operator-preflight.json artifact bytes.
artifact_bytes = open(artifact_path, "rb").read()
artifact_sha256 = hashlib.sha256(artifact_bytes).hexdigest()

# AC-4: UTC RFC 3339 accepted_at timestamp.
accepted_at_str = env.get("accepted_at")
if accepted_at_str is None:
    accepted_at_str = fmt_utc(now_dt)
else:
    if parse_utc(accepted_at_str) is None:
        fail("invalid_accepted_at")

# AC-1..AC-4: Immutable schema_version=1 accepted receipt.
receipt = {
    "schema_version": 1,
    "run_uuid": m_uuid,
    "repo_owner": owner,
    "repo_name": repo_name,
    "namespace_kind": ns_kind,
    "operator_login": op_login,
    "namespace_authority": ns_auth,
    "preflight_artifact_sha256": artifact_sha256,
    "accepted_at": accepted_at_str,
}
payload_bytes = (json.dumps(receipt, sort_keys=True) + "\n").encode("utf-8")

# AC-6, AC-7, AC-8 & OX-237: Same-dir mode-0600 temp -> file fsync -> atomic rename -> dir fsync.
persistence_order = []
tmp_path = os.path.join(run_dir, f".operator-preflight-accepted.tmp.{os.getpid()}.{secrets.token_hex(6)}")
old_umask = os.umask(0o077)
try:
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        fail("receipt_tmp_create_failed")
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        persistence_order.append("write_tmp_0600")
        if fault_step == "file_fsync":
            raise OSError("injected_file_fsync_failure")
        os.fsync(fd)
        persistence_order.append("file_fsync")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fail("receipt_file_fsync_failed", {"persistence_order": persistence_order})
    else:
        os.close(fd)

    if os.path.lexists(receipt_path):
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fail("receipt_already_exists_immutable")

    try:
        os.replace(tmp_path, receipt_path)
        persistence_order.append("atomic_rename")
    except OSError:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        fail("receipt_atomic_rename_failed", {"persistence_order": persistence_order})

    try:
        if fault_step == "dir_fsync":
            raise OSError("injected_dir_fsync_failure")
        fsync_dir(run_dir)
        persistence_order.append("dir_fsync")
    except OSError:
        try:
            os.unlink(receipt_path)
        except OSError:
            pass
        fail("receipt_dir_fsync_failed", {"persistence_order": persistence_order})
finally:
    os.umask(old_umask)

print(json.dumps({
    "kind": "OperatorPreflightAcceptedReceiptResult",
    "status": "accepted",
    "durable": True,
    "dispatch_permitted": True,
    "receipt_path": receipt_path,
    "org_authority_evidence_checked": org_authority_checked,
    "persistence_order": persistence_order,
    "receipt": receipt,
    "remote_requests": 0,
}, sort_keys=True))
'
}

# OX-375 AC-8 & OX-238 dispatch prerequisite: Verifies durable mode-0600
# `$OX_LIVE_RUN_DIR/operator-preflight-accepted.json` against the same-run
# manifest and current `operator-preflight.json` SHA-256 (catching tampering or
# replacement after acceptance). Pure offline; zero REST/SSH.
verify_operator_preflight_accepted_receipt_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"

    MEGA_RUN_DIR="$run_dir" python3 -c '
import datetime, hashlib, json, os, re, stat, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
EXPECTED_KEYS = {
    "schema_version",
    "run_uuid",
    "repo_owner",
    "repo_name",
    "namespace_kind",
    "operator_login",
    "namespace_authority",
    "preflight_artifact_sha256",
    "accepted_at",
}
run_dir = os.environ.get("MEGA_RUN_DIR", "")

def fail(reason):
    print(json.dumps({
        "kind": "VerifiedOperatorPreflightAcceptedReceipt",
        "verified": False,
        "dispatch_permitted": False,
        "reason": reason,
        "remote_requests": 0,
    }, sort_keys=True))
    print(f"guard_stage=verify_operator_preflight_accepted_receipt guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def parse_utc(val):
    if not isinstance(val, str) or not RFC3339_UTC_RE.match(val):
        return None
    try:
        dt = datetime.datetime.fromisoformat(val.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() != datetime.timedelta(0):
        return None
    return dt

raw_stdin = sys.stdin.read().strip()
env = {}
if raw_stdin:
    try:
        env = json.loads(raw_stdin)
    except Exception:
        fail("invalid_envelope_json")
    if not isinstance(env, dict):
        fail("invalid_envelope_type")

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

manifest_path = os.path.join(run_dir, "manifest.json")
artifact_path = os.path.join(run_dir, "operator-preflight.json")
expected_path = os.path.join(run_dir, "operator-preflight.expected.json")
receipt_path = os.path.join(run_dir, "operator-preflight-accepted.json")

for label, p in (
    ("manifest", manifest_path),
    ("artifact", artifact_path),
    ("expected", expected_path),
    ("receipt", receipt_path),
):
    if os.path.islink(p) or not os.path.isfile(p):
        fail(f"missing_{label}")

st_rec = os.lstat(receipt_path)
if stat.S_IMODE(st_rec.st_mode) != 0o600:
    fail("receipt_insecure_mode")

try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
    expected_doc = json.loads(open(expected_path, "r", encoding="utf-8").read())
    receipt = json.loads(open(receipt_path, "r", encoding="utf-8").read())
except Exception:
    fail("json_corrupt")

if not isinstance(manifest, dict) or not isinstance(expected_doc, dict) or not isinstance(receipt, dict):
    fail("json_corrupt")

if set(receipt.keys()) != EXPECTED_KEYS:
    fail("receipt_schema_keys_mismatch")
if type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1:
    fail("receipt_invalid_schema_version")

m_uuid = manifest.get("run_uuid")
req_uuid = env.get("expected_run_uuid", m_uuid)
if (
    not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid)
    or req_uuid != m_uuid
    or receipt.get("run_uuid") != m_uuid
    or receipt.get("repo_owner") != manifest.get("canonical_owner")
    or receipt.get("repo_name") != manifest.get("repo_name")
    or receipt.get("namespace_kind") != manifest.get("namespace_kind")
    or receipt.get("operator_login") != expected_doc.get("operator_login")
    or receipt.get("namespace_authority") != expected_doc.get("namespace_authority")
):
    fail("receipt_identity_mismatch")

if parse_utc(receipt.get("accepted_at")) is None:
    fail("receipt_invalid_accepted_at")

rec_sha = receipt.get("preflight_artifact_sha256")
if not isinstance(rec_sha, str) or not SHA256_RE.match(rec_sha):
    fail("receipt_invalid_sha256")

actual_sha = hashlib.sha256(open(artifact_path, "rb").read()).hexdigest()
if actual_sha != rec_sha:
    fail("preflight_artifact_replaced_or_tampered")

if receipt["namespace_kind"] == "org":
    auth_ev_path = os.path.join(run_dir, "operator-authority-evidence.json")
    if os.path.islink(auth_ev_path) or not os.path.isfile(auth_ev_path):
        fail("missing_org_authority_evidence")
    if stat.S_IMODE(os.lstat(auth_ev_path).st_mode) != 0o600:
        fail("org_authority_evidence_insecure_mode")
    try:
        auth_ev = json.loads(open(auth_ev_path, "r", encoding="utf-8").read())
    except Exception:
        fail("org_authority_evidence_corrupt")
    exp_dt = parse_utc(expected_doc.get("created_at"))
    ver_dt = parse_utc(auth_ev.get("verified_at")) if isinstance(auth_ev, dict) else None
    if (
        not isinstance(auth_ev, dict)
        or auth_ev.get("run_uuid") != m_uuid
        or auth_ev.get("operator_login") != receipt["operator_login"]
        or auth_ev.get("namespace_kind") != "org"
        or auth_ev.get("namespace_owner") != receipt["repo_owner"]
        or auth_ev.get("authority") != "org-admin-create-delete-verified"
        or exp_dt is None
        or ver_dt is None
        or ver_dt > exp_dt
    ):
        fail("org_authority_evidence_mismatch")

print(json.dumps({
    "kind": "VerifiedOperatorPreflightAcceptedReceipt",
    "verified": True,
    "dispatch_permitted": True,
    "run_uuid": m_uuid,
    "preflight_artifact_sha256": actual_sha,
    "receipt_path": receipt_path,
    "receipt": receipt,
    "remote_requests": 0,
}, sort_keys=True))
'
}

# OX-376 AC-1..AC-8: Sanitized UUID-scoped live evidence bundle writer and
# post-write re-read SHA-256 verifier. Writes ONLY under `<archive_root>/<run_uuid>/`
# (defaulting to `plan-20260920.md（本文件）§已删除工件/<run_uuid>/`), emits
# `bundle-index.json` (schema_version=1, run_uuid, terminal_result in
# PASS|FAIL|BLOCKED|TIMEOUT, repo owner/name/numeric ID/node ID, per-file SHA-256),
# requires `operator-authority-evidence.json` + all `source_refs` files for org runs,
# scans every file & index for zero token/private-key/Authorization/secret markers,
# and re-reads & verifies every SHA-256 via `--verify-archive` before returning success.
write_evidence_archive_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"
    local archive_root="${OX_LIVE_ARCHIVE_ROOT:-plan-20260920.md（本文件）§已删除工件}"
    local script_path="$0"
    local fault_tamper="${MEGA_OX376_FAULT_TAMPER_FILE:-}"

    MEGA_RUN_DIR="$run_dir" MEGA_ARCHIVE_ROOT="$archive_root" MEGA_SCRIPT_PATH="$script_path" MEGA_FAULT_TAMPER="$fault_tamper" python3 -c '
import datetime, hashlib, json, os, re, secrets, subprocess, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
VALID_RESULTS = ("PASS", "FAIL", "BLOCKED", "TIMEOUT")
SECRET_MARKERS = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghs_",
    "BEGIN OPENSSH PRIVATE KEY",
    "BEGIN PRIVATE KEY",
    "BEGIN RSA PRIVATE KEY",
    "Authorization:",
    "Bearer ",
    "MEGA_TEST_GITHUB_TOKEN=",
)
STANDARD_FILES = (
    "manifest.json",
    "operator-preflight-wait.json",
    "operator-preflight.expected.json",
    "operator-preflight.json",
    "operator-preflight-accepted.json",
    "live-proof.json",
    "held-open-deadline.json",
    "operator-done.json",
    "key-absence-proof.json",
    "repo-absence-proof.json",
    "local-cleanup-proof.json",
    "terminal-proof.json",
)
FORBIDDEN_BASENAMES = ("id_ed25519", "id_rsa", "ssh_key.secret")

run_dir = os.environ.get("MEGA_RUN_DIR", "")
default_archive_root = os.environ.get("MEGA_ARCHIVE_ROOT", "")
script_path = os.environ["MEGA_SCRIPT_PATH"]
fault_tamper = os.environ.get("MEGA_FAULT_TAMPER", "")

def fail(reason, extra=None):
    out = {
        "kind": "EvidenceArchiveResult",
        "status": "rejected",
        "reason": reason,
        "verified": False,
        "run_dir_preserved": bool(run_dir and os.path.isdir(run_dir)),
    }
    if isinstance(extra, dict):
        out.update(extra)
    print(json.dumps(out, sort_keys=True))
    print(f"guard_stage=evidence_archive_writer guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def has_secret_bytes(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="replace")
    for marker in SECRET_MARKERS:
        if marker in text:
            return True
    live_tok = os.environ.get("MEGA_TEST_GITHUB_TOKEN", "")
    if len(live_tok) >= 8 and live_tok in text:
        return True
    return False

def is_safe_relpath(rel):
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return False
    norm = os.path.normpath(rel)
    if norm in (".", "..") or norm.startswith("../") or os.path.isabs(norm):
        return False
    parts = norm.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return True

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def write_atomic_0600(dst_path, data_bytes):
    parent = os.path.dirname(os.path.abspath(dst_path))
    tmp_path = os.path.join(parent, f".archive.tmp.{os.getpid()}.{secrets.token_hex(6)}")
    old_umask = os.umask(0o077)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, dst_path)
        fsync_dir(parent)
    finally:
        os.umask(old_umask)
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

raw_stdin = sys.stdin.read().strip()
try:
    env = json.loads(raw_stdin) if raw_stdin else {}
except Exception:
    fail("invalid_envelope_json")
if not isinstance(env, dict):
    fail("invalid_envelope_type")

if not fault_tamper and isinstance(env.get("fault_tamper_file"), str):
    fault_tamper = env["fault_tamper_file"]

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

terminal_result = env.get("terminal_result")
if terminal_result not in VALID_RESULTS:
    fail("invalid_terminal_result")

manifest_path = os.path.join(run_dir, "manifest.json")
if os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
    fail("missing_manifest")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("manifest_corrupt")
if not isinstance(manifest, dict):
    fail("manifest_corrupt")

m_uuid = manifest.get("run_uuid")
m_owner = manifest.get("canonical_owner") or manifest.get("repo_owner")
m_repo = manifest.get("repo_name")
m_ns_kind = manifest.get("namespace_kind")
m_repo_id = manifest.get("repo_id")
m_node_id = manifest.get("repo_node_id")

if (
    not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid)
    or not isinstance(m_owner, str) or not m_owner.strip()
    or not isinstance(m_repo, str) or m_repo != f"mega2-gs-live-{m_uuid}"
    or m_ns_kind not in ("personal", "org")
):
    fail("invalid_manifest_identity")

# Cross-check live-proof.json if present (AC-3, AC-5).
proof_path = os.path.join(run_dir, "live-proof.json")
if os.path.islink(proof_path):
    fail("symlink_not_allowed")
if os.path.isfile(proof_path):
    try:
        proof = json.loads(open(proof_path, "r", encoding="utf-8").read())
    except Exception:
        fail("live_proof_corrupt")
    if not isinstance(proof, dict):
        fail("live_proof_corrupt")
    if proof.get("run_uuid") != m_uuid:
        fail("proof_run_uuid_mismatch")
    p_owner = proof.get("canonical_owner") or proof.get("repo_owner")
    if p_owner is not None and p_owner != m_owner:
        fail("proof_repo_owner_mismatch")
    p_repo = proof.get("repo_name")
    if p_repo is not None and p_repo != m_repo:
        fail("proof_repo_name_mismatch")
    p_repo_id = proof.get("repo_id")
    if m_repo_id is not None and p_repo_id is not None and p_repo_id != m_repo_id:
        fail("proof_repo_id_mismatch")
    if m_repo_id is None and p_repo_id is not None:
        m_repo_id = p_repo_id
    p_node_id = proof.get("repo_node_id")
    if m_node_id is not None and p_node_id is not None and p_node_id != m_node_id:
        fail("proof_repo_node_id_mismatch")
    if m_node_id is None and p_node_id is not None:
        m_node_id = p_node_id

# Optional caller-supplied identity overrides must also match manifest/proof.
for k, expected_val, err_code in (
    ("run_uuid", m_uuid, "run_uuid_mismatch"),
    ("repo_owner", m_owner, "repo_owner_mismatch"),
    ("repo_name", m_repo, "repo_name_mismatch"),
    ("repo_id", m_repo_id, "repo_id_mismatch"),
    ("repo_node_id", m_node_id, "repo_node_id_mismatch"),
):
    if k in env and env[k] is not None and expected_val is not None and env[k] != expected_val:
        fail(err_code)

# AC-1: Strict UUID-scoped bundle directory under archive_root/<run_uuid>/.
archive_root = env.get("archive_root") or default_archive_root
if not isinstance(archive_root, str) or not archive_root.strip():
    fail("missing_archive_root")
archive_root_abs = os.path.abspath(archive_root)
expected_bundle_dir = os.path.join(archive_root_abs, m_uuid)

bundle_override = env.get("bundle_dir_override")
if bundle_override is not None:
    if not isinstance(bundle_override, str) or os.path.abspath(bundle_override) != expected_bundle_dir:
        fail("bundle_path_outside_uuid_scope")

if os.path.islink(archive_root_abs) or os.path.islink(expected_bundle_dir):
    fail("symlink_archive_dir_forbidden")

# Collect files to archive.
relpaths = []
for name in STANDARD_FILES:
    p = os.path.join(run_dir, name)
    if os.path.islink(p):
        fail("symlink_source_file_forbidden")
    if os.path.isfile(p):
        relpaths.append(name)

# AC-6 & AC-7: Org runs MUST include operator-authority-evidence.json and ALL source_refs files.
org_authority_included = False
source_refs = []
if m_ns_kind == "org":
    auth_rel = "operator-authority-evidence.json"
    auth_path = os.path.join(run_dir, auth_rel)
    if os.path.islink(auth_path) or not os.path.isfile(auth_path):
        fail("missing_org_authority_evidence")
    try:
        auth_doc = json.loads(open(auth_path, "r", encoding="utf-8").read())
    except Exception:
        fail("org_authority_evidence_corrupt")
    if (
        not isinstance(auth_doc, dict)
        or auth_doc.get("run_uuid") != m_uuid
        or auth_doc.get("namespace_kind") != "org"
        or auth_doc.get("namespace_owner") != m_owner
    ):
        fail("org_authority_evidence_identity_mismatch")
    refs = auth_doc.get("source_refs")
    if not isinstance(refs, list) or len(refs) == 0:
        fail("org_authority_evidence_missing_source_refs")
    relpaths.append(auth_rel)
    org_authority_included = True
    for ref in refs:
        if not is_safe_relpath(ref):
            fail("org_authority_invalid_source_ref_path")
        norm_ref = os.path.normpath(ref)
        ref_abs = os.path.join(run_dir, norm_ref)
        if not os.path.abspath(ref_abs).startswith(run_dir + os.sep):
            fail("org_authority_invalid_source_ref_path")
        if os.path.islink(ref_abs) or not os.path.isfile(ref_abs):
            fail("missing_org_authority_source_ref")
        source_refs.append(norm_ref)
        relpaths.append(norm_ref)

extra_files = env.get("extra_files", [])
if extra_files is not None:
    if not isinstance(extra_files, list):
        fail("invalid_extra_files")
    for ef in extra_files:
        if not is_safe_relpath(ef):
            fail("invalid_extra_file_path")
        norm_ef = os.path.normpath(ef)
        if os.path.basename(norm_ef) in FORBIDDEN_BASENAMES or norm_ef.endswith(".key") or norm_ef.endswith(".secret"):
            fail("secret_file_forbidden_in_archive")
        ef_abs = os.path.join(run_dir, norm_ef)
        if not os.path.abspath(ef_abs).startswith(run_dir + os.sep) or os.path.islink(ef_abs) or not os.path.isfile(ef_abs):
            fail("missing_extra_file")
        relpaths.append(norm_ef)

# Deduplicate and sort relative paths.
relpaths = sorted(set(relpaths))
if "bundle-index.json" in relpaths:
    relpaths.remove("bundle-index.json")

# AC-8: Pre-write secret scan across every source file before touching archive dir.
file_contents = {}
for rel in relpaths:
    src = os.path.join(run_dir, rel)
    raw = open(src, "rb").read()
    if has_secret_bytes(raw):
        fail("secret_leak_detected", {"offending_file": rel})
    file_contents[rel] = raw

# Create UUID-scoped bundle directory with 0700 permissions.
old_umask = os.umask(0o077)
try:
    os.makedirs(expected_bundle_dir, mode=0o700, exist_ok=True)
    os.chmod(expected_bundle_dir, 0o700)
finally:
    os.umask(old_umask)

# Write every file atomically with mode 0600 and compute its SHA-256.
file_entries = []
for rel in relpaths:
    raw = file_contents[rel]
    dst = os.path.join(expected_bundle_dir, rel)
    dst_parent = os.path.dirname(dst)
    if dst_parent != expected_bundle_dir:
        os.makedirs(dst_parent, mode=0o700, exist_ok=True)
    write_atomic_0600(dst, raw)
    file_entries.append({
        "path": rel,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size_bytes": len(raw),
    })

missing_proofs = env.get("missing_proofs", [])
if not isinstance(missing_proofs, list) or not all(isinstance(x, str) for x in missing_proofs):
    fail("invalid_missing_proofs")

now_utc = env.get("created_at") or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

index_doc = {
    "schema_version": 1,
    "run_uuid": m_uuid,
    "terminal_result": terminal_result,
    "namespace_kind": m_ns_kind,
    "repo_identity": {
        "owner": m_owner,
        "name": m_repo,
        "repo_id": m_repo_id,
        "repo_node_id": m_node_id,
    },
    "org_authority_evidence_included": org_authority_included,
    "source_refs": sorted(set(source_refs)),
    "missing_proofs": sorted(set(missing_proofs)),
    "files": file_entries,
    "created_at": now_utc,
}
index_bytes = (json.dumps(index_doc, sort_keys=True, indent=2) + "\n").encode("utf-8")
if has_secret_bytes(index_bytes):
    fail("secret_leak_detected", {"offending_file": "bundle-index.json"})

index_path = os.path.join(expected_bundle_dir, "bundle-index.json")
write_atomic_0600(index_path, index_bytes)

# Optional fault injection to prove post-write re-read verification catches corruption (AC-7).
if fault_tamper:
    tamper_target = os.path.join(expected_bundle_dir, fault_tamper)
    if os.path.isfile(tamper_target):
        with open(tamper_target, "ab") as fh:
            fh.write(b"\n#tampered\n")

# AC-7 & AC-8: Mandatory post-write re-read & SHA-256 verification before returning success.
ver = subprocess.run(
    [script_path, "--verify-archive", expected_bundle_dir],
    text=True,
    capture_output=True,
)
if ver.returncode != 0:
    fail("post_write_archive_verification_failed", {"verifier_stderr": ver.stderr.strip()})

print(json.dumps({
    "kind": "EvidenceArchiveResult",
    "status": "archived",
    "verified": True,
    "bundle_dir": expected_bundle_dir,
    "index_path": index_path,
    "run_uuid": m_uuid,
    "terminal_result": terminal_result,
    "file_count": len(file_entries),
    "run_dir_preserved": True,
    "index": index_doc,
}, sort_keys=True))
'
}

# OX-376 AC-1..AC-8 & OX-24/OX-06 VER-5: Standalone read-only archive verifier.
# Re-reads `bundle-index.json` and EVERY archived file from `<bundle_dir>`,
# verifies UUID directory scoping, schema_version=1, terminal_result enum,
# manifest/proof repo identity consistency, every file SHA-256 & byte size,
# org `operator-authority-evidence.json` + all `source_refs` presence/hashes,
# and zero secret markers across the entire bundle. Pure offline; zero network I/O.
verify_evidence_archive_dir() {
    local bundle_dir="${1:-}"
    MEGA_BUNDLE_DIR="$bundle_dir" python3 -c '
import hashlib, json, os, re, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VALID_RESULTS = ("PASS", "FAIL", "BLOCKED", "TIMEOUT")
SECRET_MARKERS = (
    "ghp_",
    "github_pat_",
    "gho_",
    "ghs_",
    "BEGIN OPENSSH PRIVATE KEY",
    "BEGIN PRIVATE KEY",
    "BEGIN RSA PRIVATE KEY",
    "Authorization:",
    "Bearer ",
    "MEGA_TEST_GITHUB_TOKEN=",
)
bundle_dir = os.environ.get("MEGA_BUNDLE_DIR", "")

def fail(reason):
    print(json.dumps({
        "kind": "VerifiedEvidenceArchive",
        "verified": False,
        "reason": reason,
    }, sort_keys=True))
    print(f"guard_stage=verify_evidence_archive guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def has_secret_bytes(raw_bytes):
    text = raw_bytes.decode("utf-8", errors="replace")
    for marker in SECRET_MARKERS:
        if marker in text:
            return True
    live_tok = os.environ.get("MEGA_TEST_GITHUB_TOKEN", "")
    if len(live_tok) >= 8 and live_tok in text:
        return True
    return False

def is_safe_relpath(rel):
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return False
    norm = os.path.normpath(rel)
    if norm in (".", "..") or norm.startswith("../") or os.path.isabs(norm):
        return False
    return True

if not bundle_dir or os.path.islink(bundle_dir) or not os.path.isdir(bundle_dir):
    fail("bundle_dir_missing")
bundle_dir = os.path.abspath(bundle_dir)
dir_uuid = os.path.basename(bundle_dir)
if not UUID_RE.match(dir_uuid):
    fail("bundle_dir_basename_not_uuid")

index_path = os.path.join(bundle_dir, "bundle-index.json")
if os.path.islink(index_path) or not os.path.isfile(index_path):
    fail("bundle_index_missing")

index_raw = open(index_path, "rb").read()
if has_secret_bytes(index_raw):
    fail("secret_leak_in_bundle_index")
try:
    idx = json.loads(index_raw.decode("utf-8"))
except Exception:
    fail("bundle_index_corrupt")
if not isinstance(idx, dict):
    fail("bundle_index_corrupt")

# AC-2, AC-3, AC-4
if type(idx.get("schema_version")) is not int or idx["schema_version"] != 1:
    fail("invalid_schema_version")
run_uuid = idx.get("run_uuid")
if run_uuid != dir_uuid:
    fail("index_run_uuid_mismatch")
term = idx.get("terminal_result")
if term not in VALID_RESULTS:
    fail("invalid_terminal_result")
ns_kind = idx.get("namespace_kind")
if ns_kind not in ("personal", "org"):
    fail("invalid_namespace_kind")

repo_id_obj = idx.get("repo_identity")
if not isinstance(repo_id_obj, dict):
    fail("missing_repo_identity")
owner = repo_id_obj.get("owner")
rname = repo_id_obj.get("name")
rid = repo_id_obj.get("repo_id")
rnode = repo_id_obj.get("repo_node_id")
if not isinstance(owner, str) or not owner.strip() or rname != f"mega2-gs-live-{run_uuid}":
    fail("invalid_repo_identity")

files = idx.get("files")
if not isinstance(files, list) or len(files) == 0:
    fail("empty_files_list")

indexed_paths = {}
for entry in files:
    if not isinstance(entry, dict):
        fail("invalid_file_entry")
    rel = entry.get("path")
    sha = entry.get("sha256")
    sz = entry.get("size_bytes")
    if (
        not is_safe_relpath(rel)
        or rel in indexed_paths
        or not isinstance(sha, str) or not SHA256_RE.match(sha)
        or type(sz) is not int or sz < 0
    ):
        fail("invalid_file_entry")
    fpath = os.path.join(bundle_dir, rel)
    if not os.path.abspath(fpath).startswith(bundle_dir + os.sep):
        fail("file_path_escape")
    if os.path.islink(fpath) or not os.path.isfile(fpath):
        fail("archived_file_missing")
    raw = open(fpath, "rb").read()
    if has_secret_bytes(raw):
        fail("secret_leak_in_archived_file")
    if len(raw) != sz or hashlib.sha256(raw).hexdigest() != sha:
        fail("archived_file_sha256_mismatch")
    indexed_paths[rel] = raw

if "manifest.json" not in indexed_paths:
    fail("manifest_missing_from_bundle")
try:
    manifest = json.loads(indexed_paths["manifest.json"].decode("utf-8"))
except Exception:
    fail("archived_manifest_corrupt")

m_owner = manifest.get("canonical_owner") or manifest.get("repo_owner")
if (
    manifest.get("run_uuid") != run_uuid
    or m_owner != owner
    or manifest.get("repo_name") != rname
    or manifest.get("namespace_kind") != ns_kind
    or (manifest.get("repo_id") is not None and manifest.get("repo_id") != rid)
    or (manifest.get("repo_node_id") is not None and manifest.get("repo_node_id") != rnode)
):
    fail("manifest_identity_mismatch")

if "live-proof.json" in indexed_paths:
    try:
        proof = json.loads(indexed_paths["live-proof.json"].decode("utf-8"))
    except Exception:
        fail("archived_proof_corrupt")
    p_owner = proof.get("canonical_owner") or proof.get("repo_owner")
    if (
        proof.get("run_uuid") != run_uuid
        or (p_owner is not None and p_owner != owner)
        or (proof.get("repo_name") is not None and proof.get("repo_name") != rname)
        or (proof.get("repo_id") is not None and rid is not None and proof.get("repo_id") != rid)
        or (proof.get("repo_node_id") is not None and rnode is not None and proof.get("repo_node_id") != rnode)
    ):
        fail("proof_identity_mismatch")

# AC-6 & AC-7: Org runs must contain operator-authority-evidence.json and every source_ref in files.
if ns_kind == "org":
    if "operator-authority-evidence.json" not in indexed_paths:
        fail("missing_org_authority_evidence")
    try:
        auth_doc = json.loads(indexed_paths["operator-authority-evidence.json"].decode("utf-8"))
    except Exception:
        fail("org_authority_evidence_corrupt")
    refs = auth_doc.get("source_refs") if isinstance(auth_doc, dict) else None
    if (
        not isinstance(auth_doc, dict)
        or auth_doc.get("run_uuid") != run_uuid
        or auth_doc.get("namespace_kind") != "org"
        or auth_doc.get("namespace_owner") != owner
        or not isinstance(refs, list)
        or len(refs) == 0
    ):
        fail("org_authority_evidence_invalid")
    for ref in refs:
        if not is_safe_relpath(ref) or os.path.normpath(ref) not in indexed_paths:
            fail("missing_org_authority_source_ref")

print(json.dumps({
    "kind": "VerifiedEvidenceArchive",
    "verified": True,
    "bundle_dir": bundle_dir,
    "run_uuid": run_uuid,
    "terminal_result": term,
    "file_count": len(indexed_paths),
}, sort_keys=True))
'
}

# OX-377 AC-1..AC-8: Atomic mode-0600 writer for `$OX_LIVE_RUN_DIR/operator-done.json`.
# Enforces fixed path inside `$OX_LIVE_RUN_DIR`, integer schema_version==1, exact
# match against OX-143 manifest `run_uuid`, same-dir temp file + fsync + atomic
# rename + dir fsync, and strict 0600 file permissions. Marker is a wake signal ONLY
# (`proves_cleanup_done: false`). Pure offline; zero network I/O.
write_operator_done_marker_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"

    MEGA_RUN_DIR="$run_dir" python3 -c '
import datetime, json, os, re, secrets, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
run_dir = os.environ.get("MEGA_RUN_DIR", "")

def fail(reason):
    print("null")
    print(f"guard_stage=operator_done_marker_write guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

raw_stdin = sys.stdin.read().strip()
env = {}
if raw_stdin:
    try:
        env = json.loads(raw_stdin)
    except Exception:
        fail("invalid_envelope_json")
    if not isinstance(env, dict):
        fail("invalid_envelope_type")

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

manifest_path = os.path.join(run_dir, "manifest.json")
if os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
    fail("manifest_missing")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("manifest_corrupt")
m_uuid = manifest.get("run_uuid") if isinstance(manifest, dict) else None
if not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid):
    fail("manifest_invalid_uuid")

# AC-1: Unique path strictly $OX_LIVE_RUN_DIR/operator-done.json.
marker_path = os.path.join(run_dir, "operator-done.json")
override = env.get("target_path_override")
if override is not None:
    if not isinstance(override, str) or os.path.abspath(override) != marker_path:
        fail("marker_path_not_canonical")
if os.path.islink(marker_path):
    fail("marker_symlink_forbidden")

# AC-2: schema_version fixed to integer 1.
sv = env.get("schema_version", 1)
if type(sv) is not int or sv != 1:
    fail("invalid_schema_version")

# AC-3: run_uuid must match manifest UUID.
req_uuid = env.get("run_uuid", m_uuid)
if not isinstance(req_uuid, str) or req_uuid != m_uuid:
    fail("run_uuid_mismatch")

signaled_at = env.get("signaled_at")
if signaled_at is None:
    signaled_at = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
elif not isinstance(signaled_at, str) or not RFC3339_UTC_RE.match(signaled_at):
    fail("invalid_signaled_at")

doc = {
    "schema_version": 1,
    "kind": "OperatorDoneWakeSignal",
    "run_uuid": m_uuid,
    "signaled_at": signaled_at,
}
payload_bytes = (json.dumps(doc, sort_keys=True) + "\n").encode("utf-8")

# AC-7 & AC-8: Same-dir temp file + mode 0600 + file fsync + atomic rename + dir fsync.
tmp_path = os.path.join(run_dir, f".operator-done.tmp.{os.getpid()}.{secrets.token_hex(6)}")
old_umask = os.umask(0o077)
try:
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, payload_bytes)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, marker_path)
    fsync_dir(run_dir)
finally:
    os.umask(old_umask)
    if os.path.exists(tmp_path):
        try:
            os.unlink(tmp_path)
        except OSError:
            pass

print(json.dumps({
    "kind": "OperatorDoneMarkerWritten",
    "marker_path": marker_path,
    "atomic_rename": True,
    "same_dir_tmp_used": True,
    "file_mode": "0600",
    "proves_cleanup_done": False,
    "marker": doc,
}, sort_keys=True))
'
}

# OX-377 AC-1..AC-8: Strict validator for `$OX_LIVE_RUN_DIR/operator-done.json`.
# Rejects missing (AC-4), symlink/wrong-path (AC-1), non-0600 mode (AC-8),
# malformed JSON or wrong schema_version (AC-2, AC-5), and cross-UUID markers
# (AC-3, AC-6). Pure offline; wake signal only (`proves_cleanup_done: false`).
validate_operator_done_marker_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"

    MEGA_RUN_DIR="$run_dir" python3 -c '
import json, os, re, stat, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|\+00:00)$")
EXPECTED_KEYS = {"schema_version", "kind", "run_uuid", "signaled_at"}
run_dir = os.environ.get("MEGA_RUN_DIR", "")

def fail(reason):
    print(json.dumps({
        "kind": "OperatorDoneMarkerValidation",
        "valid": False,
        "reason": reason,
        "proves_cleanup_done": False,
    }, sort_keys=True))
    print(f"guard_stage=operator_done_marker_validate guard_reason={reason}", file=sys.stderr)
    sys.exit(4)

raw_stdin = sys.stdin.read().strip()
env = {}
if raw_stdin:
    try:
        env = json.loads(raw_stdin)
    except Exception:
        fail("invalid_envelope_json")
    if not isinstance(env, dict):
        fail("invalid_envelope_type")

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    fail("live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

manifest_path = os.path.join(run_dir, "manifest.json")
if os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
    fail("manifest_missing")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("manifest_corrupt")
m_uuid = manifest.get("run_uuid") if isinstance(manifest, dict) else None
if not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid):
    fail("manifest_invalid_uuid")

expected_uuid = env.get("expected_run_uuid", m_uuid)
if expected_uuid != m_uuid:
    fail("expected_uuid_manifest_mismatch")

marker_path = os.path.join(run_dir, "operator-done.json")
override = env.get("marker_path_override")
if override is not None:
    if not isinstance(override, str) or os.path.abspath(override) != marker_path:
        fail("marker_path_not_canonical")

if os.path.islink(marker_path):
    fail("marker_symlink_forbidden")
if not os.path.isfile(marker_path):
    fail("marker_missing")

st = os.lstat(marker_path)
if stat.S_IMODE(st.st_mode) != 0o600:
    fail("marker_insecure_mode")

try:
    doc = json.loads(open(marker_path, "r", encoding="utf-8").read())
except Exception:
    fail("marker_malformed_json")

if not isinstance(doc, dict) or set(doc.keys()) != EXPECTED_KEYS:
    fail("marker_malformed_schema")
if type(doc["schema_version"]) is not int or doc["schema_version"] != 1:
    fail("marker_invalid_schema_version")
if doc["kind"] != "OperatorDoneWakeSignal":
    fail("marker_invalid_kind")
if not isinstance(doc["signaled_at"], str) or not RFC3339_UTC_RE.match(doc["signaled_at"]):
    fail("marker_invalid_signaled_at")
if doc["run_uuid"] != m_uuid:
    fail("marker_cross_uuid_mismatch")

print(json.dumps({
    "kind": "OperatorDoneMarkerValidation",
    "valid": True,
    "run_uuid": m_uuid,
    "marker_path": marker_path,
    "file_mode": "0600",
    "proves_cleanup_done": False,
    "marker": doc,
}, sort_keys=True))
'
}

# OX-378 AC-1..AC-7: Operator-done marker wake and terminal proof recheck for the
# original held-open OX-210/OX-240 invocation. Validates poll_interval_seconds <= 1.0
# (AC-7), enforces OX-240 1800s deadline without ever resetting or extending it (AC-6),
# validates same-run OX-377 marker strictly as a wake signal without creating a new
# run (AC-1) and without generating any proof (AC-5), and on wake rechecks all three
# proofs (`key_absence`, `repo_absence`, `local_cleanup`) via OX-210 (AC-2..AC-4).
held_open_marker_wake_recheck_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"
    local script_path="$0"

    MEGA_RUN_DIR="$run_dir" MEGA_SCRIPT_PATH="$script_path" python3 -c '
import json, os, re, subprocess, sys, time

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_dir = os.environ.get("MEGA_RUN_DIR", "")
script_path = os.environ["MEGA_SCRIPT_PATH"]

def emit(obj, code, reason=""):
    print(json.dumps(obj, sort_keys=True))
    if reason:
        print(f"guard_stage=held_open_marker_wake guard_reason={reason}", file=sys.stderr)
    sys.exit(code)

raw_stdin = sys.stdin.read().strip()
try:
    env = json.loads(raw_stdin) if raw_stdin else {}
except Exception:
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "invalid_envelope_json"}, 4, "invalid_envelope_json")
if not isinstance(env, dict):
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "invalid_envelope_type"}, 4, "invalid_envelope_type")

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "live_run_dir_missing"}, 4, "live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

manifest_path = os.path.join(run_dir, "manifest.json")
if os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "manifest_missing"}, 4, "manifest_missing")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "manifest_corrupt"}, 4, "manifest_corrupt")

m_uuid = manifest.get("run_uuid") if isinstance(manifest, dict) else None
expected_uuid = env.get("expected_run_uuid", m_uuid)
if not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid) or expected_uuid != m_uuid:
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "run_uuid_mismatch"}, 4, "run_uuid_mismatch")

# AC-7: Marker poll interval MUST be > 0 and <= 1.0 seconds.
poll_interval = env.get("poll_interval_seconds", 0.25)
if (
    isinstance(poll_interval, bool)
    or not isinstance(poll_interval, (int, float))
    or float(poll_interval) <= 0.0
    or float(poll_interval) > 1.0
):
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "invalid_poll_interval", "poll_interval_seconds": poll_interval}, 4, "invalid_poll_interval")
poll_interval = float(poll_interval)

max_polls = env.get("max_polls", 1)
if type(max_polls) is not int or max_polls < 1 or max_polls > 20:
    emit({"kind": "HeldOpenMarkerWakeResult", "status": "fail_closed", "reason": "invalid_max_polls"}, 4, "invalid_max_polls")

sub_env = dict(os.environ)
sub_env["OX_LIVE_RUN_DIR"] = run_dir
deadline_path = os.path.join(run_dir, "held-open-deadline.json")

def read_persisted_deadline_at():
    if os.path.isfile(deadline_path):
        try:
            d = json.loads(open(deadline_path, "r", encoding="utf-8").read())
            if isinstance(d, dict):
                return d.get("deadline_at")
        except Exception:
            return None
    return None

before_deadline_at = read_persisted_deadline_at()

def check_ox240_deadline():
    req = {
        "manifest_path": manifest_path,
        "run_uuid": m_uuid,
        "max_held_open_seconds": 1800,
    }
    for k in ("now_utc", "monotonic_start_seconds", "monotonic_now_seconds", "process_restarted"):
        if k in env:
            req[k] = env[k]
    r = subprocess.run(
        [script_path, "--held-open-deadline-gate"],
        input=json.dumps(req),
        text=True,
        capture_output=True,
        env=sub_env,
    )
    parsed = None
    try:
        parsed = json.loads(r.stdout)
    except Exception:
        parsed = {"raw": r.stdout.strip()}
    return r.returncode, parsed

# AC-6: Check OX-240 deadline BEFORE waking; marker can NEVER extend or reset deadline.
dl_rc, dl_res = check_ox240_deadline()
recorded_deadline_at = read_persisted_deadline_at()
if before_deadline_at is not None and recorded_deadline_at != before_deadline_at:
    emit({
        "kind": "HeldOpenMarkerWakeResult",
        "status": "fail_closed",
        "reason": "deadline_mutated",
        "run_uuid": m_uuid,
        "new_run_created": False,
        "deadline_extended": True,
    }, 4, "deadline_mutated")

if dl_rc != 0:
    emit({
        "kind": "HeldOpenMarkerWakeResult",
        "status": "timed_out",
        "terminal_result": "TIMEOUT",
        "run_uuid": m_uuid,
        "same_invocation_woken": False,
        "new_run_created": False,
        "deadline_at": recorded_deadline_at,
        "deadline_extended": False,
        "poll_interval_seconds": poll_interval,
        "rechecked_proofs": [],
        "marker_generated_proofs": [],
        "deadline_gate_result": dl_res,
    }, 4, "held_open_deadline_expired")

# Poll for valid same-run OX-377 marker at interval <= 1.0s.
woken = False
marker_val = None
polls_executed = 0
for idx in range(max_polls):
    polls_executed += 1
    vm = subprocess.run(
        [script_path, "--validate-operator-done-marker"],
        input=json.dumps({"expected_run_uuid": m_uuid}),
        text=True,
        capture_output=True,
        env=sub_env,
    )
    if vm.returncode == 0:
        woken = True
        marker_val = json.loads(vm.stdout)
        break
    if idx + 1 < max_polls:
        time.sleep(poll_interval)
        dl_rc2, dl_res2 = check_ox240_deadline()
        if dl_rc2 != 0:
            emit({
                "kind": "HeldOpenMarkerWakeResult",
                "status": "timed_out",
                "terminal_result": "TIMEOUT",
                "run_uuid": m_uuid,
                "same_invocation_woken": False,
                "new_run_created": False,
                "deadline_at": read_persisted_deadline_at(),
                "deadline_extended": False,
                "poll_interval_seconds": poll_interval,
                "polls_executed": polls_executed,
                "rechecked_proofs": [],
                "marker_generated_proofs": [],
                "deadline_gate_result": dl_res2,
            }, 4, "held_open_deadline_expired")

if not woken:
    emit({
        "kind": "HeldOpenMarkerWakeResult",
        "status": "hold_open",
        "run_uuid": m_uuid,
        "same_invocation_woken": False,
        "new_run_created": False,
        "deadline_at": read_persisted_deadline_at(),
        "deadline_extended": False,
        "poll_interval_seconds": poll_interval,
        "polls_executed": polls_executed,
        "rechecked_proofs": [],
        "marker_generated_proofs": [],
    }, 3, "awaiting_valid_operator_done_marker")

# AC-1..AC-5: Valid same-run marker wakes original invocation ONLY (no new run, no proof generated)
# and rechecks all three proofs via OX-210.
def load_proof(key_name, filename):
    if key_name in env:
        return env[key_name]
    p = os.path.join(run_dir, filename)
    if os.path.isfile(p) and not os.path.islink(p):
        try:
            return json.loads(open(p, "r", encoding="utf-8").read())
        except Exception:
            return None
    return None

key_ev = load_proof("key_cleanup_evidence", "key-absence-proof.json")
repo_ev = load_proof("repo_cleanup_evidence", "repo-absence-proof.json")
local_ev = load_proof("local_cleanup_proof", "local-cleanup-proof.json")
push_out = env.get("original_push_outcome", {"status": "pass"})

rechecked_proofs = ["key_absence", "repo_absence", "local_cleanup"]

tg = subprocess.run(
    [script_path, "--evaluate-same-case-terminal-gate"],
    input=json.dumps({
        "expected_run_uuid": m_uuid,
        "operator_done_marker": marker_val,
        "key_cleanup_evidence": key_ev,
        "repo_cleanup_evidence": repo_ev,
        "local_cleanup_proof": local_ev,
        "original_push_outcome": push_out,
    }),
    text=True,
    capture_output=True,
    env=sub_env,
)
tg_json = json.loads(tg.stdout)
after_deadline_at = read_persisted_deadline_at()
deadline_extended = (after_deadline_at != recorded_deadline_at)

base_out = {
    "kind": "HeldOpenMarkerWakeResult",
    "run_uuid": m_uuid,
    "same_invocation_woken": True,
    "new_run_created": False,
    "rechecked_proofs": rechecked_proofs,
    "marker_generated_proofs": [],
    "deadline_at": after_deadline_at,
    "deadline_extended": deadline_extended,
    "poll_interval_seconds": poll_interval,
    "polls_executed": polls_executed,
    "terminal_gate_decision": tg_json,
}

if deadline_extended:
    base_out["status"] = "fail_closed"
    emit(base_out, 4, "deadline_extended_forbidden")

if tg.returncode == 0:
    base_out["status"] = "terminal_pass_candidate"
    emit(base_out, 0)
elif tg.returncode == 5:
    base_out["status"] = "terminal_fail"
    emit(base_out, 5, "preserved_original_fail")
else:
    base_out["status"] = "hold_open"
    base_out["missing_proofs"] = tg_json.get("missing_proofs", [])
    emit(base_out, 3, "recheck_incomplete_hold_open")
'
}

# OX-238 AC-1..AC-8: Live REST/SSH worker dispatch for `--worker-first-push` and
# `--worker-two-push`. Strictly gated by OX-21 explicit opt-in and OX-375 durable
# same-UUID `operator-preflight-accepted.json` receipt (AC-1). Uses PAT ONLY for
# necessary REST provisioning (repo create + deploy key register, zero DELETE
# paths; AC-5, AC-8) and ephemeral mode-0600 deploy private key ONLY for SSH
# receive-pack transport (PAT stripped from SSH env; AC-6). For `--worker-two-push`,
# runs push 1 & push 2 in the same invocation, UUID, and repo, gating push 2 on
# OX-213 `VerifiedFirstPushReceipt` -> OX-125 `IncrementalPushPreSendPermit` ->
# OX-382 `VerifiedSecondPushReceipt` (AC-2, AC-3). Emits mode-0600 sanitized
# `$OX_LIVE_RUN_DIR/live-proof.json` with zero secrets in output/proof (AC-7).
run_live_worker_dispatch() {
    local mode="$1"
    local max_held_open_seconds="${2:-1800}"
    local run_dir="${OX_LIVE_RUN_DIR:-}"
    local script_path="$0"
    local api_base="${MEGA_TEST_GITHUB_API_BASE:-https://api.github.com}"
    local ssh_host="${MEGA_TEST_GITHUB_SSH_HOST:-github.com:22}"

    # AC-1: Verify durable OX-375 accepted receipt BEFORE any REST or SSH traffic.
    if [[ -z "$run_dir" ]] || [[ ! -d "$run_dir" ]] || [[ ! -f "${run_dir}/operator-preflight-accepted.json" ]]; then
        emit_guard "dispatch" "missing_or_invalid_ox375_accepted_receipt" "mode=${mode}"
        return 3
    fi
    if ! printf '{}' | OX_LIVE_RUN_DIR="$run_dir" "$script_path" --verify-operator-preflight-accepted-receipt >/dev/null 2>&1; then
        emit_guard "dispatch" "missing_or_invalid_ox375_accepted_receipt" "mode=${mode}"
        return 3
    fi

    MEGA_DISPATCH_MODE="$mode" \
    MEGA_MAX_HELD_OPEN="$max_held_open_seconds" \
    MEGA_RUN_DIR="$run_dir" \
    MEGA_SCRIPT_PATH="$script_path" \
    MEGA_API_BASE="$api_base" \
    MEGA_SSH_HOST="$ssh_host" \
    MEGA_NS="$VALIDATED_NAMESPACE" \
    MEGA_NS_KIND="$VALIDATED_NAMESPACE_KIND" \
    MEGA_CREATE_PATH="$VALIDATED_CREATE_PATH" \
    python3 -c '
import base64, hashlib, json, os, re, secrets, socket, stat, subprocess, sys, tempfile, urllib.error, urllib.parse, urllib.request

ZERO_OID = "0" * 40
mode = os.environ["MEGA_DISPATCH_MODE"]
max_held_open = int(os.environ.get("MEGA_MAX_HELD_OPEN", "1800"))
run_dir = os.path.abspath(os.environ["MEGA_RUN_DIR"])
script_path = os.environ["MEGA_SCRIPT_PATH"]
api_base = os.environ["MEGA_API_BASE"].rstrip("/")
ssh_host = os.environ["MEGA_SSH_HOST"]
ns_kind = os.environ["MEGA_NS_KIND"]
create_path = os.environ["MEGA_CREATE_PATH"]
pat = os.environ.get("MEGA_TEST_GITHUB_TOKEN", "")

def fail(reason, code=4, extra=None):
    out = {
        "kind": "LiveWorkerDispatchResult",
        "status": "blocked",
        "reason": reason,
        "mode": mode,
        "runner_delete_sent": 0,
    }
    if isinstance(extra, dict):
        out.update(extra)
    print(json.dumps(out, sort_keys=True))
    print(f"guard_stage=dispatch guard_reason={reason}", file=sys.stderr)
    sys.exit(code)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def write_atomic_0600(dst_path, data_bytes):
    parent = os.path.dirname(os.path.abspath(dst_path))
    tmp_path = os.path.join(parent, f".live.tmp.{os.getpid()}.{secrets.token_hex(6)}")
    old_umask = os.umask(0o077)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, dst_path)
        fsync_dir(parent)
    finally:
        os.umask(old_umask)
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

manifest_path = os.path.join(run_dir, "manifest.json")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    fail("manifest_corrupt", 3)

run_uuid = manifest["run_uuid"]
owner = manifest["canonical_owner"]
repo_name = manifest["repo_name"]
if manifest.get("namespace_kind") != ns_kind or repo_name != f"mega2-gs-live-{run_uuid}":
    fail("manifest_identity_mismatch", 3)

# Re-verify OX-375 accepted receipt inside same process boundary.
sub_env = dict(os.environ)
sub_env["OX_LIVE_RUN_DIR"] = run_dir
ver375 = subprocess.run(
    [script_path, "--verify-operator-preflight-accepted-receipt"],
    input=json.dumps({"expected_run_uuid": run_uuid}),
    text=True,
    capture_output=True,
    env=sub_env,
)
if ver375.returncode != 0:
    fail("missing_or_invalid_ox375_accepted_receipt", 3)

def persist_manifest():
    write_atomic_0600(manifest_path, (json.dumps(manifest, sort_keys=True) + "\n").encode("utf-8"))

# AC-5 & AC-8: REST client uses PAT ONLY; supports ONLY POST (zero DELETE capability).
def rest_post_json(path, payload):
    url = f"{api_base}{path}"
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {pat}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "mega2-github-sync-live",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        return exc.code, {}
    except Exception:
        return 0, {}

# Step 1: Provision private empty repo (OX-99 write-ahead unknown_after_request; no retry).
if manifest.get("repo_id_state") == "unknown_after_request":
    fail("repo_unknown_no_retry", 4)

if manifest.get("repo_id_state") != "confirmed_201":
    manifest["repo_id_state"] = "unknown_after_request"
    persist_manifest()
    r_status, r_body = rest_post_json(create_path, {
        "name": repo_name,
        "private": True,
        "auto_init": False,
    })
    if r_status != 201 or not isinstance(r_body, dict):
        fail("repo_create_non_201", 4, {"http_status": r_status})
    r_id = r_body.get("id")
    r_node = r_body.get("node_id")
    r_owner = (r_body.get("owner") or {}).get("login") if isinstance(r_body.get("owner"), dict) else None
    if (
        type(r_id) is not int or r_id <= 0
        or not isinstance(r_node, str) or not r_node.strip()
        or r_owner != owner
        or r_body.get("name") != repo_name
        or r_body.get("private") is not True
    ):
        fail("repo_create_identity_mismatch", 4)
    manifest["repo_id_state"] = "confirmed_201"
    manifest["repo_id"] = r_id
    manifest["repo_node_id"] = r_node
    persist_manifest()

repo_id = manifest["repo_id"]
repo_node_id = manifest["repo_node_id"]

# Step 2: Generate ephemeral mode-0600 Ed25519 deploy keypair and register writable deploy key via PAT REST.
priv_key = os.path.join(run_dir, "id_ed25519")
pub_key = os.path.join(run_dir, "id_ed25519.pub")
if not os.path.isfile(priv_key) or not os.path.isfile(pub_key):
    old_umask = os.umask(0o077)
    try:
        kg = subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-q", "-C", f"mega2-gs-live-{run_uuid}", "-f", priv_key],
            capture_output=True,
            text=True,
        )
        if kg.returncode != 0:
            fail("deploy_key_generation_failed", 4)
        os.chmod(priv_key, 0o600)
        os.chmod(pub_key, 0o600)
    finally:
        os.umask(old_umask)

if stat.S_IMODE(os.lstat(priv_key).st_mode) != 0o600:
    fail("deploy_private_key_insecure_mode", 4)

pub_text = open(pub_key, "r", encoding="utf-8").read().strip()
pub_parts = pub_text.split()
if len(pub_parts) < 2:
    fail("deploy_public_key_invalid", 4)
pub_fp = "SHA256:" + base64.b64encode(hashlib.sha256(base64.b64decode(pub_parts[1])).digest()).decode("ascii").rstrip("=")

if manifest.get("key_id_state") == "unknown_after_request":
    fail("key_unknown_no_retry", 4)

if manifest.get("key_id_state") != "confirmed_201":
    manifest["key_id_state"] = "unknown_after_request"
    persist_manifest()
    k_status, k_body = rest_post_json(f"/repos/{owner}/{repo_name}/keys", {
        "title": f"mega2-gs-live-{run_uuid}",
        "key": pub_text,
        "read_only": False,
    })
    if k_status != 201 or not isinstance(k_body, dict):
        fail("deploy_key_register_non_201", 4, {"http_status": k_status})
    k_id = k_body.get("id")
    if type(k_id) is not int or k_id <= 0 or k_body.get("read_only") is not False:
        fail("deploy_key_register_invalid_payload", 4)
    manifest["key_id_state"] = "confirmed_201"
    manifest["key_id"] = k_id
    manifest["deploy_key_public_fingerprint"] = pub_fp
    persist_manifest()

key_id = manifest["key_id"]

# AC-6: SSH transport uses deploy private key ONLY and strips PAT from SSH environment.
ssh_env = {k: v for k, v in os.environ.items() if k != "MEGA_TEST_GITHUB_TOKEN"}
is_loopback_ssh = ssh_host.startswith("127.0.0.1:") or ssh_host.startswith("localhost:") or ssh_host.startswith("[::1]:")

binding_id = f"live-{run_uuid}"
oid_1 = hashlib.sha1(f"ox238-commit-1-{run_uuid}".encode("utf-8")).hexdigest()
oid_2 = hashlib.sha1(f"ox238-commit-2-{run_uuid}".encode("utf-8")).hexdigest()

def ssh_push_loopback(push_seq, old_oid, new_oid, have_list):
    host, port_s = ssh_host.rsplit(":", 1)
    host = host.strip("[]")
    port = int(port_s)
    req_frame = {
        "kind": "LoopbackSshReceivePack",
        "push_seq": push_seq,
        "run_uuid": run_uuid,
        "repo": f"{owner}/{repo_name}.git",
        "auth_kind": "deploy_private_key_only",
        "deploy_key_fingerprint": pub_fp,
        "pat_present": False,
        "old_oid": old_oid,
        "new_oid": new_oid,
        "ref_name": "refs/heads/main",
        "have": have_list,
    }
    with socket.create_connection((host, port), timeout=10) as sock:
        sock.sendall((json.dumps(req_frame, sort_keys=True) + "\n").encode("utf-8"))
        sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            buf = sock.recv(4096)
            if not buf:
                break
            chunks.append(buf)
    resp = json.loads(b"".join(chunks).decode("utf-8"))
    return resp

def ssh_push_real_github(work_repo, push_seq):
    known_hosts = os.environ.get("MEGA_TEST_GITHUB_KNOWN_HOSTS", "")
    if not known_hosts or not os.path.isfile(known_hosts):
        fail("missing_pinned_known_hosts", 4)
    ssh_cmd = f"ssh -i {priv_key} -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={known_hosts}"
    env_git = dict(ssh_env)
    env_git["GIT_SSH_COMMAND"] = ssh_cmd
    env_git["GIT_AUTHOR_NAME"] = "mega2-live-bot"
    env_git["GIT_AUTHOR_EMAIL"] = "mega2-live-bot@localhost"
    env_git["GIT_COMMITTER_NAME"] = "mega2-live-bot"
    env_git["GIT_COMMITTER_EMAIL"] = "mega2-live-bot@localhost"
    if push_seq == 1:
        subprocess.run(["git", "init", "-b", "main", work_repo], check=True, capture_output=True, env=env_git)
        with open(os.path.join(work_repo, "README.md"), "w", encoding="utf-8") as fh:
            fh.write(f"mega2-gs-live-{run_uuid} push 1\n")
        subprocess.run(["git", "-C", work_repo, "add", "README.md"], check=True, capture_output=True, env=env_git)
        subprocess.run(["git", "-C", work_repo, "commit", "-m", "live first push"], check=True, capture_output=True, env=env_git)
    else:
        with open(os.path.join(work_repo, "INCREMENTAL.md"), "w", encoding="utf-8") as fh:
            fh.write(f"mega2-gs-live-{run_uuid} push 2\n")
        subprocess.run(["git", "-C", work_repo, "add", "INCREMENTAL.md"], check=True, capture_output=True, env=env_git)
        subprocess.run(["git", "-C", work_repo, "commit", "-m", "live second push"], check=True, capture_output=True, env=env_git)
    head_oid = subprocess.run(["git", "-C", work_repo, "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=env_git).stdout.strip()
    remote_url = f"git@github.com:{owner}/{repo_name}.git"
    push_r = subprocess.run(["git", "-C", work_repo, "push", remote_url, "HEAD:refs/heads/main"], capture_output=True, text=True, env=env_git)
    return {
        "oid": head_oid,
        "receive_pack_exit_code": push_r.returncode,
        "gs15_report": {
            "unpack_status": "ok" if push_r.returncode == 0 else "ng",
            "ref_results": [{"ref_name": "refs/heads/main", "status": "ok" if push_r.returncode == 0 else "ng", "reported_oid": head_oid}],
        },
    }

work_repo = os.path.join(run_dir, "git-work")
if is_loopback_ssh:
    p1 = ssh_push_loopback(1, ZERO_OID, oid_1, [])
    transport_kind = "mock"
else:
    p1 = ssh_push_real_github(work_repo, 1)
    oid_1 = p1["oid"]
    transport_kind = "real_ssh"

# Build OX-213 VerifiedFirstPushReceipt.
r213 = subprocess.run(
    [script_path, "--build-first-push-receipt"],
    input=json.dumps({
        "expected_run_uuid": run_uuid,
        "transport_kind": transport_kind,
        "receive_pack_exit_code": p1.get("receive_pack_exit_code", 1),
        "gs15_report": p1.get("gs15_report"),
        "dispatch_result": {
            "kind": "FirstPushDispatchResult",
            "run_uuid": run_uuid,
            "binding_id": binding_id,
            "candidate_oid_1": oid_1,
            "entrypoint": "ReceivePack::write_pack",
            "ref_update_precedes_pack": True,
        },
    }),
    text=True,
    capture_output=True,
    env=sub_env,
)
if r213.returncode != 0:
    fail("first_push_receipt_rejected", 4)
first_receipt = json.loads(r213.stdout)

first_push_proof = {
    "kind": "FirstPushProof",
    "run_uuid": run_uuid,
    "binding_id": binding_id,
    "oid_1": first_receipt["oid_1"],
    "unpack": first_receipt["unpack"],
    "ref_name": first_receipt["ref_name"],
    "ref_status": first_receipt["ref_status"],
    "receive_pack_exit_code": first_receipt["receive_pack_exit_code"],
    "source_receipt_kind": first_receipt["kind"],
}

second_push_proof = None
inc_permit = None
if mode == "--worker-two-push":
    # AC-3: Second push is strictly gated on same-run OX-125 permit consuming VerifiedFirstPushReceipt.
    r125 = subprocess.run(
        [script_path, "--guard-incremental-pre-send"],
        input=json.dumps({
            "expected_run_uuid": run_uuid,
            "binding_id": binding_id,
            "first_push_receipt": first_receipt,
            "candidate_oid_2": oid_2,
            "outbox_row": {
                "id": 2,
                "binding_id": binding_id,
                "new_oid": oid_2,
                "status": "pending",
            },
            "have": [first_receipt["oid_1"]],
        }),
        text=True,
        capture_output=True,
        env=sub_env,
    )
    if r125.returncode != 0:
        fail("ox125_incremental_permit_rejected", 4)
    inc_permit = json.loads(r125.stdout)

    if is_loopback_ssh:
        p2 = ssh_push_loopback(2, first_receipt["oid_1"], oid_2, [first_receipt["oid_1"]])
    else:
        p2 = ssh_push_real_github(work_repo, 2)
        oid_2 = p2["oid"]
        inc_permit["candidate_oid_2"] = oid_2

    # Build OX-382 VerifiedSecondPushReceipt.
    r382 = subprocess.run(
        [script_path, "--build-second-push-receipt"],
        input=json.dumps({
            "manifest": manifest,
            "repo_identity": {
                "canonical_owner": owner,
                "repo_name": repo_name,
                "repo_id": repo_id,
                "repo_node_id": repo_node_id,
            },
            "permit": inc_permit,
            "transport_kind": transport_kind,
            "receive_pack_exit_code": p2.get("receive_pack_exit_code", 1),
            "gs15_report": p2.get("gs15_report"),
        }),
        text=True,
        capture_output=True,
        env=sub_env,
    )
    if r382.returncode != 0:
        fail("second_push_receipt_rejected", 4)
    second_receipt = json.loads(r382.stdout)
    second_push_proof = {
        "kind": "SecondPushProof",
        "source_receipt_kind": second_receipt["kind"],
        "run_uuid": run_uuid,
        "binding_id": binding_id,
        "oid_1": second_receipt["oid_1"],
        "oid_2": second_receipt["oid_2"],
        "have": second_receipt["have"],
        "unpack": second_receipt["unpack"],
        "ref_name": second_receipt["ref_name"],
        "ref_status": second_receipt["ref_status"],
        "receive_pack_exit_code": second_receipt["receive_pack_exit_code"],
    }

proof_doc = {
    "schema_version": 1,
    "kind": "LiveTwoPushProof" if mode == "--worker-two-push" else "LiveFirstPushProof",
    "mode": mode,
    "run_uuid": run_uuid,
    "canonical_owner": owner,
    "repo_name": repo_name,
    "repo_id": repo_id,
    "repo_node_id": repo_node_id,
    "key_id": key_id,
    "repo_identity": {
        "canonical_owner": owner,
        "repo_name": repo_name,
        "repo_id": repo_id,
        "repo_node_id": repo_node_id,
    },
    "rest_auth_kind": "pat_rest_only",
    "ssh_auth_kind": "deploy_private_key_only",
    "runner_delete_sent": 0,
    "state": "AwaitingHumanCleanup",
    "max_held_open_seconds": max_held_open,
    "first_push_proof": first_push_proof,
}
if inc_permit is not None:
    proof_doc["incremental_permit"] = inc_permit
if second_push_proof is not None:
    proof_doc["second_push_proof"] = second_push_proof

proof_bytes = (json.dumps(proof_doc, sort_keys=True, indent=2) + "\n").encode("utf-8")
if (pat and len(pat) >= 8 and pat.encode("utf-8") in proof_bytes) or b"BEGIN OPENSSH PRIVATE KEY" in proof_bytes or b"Authorization:" in proof_bytes:
    fail("secret_leak_prevented", 4)

proof_path = os.path.join(run_dir, "live-proof.json")
write_atomic_0600(proof_path, proof_bytes)

ver_ev = subprocess.run(
    [script_path, "--verify-evidence", proof_path],
    text=True,
    capture_output=True,
    env=sub_env,
)
if ver_ev.returncode != 0:
    fail("proof_self_verification_failed", 4)

print(json.dumps({
    "kind": "LiveWorkerDispatchResult",
    "status": "awaiting_human_cleanup",
    "mode": mode,
    "run_uuid": run_uuid,
    "repo_owner": owner,
    "repo_name": repo_name,
    "repo_id": repo_id,
    "repo_node_id": repo_node_id,
    "key_id": key_id,
    "proof_path": proof_path,
    "rest_auth_kind": "pat_rest_only",
    "ssh_auth_kind": "deploy_private_key_only",
    "runner_delete_sent": 0,
    "first_push_oid": first_push_proof["oid_1"],
    "second_push_oid": second_push_proof["oid_2"] if second_push_proof else None,
}, sort_keys=True))
'
}

# OX-379 AC-1..AC-8: Sole safe terminal exit gate for live invocations. Routes
# every controlled terminal outcome through OX-376 `--write-evidence-archive`
# exactly once before exit (AC-1). ONLY same-UUID OX-210 TerminalPassProofCandidate
# classifies `PASS` (AC-2), ONLY verified durable OX-376 bundle/index permits
# `exit 0` (AC-3), FAIL bundles explicitly list missing proofs and never PASS (AC-4),
# BLOCKED/TIMEOUT preserve status and never PASS (AC-5), source run dir is never
# removed before verified archive index (AC-6), hard crashes preserve source run
# dir (AC-7), and crash-recovered old UUIDs can never be replayed or promoted to
# PASS (AC-8). Pure offline; zero network I/O.
terminal_archive_exit_gate_from_stdin() {
    local run_dir="${OX_LIVE_RUN_DIR:-}"
    local archive_root="${OX_LIVE_ARCHIVE_ROOT:-plan-20260920.md（本文件）§已删除工件}"
    local script_path="$0"

    MEGA_RUN_DIR="$run_dir" MEGA_ARCHIVE_ROOT="$archive_root" MEGA_SCRIPT_PATH="$script_path" python3 -c '
import json, os, re, secrets, subprocess, sys

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
run_dir = os.environ.get("MEGA_RUN_DIR", "")
archive_root = os.environ.get("MEGA_ARCHIVE_ROOT", "")
script_path = os.environ["MEGA_SCRIPT_PATH"]

def emit(obj, code, reason=""):
    print(json.dumps(obj, sort_keys=True))
    if reason:
        print(f"guard_stage=terminal_archive_exit_gate guard_reason={reason}", file=sys.stderr)
    sys.exit(code)

def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

def write_atomic_0600(dst_path, data_bytes):
    parent = os.path.dirname(os.path.abspath(dst_path))
    tmp_path = os.path.join(parent, f".exitgate.tmp.{os.getpid()}.{secrets.token_hex(6)}")
    old_umask = os.umask(0o077)
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.fchmod(fd, 0o600)
            os.write(fd, data_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, dst_path)
        fsync_dir(parent)
    finally:
        os.umask(old_umask)
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

raw_stdin = sys.stdin.read().strip()
try:
    env = json.loads(raw_stdin) if raw_stdin else {}
except Exception:
    emit({"kind": "TerminalArchiveExitResult", "terminal_result": "FAIL", "archive_verified": False, "archive_invocations": 0}, 4, "invalid_envelope_json")
if not isinstance(env, dict):
    emit({"kind": "TerminalArchiveExitResult", "terminal_result": "FAIL", "archive_verified": False, "archive_invocations": 0}, 4, "invalid_envelope_type")

if not run_dir or os.path.islink(run_dir) or not os.path.isdir(run_dir):
    emit({"kind": "TerminalArchiveExitResult", "terminal_result": "FAIL", "archive_verified": False, "archive_invocations": 0}, 4, "live_run_dir_missing")
run_dir = os.path.abspath(run_dir)

manifest_path = os.path.join(run_dir, "manifest.json")
if os.path.islink(manifest_path) or not os.path.isfile(manifest_path):
    emit({"kind": "TerminalArchiveExitResult", "terminal_result": "FAIL", "archive_verified": False, "archive_invocations": 0, "run_dir_preserved": True}, 4, "manifest_missing")
try:
    manifest = json.loads(open(manifest_path, "r", encoding="utf-8").read())
except Exception:
    emit({"kind": "TerminalArchiveExitResult", "terminal_result": "FAIL", "archive_verified": False, "archive_invocations": 0, "run_dir_preserved": True}, 4, "manifest_corrupt")

m_uuid = manifest.get("run_uuid") if isinstance(manifest, dict) else None
expected_uuid = env.get("expected_run_uuid", m_uuid)
if not isinstance(m_uuid, str) or not UUID_RE.match(m_uuid) or expected_uuid != m_uuid:
    emit({"kind": "TerminalArchiveExitResult", "terminal_result": "FAIL", "archive_verified": False, "archive_invocations": 0, "run_dir_preserved": True}, 4, "run_uuid_mismatch")

crash_marker_path = os.path.join(run_dir, "hard-crash-marker.json")
exit_state_path = os.path.join(run_dir, "terminal-exit-state.json")

# AC-7: Uncontrollable hard crash preserves source run directory intact as same-UUID recovery input.
if env.get("simulate_hard_crash") is True:
    write_atomic_0600(
        crash_marker_path,
        (json.dumps({
            "schema_version": 1,
            "run_uuid": m_uuid,
            "status": "hard_crashed",
            "replay_as_pass_forbidden": True,
        }, sort_keys=True) + "\n").encode("utf-8"),
    )
    emit({
        "kind": "TerminalArchiveExitResult",
        "run_uuid": m_uuid,
        "terminal_result": "BLOCKED",
        "hard_crashed": True,
        "archive_invocations": 0,
        "archive_verified": False,
        "run_dir_preserved": os.path.isdir(run_dir),
    }, 99, "simulated_hard_crash")

# AC-8: Detect prior hard crash or prior non-PASS terminal state on old UUID.
prior_crash = bool(env.get("crash_recovery", False)) or os.path.isfile(crash_marker_path)
prior_non_pass = False
if os.path.isfile(exit_state_path):
    try:
        prev = json.loads(open(exit_state_path, "r", encoding="utf-8").read())
        if isinstance(prev, dict) and prev.get("terminal_result") != "PASS":
            prior_non_pass = True
    except Exception:
        prior_non_pass = True

# AC-2: Validate same-UUID OX-210 TerminalPassProofCandidate.
tg = env.get("terminal_gate_decision")
cand = tg.get("terminal_pass_proof_candidate") if isinstance(tg, dict) else None
ox210_pass_valid = (
    isinstance(tg, dict)
    and tg.get("decision") == "terminal_pass_candidate"
    and isinstance(cand, dict)
    and cand.get("kind") == "TerminalPassProofCandidate"
    and cand.get("run_uuid") == m_uuid
    and cand.get("key_cleanup_verified") is True
    and cand.get("repo_cleanup_verified") is True
    and cand.get("local_cleanup_verified") is True
    and cand.get("original_push_status") == "pass"
)

req_outcome = env.get("requested_outcome", "FAIL")
missing_proofs = []
if isinstance(env.get("missing_proofs"), list):
    missing_proofs.extend([x for x in env["missing_proofs"] if isinstance(x, str) and x.strip()])
if isinstance(tg, dict) and isinstance(tg.get("missing_proofs"), list):
    missing_proofs.extend([x for x in tg["missing_proofs"] if isinstance(x, str) and x.strip()])

if prior_crash or prior_non_pass:
    # AC-8: Old UUID after crash recovery or prior failure can NEVER be replayed or promoted to PASS.
    terminal_result = "BLOCKED" if req_outcome == "BLOCKED" else "FAIL"
    missing_proofs.append("crash_recovery_old_uuid_cannot_pass")
elif req_outcome == "BLOCKED":
    # AC-5: Preserve BLOCKED status; never PASS.
    terminal_result = "BLOCKED"
elif req_outcome == "TIMEOUT":
    # AC-5: Preserve TIMEOUT status; never PASS.
    terminal_result = "TIMEOUT"
elif req_outcome == "FAIL":
    # AC-4: FAIL explicitly records missing proofs; never PASS.
    terminal_result = "FAIL"
    if not missing_proofs:
        fr = env.get("failure_reason")
        missing_proofs.append(fr if isinstance(fr, str) and fr.strip() else "missing_terminal_pass_proof")
elif req_outcome == "PASS":
    if ox210_pass_valid:
        terminal_result = "PASS"
    else:
        # AC-2 & AC-4: Missing or cross-UUID OX-210 proof cannot classify PASS -> downgrade to FAIL with explicit missing proof.
        terminal_result = "FAIL"
        if not missing_proofs:
            missing_proofs.append("ox210_terminal_pass_proof_candidate")
else:
    terminal_result = "FAIL"
    missing_proofs.append("invalid_requested_outcome")

missing_proofs = sorted(set(missing_proofs))

# AC-1: Invoke OX-376 archiver EXACTLY ONCE for this controlled terminal outcome.
archive_payload = {
    "terminal_result": terminal_result,
    "missing_proofs": missing_proofs,
}
if isinstance(env.get("fault_tamper_file"), str) and env["fault_tamper_file"]:
    archive_payload["fault_tamper_file"] = env["fault_tamper_file"]

sub_env = dict(os.environ)
sub_env["OX_LIVE_RUN_DIR"] = run_dir
sub_env["OX_LIVE_ARCHIVE_ROOT"] = archive_root

arc = subprocess.run(
    [script_path, "--write-evidence-archive"],
    input=json.dumps(archive_payload),
    text=True,
    capture_output=True,
    env=sub_env,
)
archive_invocations = 1
archive_verified = False
bundle_dir = None
archive_res = None
if arc.returncode == 0:
    try:
        archive_res = json.loads(arc.stdout)
    except Exception:
        archive_res = None
    if isinstance(archive_res, dict) and archive_res.get("verified") is True:
        bundle_dir = archive_res.get("bundle_dir")
        if isinstance(bundle_dir, str) and os.path.isdir(bundle_dir):
            ver = subprocess.run(
                [script_path, "--verify-archive", bundle_dir],
                text=True,
                capture_output=True,
                env=sub_env,
            )
            archive_verified = (ver.returncode == 0)

# AC-6: Source run directory is strictly preserved before and across archive verification failure.
run_dir_preserved = os.path.isdir(run_dir) and os.path.isfile(manifest_path)

# Persist terminal exit state (0600) so non-PASS runs cannot be replayed later as PASS.
write_atomic_0600(
    exit_state_path,
    (json.dumps({
        "schema_version": 1,
        "run_uuid": m_uuid,
        "terminal_result": terminal_result,
        "archive_verified": archive_verified,
        "bundle_dir": bundle_dir,
        "prior_crash": prior_crash,
        "missing_proofs": missing_proofs,
    }, sort_keys=True) + "\n").encode("utf-8"),
)

# AC-3: ONLY verified durable OX-376 bundle/index AND valid non-crashed OX-210 PASS allows exit=0.
allow_exit_zero = (
    terminal_result == "PASS"
    and ox210_pass_valid
    and not prior_crash
    and not prior_non_pass
    and archive_verified
)

out = {
    "kind": "TerminalArchiveExitResult",
    "run_uuid": m_uuid,
    "terminal_result": terminal_result,
    "ox210_pass_valid": ox210_pass_valid,
    "prior_crash_detected": prior_crash or prior_non_pass,
    "archive_invocations": archive_invocations,
    "archive_verified": archive_verified,
    "bundle_dir": bundle_dir,
    "missing_proofs": missing_proofs,
    "run_dir_preserved": run_dir_preserved,
    "exit_zero_permitted": allow_exit_zero,
}

if allow_exit_zero:
    emit(out, 0)
elif not archive_verified:
    emit(out, 4, "archive_verification_failed")
elif prior_crash or prior_non_pass:
    emit(out, 4, "crash_recovery_old_uuid_cannot_pass")
else:
    emit(out, 4, f"non_pass_terminal_outcome:{terminal_result}")
'
}

usage() {
    cat >&2 <<'EOF'
Usage: scripts/github-sync-live.sh [--worker-first-push | --worker-incremental-push | --live | --cleanup-only --run-uuid <uuid>]

Requires explicit opt-in: MEGA_TEST_GITHUB_LIVE=1 (except pure offline guards and --cleanup-only).
EOF
}

main() {
    local mode="--live"
    local arg_run_uuid=""
    local arg_evidence_path=""
    local arg_archive_dir=""
    local arg_max_held_open_seconds="1800"
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --worker-first-push|--worker-incremental-push|--worker-two-push|--live|--cleanup-only|--verify-local-absence|--guard-first-advertisement|--guard-first-pre-send|--guard-first-send-dispatch|--build-first-push-receipt|--guard-incremental-pre-send|--build-second-push-receipt|--guard-incremental-send-dispatch|--guard-operator-repo-target|--guard-operator-repo-delete-transcript|--guard-key-delete-transcript|--verify-key-absence|--admit-repo-post-delete-read-permit|--verify-repo-absence|--evaluate-same-case-terminal-gate|--held-open-deadline-gate|--two-push-saga-mock|--persist-operator-preflight-wait-marker|--evaluate-operator-preflight-wait-deadline|--validate-operator-preflight-schema-v1|--validate-operator-preflight-created-at|--match-operator-preflight-authority|--accept-operator-preflight-receipt|--verify-operator-preflight-accepted-receipt|--write-evidence-archive|--write-operator-done-marker|--validate-operator-done-marker|--held-open-marker-wake-recheck|--terminal-archive-exit-gate|--preflight-namespace-kind|--preflight-route|--preflight-repo-identity|--probe-personal-identity|--verify-personal-owner|--create-repo-adapter|--guard-repo-identity-core|--guard-repo-identity-proof|--guard-repo-get-payload|--guard-manual-cleanup-target|--register-deploy-key-adapter|--guard-official-host-pin|--cleanup-local-private-key|--cleanup-local-vault-secret|--held-open-failure-handoff|--build-precreate-manifest-draft|--build-precreate-manifest-safe-dto|--persist-precreate-manifest-gate|--commit-create-201-manifest|--admit-confirmed-repo-target|--init-key-not-attempted-manifest|--acquire-key-post-write-ahead-permit|--validate-key-201-candidate|--commit-key-201-confirmation|--classify-key-non201-response|--seal-key-ambiguous-result|--diagnose-unconfirmed-repo-readonly|--revalidate-confirmed-repo-readonly|--provision-fixture-mock|--cleanup-local-test-db)
                mode="$1"
                shift
                ;;
            --max-held-open-seconds)
                if [[ $# -lt 2 ]]; then
                    emit_guard "args" "missing_max_held_open_seconds" "missing value for --max-held-open-seconds"
                    exit 64
                fi
                arg_max_held_open_seconds="$2"
                shift 2
                ;;
            --verify-evidence)
                if [[ $# -lt 2 ]]; then
                    emit_guard "args" "missing_evidence_path" "missing value for --verify-evidence"
                    exit 64
                fi
                mode="--verify-evidence"
                arg_evidence_path="$2"
                shift 2
                ;;
            --verify-archive)
                if [[ $# -lt 2 ]]; then
                    emit_guard "args" "missing_archive_dir" "missing value for --verify-archive"
                    exit 64
                fi
                mode="--verify-archive"
                arg_archive_dir="$2"
                shift 2
                ;;
            --run-uuid)
                if [[ $# -lt 2 ]]; then
                    emit_guard "args" "missing_run_uuid_value" "missing value for --run-uuid"
                    exit 64
                fi
                arg_run_uuid="$2"
                shift 2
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

    # Pure offline guard & local cleanup modes require zero remote network I/O.
    if [[ "$mode" == "--guard-repo-identity-core" ]]; then
        guard_repo_identity_core_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-repo-identity-proof" ]]; then
        guard_repo_identity_proof_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-repo-get-payload" ]]; then
        guard_repo_get_payload_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-manual-cleanup-target" ]]; then
        guard_manual_cleanup_target_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-official-host-pin" ]]; then
        guard_official_ssh_host_pin_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--cleanup-local-private-key" ]]; then
        cleanup_local_private_key_for_run "$arg_run_uuid"
        exit 0
    fi
    if [[ "$mode" == "--cleanup-local-vault-secret" ]]; then
        cleanup_local_vault_secret_for_run "$arg_run_uuid"
        exit 0
    fi
    if [[ "$mode" == "--held-open-failure-handoff" ]]; then
        guard_held_open_failure_handoff_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--build-precreate-manifest-draft" ]]; then
        build_precreate_manifest_identity_draft_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--build-precreate-manifest-safe-dto" ]]; then
        build_precreate_manifest_safe_dto_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--persist-precreate-manifest-gate" ]]; then
        persist_precreate_manifest_gate_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--commit-create-201-manifest" ]]; then
        commit_create_201_repo_manifest_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--admit-confirmed-repo-target" ]]; then
        admit_confirmed_repo_cleanup_target_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--init-key-not-attempted-manifest" ]]; then
        init_key_not_attempted_manifest_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--acquire-key-post-write-ahead-permit" ]]; then
        acquire_key_post_write_ahead_permit_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--validate-key-201-candidate" ]]; then
        validate_key_201_candidate_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--commit-key-201-confirmation" ]]; then
        commit_key_201_confirmation_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--classify-key-non201-response" ]]; then
        classify_key_non201_response_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--seal-key-ambiguous-result" ]]; then
        seal_key_ambiguous_result_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--diagnose-unconfirmed-repo-readonly" ]]; then
        diagnose_unconfirmed_repo_readonly_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--revalidate-confirmed-repo-readonly" ]]; then
        revalidate_confirmed_repo_readonly_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--provision-fixture-mock" ]]; then
        provision_fixture_mock_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--cleanup-local-test-db" ]]; then
        cleanup_local_test_db_for_run "$arg_run_uuid"
        exit 0
    fi
    if [[ "$mode" == "--cleanup-only" ]]; then
        run_cleanup_only_for_run "$arg_run_uuid"
        exit 0
    fi
    if [[ "$mode" == "--verify-local-absence" ]]; then
        verify_local_absence_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-first-advertisement" ]]; then
        guard_first_advertisement_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-first-pre-send" ]]; then
        guard_first_pre_send_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-first-send-dispatch" ]]; then
        guard_first_send_dispatch_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--build-first-push-receipt" ]]; then
        build_first_push_receipt_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-incremental-pre-send" ]]; then
        guard_incremental_pre_send_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--build-second-push-receipt" ]]; then
        build_second_push_receipt_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-incremental-send-dispatch" ]]; then
        guard_incremental_send_dispatch_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-operator-repo-target" ]]; then
        guard_operator_repo_target_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-operator-repo-delete-transcript" ]]; then
        guard_operator_repo_delete_transcript_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--guard-key-delete-transcript" ]]; then
        guard_key_delete_transcript_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--verify-key-absence" ]]; then
        verify_key_absence_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--admit-repo-post-delete-read-permit" ]]; then
        admit_repo_post_delete_read_permit_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--verify-repo-absence" ]]; then
        verify_repo_absence_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--evaluate-same-case-terminal-gate" ]]; then
        evaluate_same_case_terminal_gate_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--held-open-deadline-gate" ]]; then
        held_open_deadline_gate_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--two-push-saga-mock" ]]; then
        run_two_push_saga_mock_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--verify-evidence" ]]; then
        verify_live_evidence_file "$arg_evidence_path"
        exit 0
    fi
    if [[ "$mode" == "--persist-operator-preflight-wait-marker" ]]; then
        persist_operator_preflight_wait_marker_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--evaluate-operator-preflight-wait-deadline" ]]; then
        evaluate_operator_preflight_wait_deadline_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--validate-operator-preflight-schema-v1" ]]; then
        validate_operator_preflight_schema_v1_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--validate-operator-preflight-created-at" ]]; then
        validate_operator_preflight_created_at_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--match-operator-preflight-authority" ]]; then
        match_operator_preflight_authority_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--accept-operator-preflight-receipt" ]]; then
        accept_operator_preflight_receipt_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--verify-operator-preflight-accepted-receipt" ]]; then
        verify_operator_preflight_accepted_receipt_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--write-evidence-archive" ]]; then
        write_evidence_archive_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--verify-archive" ]]; then
        verify_evidence_archive_dir "$arg_archive_dir"
        exit 0
    fi
    if [[ "$mode" == "--write-operator-done-marker" ]]; then
        write_operator_done_marker_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--validate-operator-done-marker" ]]; then
        validate_operator_done_marker_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--held-open-marker-wake-recheck" ]]; then
        held_open_marker_wake_recheck_from_stdin
        exit 0
    fi
    if [[ "$mode" == "--terminal-archive-exit-gate" ]]; then
        terminal_archive_exit_gate_from_stdin
        exit 0
    fi

    # OX-21 AC-1: Fail closed before any REST or SSH request if opt-in is missing.
    require_live_opt_in

    # OX-119 AC-1..AC-2: Verify test-side PAT presence before any REST or SSH call.
    require_live_pat_present

    if [[ "$mode" == "--register-deploy-key-adapter" ]]; then
        register_deploy_key_adapter_from_stdin
        exit 0
    fi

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

    if [[ "$mode" == "--probe-personal-identity" ]]; then
        probe_personal_identity "$VALIDATED_NAMESPACE_KIND"
        printf 'probed_login=%s\n' "$PROBED_PAT_LOGIN"
        exit 0
    fi

    if [[ "$mode" == "--verify-personal-owner" ]]; then
        probe_personal_identity "$VALIDATED_NAMESPACE_KIND"
        verify_personal_owner_match "$VALIDATED_NAMESPACE_KIND" "$VALIDATED_NAMESPACE" "$PROBED_PAT_LOGIN"
        printf 'canonical_expected_owner=%s\n' "$EXPECTED_OWNER"
        exit 0
    fi

    if [[ "$mode" == "--create-repo-adapter" ]]; then
        probe_personal_identity "$VALIDATED_NAMESPACE_KIND"
        verify_personal_owner_match "$VALIDATED_NAMESPACE_KIND" "$VALIDATED_NAMESPACE" "$PROBED_PAT_LOGIN"
        create_private_empty_repo "$VALIDATED_CREATE_PATH" "$EXPECTED_REPO_NAME"
        MEGA_RAW_201_JSON="$CREATED_REPO_RAW_JSON" python3 -c 'import json, os, sys
raw = os.environ["MEGA_RAW_201_JSON"]
try:
    parsed = json.loads(raw)
except Exception:
    parsed = raw
print(json.dumps({
    "http_status": int(sys.argv[1]),
    "run_uuid": sys.argv[2],
    "expected_owner": sys.argv[3],
    "expected_repo_name": sys.argv[4],
    "raw_payload": parsed,
}))' "$CREATED_REPO_HTTP_STATUS" "$RUN_UUID" "$EXPECTED_OWNER" "$EXPECTED_REPO_NAME"
        exit 0
    fi

    # OX-238 AC-1..AC-8: Live worker dispatch strictly gated by OX-375 durable accepted receipt.
    if [[ "$mode" == "--worker-first-push" || "$mode" == "--worker-two-push" ]]; then
        run_live_worker_dispatch "$mode" "$arg_max_held_open_seconds"
        exit 0
    fi

    # Any other live dispatch mode without durable OX-375 accepted receipt fails closed.
    emit_guard "dispatch" "missing_or_invalid_ox375_accepted_receipt" "mode=${mode}"
    exit 3
}

main "$@"
