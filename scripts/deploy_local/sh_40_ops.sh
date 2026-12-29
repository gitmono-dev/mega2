# Internal adapters for the durable write-authority manifest (DL-15).
# Sourceable stand-alone; bundled into deploy-local.sh by build.py.
# sh_40 is sourced before sh_10_wizard.sh. The wizard later redefines
# docker_compose, apply_stack and tui_run, so the write guard is installed
# from a DEBUG trap once those functions exist. apply_stack must stay the last
# of the three: redefining a wrapped function afterwards drops its guard.

dl_manifest() {
  local script
  if declare -F run_py >/dev/null 2>&1; then
    run_py manifest "$@"
    return $?
  fi
  script="${BASH_SOURCE[0]%/*}/py/manifest.py"
  python3 -I -B "$script" "$@"
}

dl_default_project() {
  local script
  if declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules || return 1
  fi
  script=$(dl15_manifest_py) || return 1
  python3 -I -B -c 'import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[2]))
from deploy_local.py.manifest import default_project
print(default_project())' "$script"
}

dl_authority_root() {
  local deploy_dir="${DEPLOY_DIR:-${MEGA2_DEPLOY_DIR:-$HOME/.mega2}}"
  local project="${1:-}"
  if [[ -z "$project" ]]; then project=$(dl_default_project) || return 1; fi
  printf '%s/secrets/%s\n' "${deploy_dir%/}" "$project"
}

dl_manifest_path() {
  local root
  root=$(dl_authority_root "${1:-mega2}")
  printf '%s/deployment-manifest.json\n' "$root"
}

dl_lock_container_name() {
  printf 'mega2-lock-%s\n' "${1:-mega2}"
}

dl_auth_container_name() {
  printf 'mega2-auth-%s\n' "${1:-mega2}"
}

dl_manifest_lock_token() {
  python3 -I -B -c 'import secrets; print(secrets.token_hex(32))'
}

dl_manifest_inspect() {
  local op="${1:-status}" project="${2:-mega2}" root
  root=$(dl_authority_root "$project")
  dl_manifest inspect --authority-root "$root" --project "$project" --op "$op"
}

dl15_manifest_py() {
  local script
  if declare -F make_py_runtime >/dev/null 2>&1; then
    make_py_runtime >/dev/null 2>&1 || true
  fi
  if [[ -n "${SCRIPT_RUNTIME_DIR:-}" && -f "${SCRIPT_RUNTIME_DIR}/deploy_local/py/manifest.py" ]]; then
    printf '%s\n' "${SCRIPT_RUNTIME_DIR}/deploy_local/py/manifest.py"
    return 0
  fi
  script="${BASH_SOURCE[0]%/*}/py/manifest.py"
  if [[ -f "$script" ]]; then
    printf '%s\n' "$script"
    return 0
  fi
  return 1
}

dl15_precheck_write() {
  local op="$1" project root script
  project="${PROJECT:-}"
  if [[ -z "$project" ]]; then
    return 0
  fi
  if _dl15_truthy "${MEGA2_TLS_DRY_RUN:-}" || _dl15_truthy "${DL45_DRY_RUN:-}"; then
    return 0
  fi
  if declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules || return 1
  fi
  root=$(dl_authority_root "$project")
  script=$(dl15_manifest_py) || {
    printf '%s\n' "AUTHORITY_CONFLICT: manifest helper is unavailable; write refused" >&2
    return 1
  }
  if ! python3 -I -B "$script" precheck-write --authority-root "$root" --project "$project" --op "$op" >/dev/null; then
    return 1
  fi
  return 0
}

_dl15_truthy() {
  case "${1:-}" in
    1|true|TRUE|yes|YES|on|ON) return 0 ;;
  esac
  return 1
}

dl15_authority_override_path() {
  local project root script
  project="${PROJECT:-}"
  [[ -n "$project" ]] || return 1
  root=$(dl_authority_root "$project")
  script=$(dl15_manifest_py) || return 1
  python3 -I -B "$script" compose-override --authority-root "$root" --project "$project"
}

# dl15_compose_files [skip-basename]
# The wizard's Compose inputs in `-f` merge order: the base file, the generated
# override, the gateway, the bootstrap, the scope-label and pull-never
# overlays. The canonical pinned override is skipped when named: the active
# image map is rendered from the operator's files and manifest.py appends the
# override itself, last.
dl15_compose_files() {
  local skip="${1:-}" base name value
  base="${DL26_VERIFIED_COMPOSE_FILE:-${COMPOSE_FILE:-}}"
  [[ -n "$base" ]] || return 1
  if [[ -z "$skip" || "${base##*/}" != "$skip" ]]; then
    printf '%s\n' "$base"
  fi
  for name in EXTRA_COMPOSE_FILE ACTIVE_GATEWAY DLWB_OVERRIDE_FILE EXTRA_BOOTSTRAP_COMPOSE DL06_LABELS_FILE DL59_PULL_NEVER_FILE; do
    value="${!name:-}"
    [[ -n "$value" ]] || continue
    if [[ -n "$skip" && "${value##*/}" == "$skip" ]]; then
      continue
    fi
    printf '%s\n' "$value"
  done
  return 0
}

# dl15_active_image_refs
# Print the active service-to-image JSON map from the wizard's own Compose
# inputs, rendered without the pinned override. manifest.py compares these
# refs with the existing pins before any pull or up; file presence alone
# never decides that the refs match.
dl15_active_image_refs() {
  local saved="${DL59_PULL_NEVER_FILE:-}" rendered rc=0
  if [[ -n "$saved" && "${saved##*/}" == pinned-images-override.yml ]]; then
    DL59_PULL_NEVER_FILE=""
  fi
  rendered=$(docker_compose config --format json 2>>"${TUI_LOG:-/dev/stderr}") || rc=$?
  DL59_PULL_NEVER_FILE="$saved"
  if [[ "$rc" -ne 0 || -z "${rendered//[[:space:]]/}" ]]; then
    return 1
  fi
  printf '%s' "$rendered" | PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c '
import json, sys
doc = json.load(sys.stdin)
refs = {}
for name, spec in sorted((doc.get("services") or {}).items()):
    image = spec.get("image") if isinstance(spec, dict) else None
    if isinstance(image, str) and image.strip():
        refs[name] = image
if not refs:
    raise SystemExit(2)
json.dump(refs, sys.stdout, sort_keys=True)
' || return 1
  return 0
}

# dl15_up_pull_policy <up argv...>
# The pull policy the wizard requested for this `up`. The guard forwards it to
# hold-session and replaces it with never once the pins are ready.
dl15_up_pull_policy() {
  local arg prev="" policy="${DEPLOY_PULL_POLICY:-always}"
  for arg in "$@"; do
    if [[ "$prev" == --pull ]]; then
      policy="$arg"
    elif [[ "$arg" == --pull=* ]]; then
      policy="${arg#--pull=}"
    fi
    prev="$arg"
  done
  case "$policy" in
    always|missing|never) printf '%s\n' "$policy" ;;
    *) printf 'invalid pull policy: %s\n' "$policy" >&2; return 2 ;;
  esac
  return 0
}

# The session stays open through the up. Release from a child: if the helper
# died, opening the fifo would block. The helper's own exit status is
# reported after the up; a helper that fails after readiness fails the up.
dl15_run_guarded() {
  local op="$1"
  shift
  local project root deploy script scratch ready fifo pid pid_release rc hold_rc
  local pinned=0 action="" refs="" pull="" override="" saved_never="" tok arg supported saw pull_placed=0 waited
  local -a helper_args=() up_args=() helper_env=() src=()
  project="${PROJECT:-}"
  if [[ -z "$project" ]]; then
    "$@"
    return $?
  fi
  if _dl15_truthy "${MEGA2_TLS_DRY_RUN:-}" || _dl15_truthy "${DL45_DRY_RUN:-}"; then
    "$@"
    return $?
  fi
  deploy="${DEPLOY_DIR:-${MEGA2_DEPLOY_DIR:-$HOME/.mega2}}"
  root=$(dl_authority_root "$project")
  script=$(dl15_manifest_py) || {
    printf '%s\n' "AUTHORITY_CONFLICT: manifest helper is unavailable; write refused" >&2
    return 2
  }
  if [[ "$op" == deploy ]]; then
    case " $* " in
      *" docker_compose up "*) pinned=1; action=up ;;
      *" docker_compose run "*)
        if [[ ! -f "$root/deployment-manifest.json" ]]; then
          "$@"
          return $?
        fi
        ;;
    esac
  fi
  if [[ "$pinned" == 1 ]]; then
    # Before destructive work: render the active refs and hand them to
    # hold-session, which preflights them against the existing pins, prepares
    # digest-first pins and publishes the override before the shell `up`.
    # The generic hold without refs stays in place for wipe.
    if ! refs=$(dl15_active_image_refs); then
      printf '%s\n' "AUTHORITY_CONFLICT: active service image map could not be rendered; start stopped" >&2
      return 2
    fi
    while IFS= read -r tok; do
      [[ -n "$tok" ]] || continue
      helper_args+=(--compose-file "$tok")
    done < <(dl15_compose_files pinned-images-override.yml)
    if [[ ${#helper_args[@]} -eq 0 ]]; then
      printf '%s\n' "AUTHORITY_CONFLICT: Compose inputs are unavailable; start stopped" >&2
      return 2
    fi
    if ! pull=$(dl15_up_pull_policy "$@"); then
      return 2
    fi
    helper_args=(--config-refs "$refs" ${helper_args[@]+"${helper_args[@]}"} --pull "$pull")
    if [[ "${MEGA2_ACCEPT_IMAGE_DRIFT:-}" == 1 ]]; then
      helper_args+=(--accept-image-drift)
    fi
  fi
  scratch=$(mktemp -d "${TMPDIR:-/tmp}/dl15-hold.XXXXXX") || return 2
  ready="$scratch/ready"
  fifo="$scratch/release"
  mkfifo "$fifo" || { rm -rf "$scratch"; return 2; }
  # The helper must reach the same engine as the eventual up.
  if [[ -n "${ENGINE_ENDPOINT:-}" ]]; then
    helper_env=(env -u DOCKER_CONTEXT -u DOCKER_API_VERSION "DOCKER_HOST=$ENGINE_ENDPOINT")
  fi
  ${helper_env[@]+"${helper_env[@]}"} python3 -I -B "$script" hold-session \
    --op "$op" \
    --project "$project" \
    --authority-root "$root" \
    --deploy-dir "$deploy" \
    ${helper_args[@]+"${helper_args[@]}"} \
    --ready "$ready" \
    --release-fifo "$fifo" 2>>"${TUI_LOG:-/dev/stderr}" &
  pid=$!
  # A first deploy resolves and downloads every digest inside the helper, so
  # the readiness budget covers image downloads instead of the 30 s lock
  # handshake alone. DL15_HOLD_READY_TIMEOUT is in seconds.
  waited="${DL15_HOLD_READY_TIMEOUT:-3600}"
  case "$waited" in
    ''|*[!0-9]*) waited=3600 ;;
  esac
  waited=$((waited * 10))
  while [[ ! -s "$ready" && "$waited" -gt 0 ]]; do
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    sleep 0.1
    waited=$((waited - 1))
  done
  if [[ ! -f "$ready" ]] || [[ "$(cat "$ready")" != "ok" ]]; then
    if [[ -f "$ready" ]]; then
      cat "$ready" >&2
    else
      printf '%s\n' "AUTHORITY_CONFLICT: write-authority session did not start" >&2
    fi
    # The helper may never open the fifo, so a write here could block forever.
    # A lock left by a killed helper is reclaimed once its owner pid is gone.
    kill "$pid" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    rm -rf "$scratch"
    return 2
  fi
  if [[ "$pinned" == 1 ]]; then
    # Configured readiness: the pins are prepared and the canonical override
    # is published. The up starts from that override, last, and never pulls.
    override=$(dl_pinned_override_path "$project")
    if [[ ! -f "$override" ]]; then
      printf '%s\n' "AUTHORITY_CONFLICT: pinned override was not published; start stopped" >&2
      # Let the ready helper leave through the fifo so it releases its lock.
      { printf 'release\n' >"$fifo"; } 2>/dev/null &
      pid_release=$!
      wait "$pid" 2>/dev/null || true
      kill "$pid_release" 2>/dev/null || true
      wait "$pid_release" 2>/dev/null || true
      rm -rf "$scratch"
      return 2
    fi
    if [[ "$action" == run ]]; then
      supported="${COMPOSE_RUN_PULL:-1}"
    else
      supported="${COMPOSE_UP_PULL:-1}"
    fi
    src=("$@")
    saw=0
    for tok in "${src[@]}"; do
      if [[ "$tok" == --pull || "$tok" == --pull=* ]]; then
        saw=1
      fi
    done
    tok=0
    pull_placed=0
    while [[ "$tok" -lt ${#src[@]} ]]; do
      arg="${src[$tok]}"
      if [[ "$arg" == "$action" ]]; then
        up_args+=("$arg")
        if [[ "$supported" == 1 && "$saw" -eq 0 && "$pull_placed" -eq 0 ]]; then
          up_args+=(--pull never)
          pull_placed=1
        fi
      elif [[ "$arg" == --pull ]]; then
        # Replace the first earlier pull argument; without pull support the
        # override's pull_policy: never is the capability fallback.
        if [[ "$supported" == 1 && "$pull_placed" -eq 0 ]]; then
          up_args+=(--pull never)
          pull_placed=1
        fi
        tok=$((tok + 1))
      elif [[ "$arg" == --pull=* ]]; then
        if [[ "$supported" == 1 && "$pull_placed" -eq 0 ]]; then
          up_args+=(--pull=never)
          pull_placed=1
        fi
      else
        up_args+=("$arg")
      fi
      tok=$((tok + 1))
    done
    if declare -F dl_assert_engine_pin >/dev/null 2>&1; then
      (dl_assert_engine_pin) || {
        { printf 'release\n' >"$fifo"; } 2>/dev/null &
        pid_release=$!
        wait "$pid" 2>/dev/null || true
        kill "$pid_release" 2>/dev/null || true
        wait "$pid_release" 2>/dev/null || true
        rm -rf "$scratch"
        return 2
      }
    fi
    set -- "${up_args[@]}"
    saved_never="${DL59_PULL_NEVER_FILE:-}"
    DL59_PULL_NEVER_FILE="$override"
  fi
  rc=0
  "$@" || rc=$?
  if [[ "$pinned" == 1 ]]; then
    DL59_PULL_NEVER_FILE="$saved_never"
  fi
  # Release from a child: if the helper died, opening the fifo would block.
  { printf 'release\n' >"$fifo"; } 2>/dev/null &
  pid_release=$!
  hold_rc=0
  wait "$pid" 2>/dev/null || hold_rc=$?
  kill "$pid_release" 2>/dev/null || true
  wait "$pid_release" 2>/dev/null || true
  rm -rf "$scratch"
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  return "$hold_rc"
}

dl15_wrap_wizard_guards() {
  if [[ "${DL15_WIZARD_GUARDS:-}" == 1 ]]; then
    return 0
  fi
  if ! declare -F apply_stack >/dev/null 2>&1; then
    return 0
  fi
  if ! declare -F tui_run >/dev/null 2>&1; then
    return 0
  fi
  if ! declare -F docker_compose >/dev/null 2>&1; then
    return 0
  fi
  eval "$(declare -f apply_stack | sed '1s/^apply_stack/dl15_orig_apply_stack/')"
  eval "$(declare -f tui_run | sed '1s/^tui_run/dl15_orig_tui_run/')"
  eval "$(declare -f docker_compose | sed '1s/^docker_compose/dl15_orig_docker_compose/')"
  # The wizard's docker_compose appends EXTRA_BOOTSTRAP_COMPOSE, then
  # DL06_LABELS_FILE, then DL59_PULL_NEVER_FILE last. The authority override
  # takes the first free slot so the Cedar bootstrap and the canonical pinned
  # override keep theirs; a wizard docker_compose that declares a dedicated
  # DL15_AUTHORITY_COMPOSE_FILE slot is preferred.
  DL15_WIZARD_AUTHORITY_SLOT=0
  if declare -f dl15_orig_docker_compose >/dev/null 2>&1; then
    case "$(declare -f dl15_orig_docker_compose)" in
      *DL15_AUTHORITY_COMPOSE_FILE*) DL15_WIZARD_AUTHORITY_SLOT=1 ;;
    esac
  fi
  apply_stack() {
    local op=deploy
    if [[ "${VOLUME_ACTION:-}" == wipe ]]; then
      op=wipe
    fi
    if ! dl15_precheck_write "$op"; then
      if declare -F die >/dev/null 2>&1; then
        die "Write authority refused this apply before any change."
      fi
      return 2
    fi
    dl15_orig_apply_stack "$@"
  }
  tui_run() {
    local guarded=0 op=deploy
    if [[ "${1:-}" == docker_compose ]]; then
      if [[ "${2:-}" == down ]]; then
        local arg
        for arg in "$@"; do
          if [[ "$arg" == -v || "$arg" == --volumes ]]; then
            guarded=1
            op=wipe
            break
          fi
        done
      elif [[ "${2:-}" == up || "${2:-}" == _prepare_stack ]]; then
        guarded=1
        op=deploy
      fi
    fi
    if [[ "$guarded" == 1 ]]; then
      dl15_run_guarded "$op" dl15_orig_tui_run "$@"
      return $?
    fi
    dl15_orig_tui_run "$@"
  }
  docker_compose() {
    local override="" slot="" rc=0
    if override=$(dl15_authority_override_path 2>/dev/null) && [[ -n "$override" && -f "$override" ]]; then
      if [[ "${DL15_WIZARD_AUTHORITY_SLOT:-0}" == 1 && -z "${DL15_AUTHORITY_COMPOSE_FILE:-}" ]]; then
        slot=DL15_AUTHORITY_COMPOSE_FILE
        DL15_AUTHORITY_COMPOSE_FILE="$override"
      elif [[ -z "${EXTRA_BOOTSTRAP_COMPOSE:-}" ]]; then
        slot=EXTRA_BOOTSTRAP_COMPOSE
        EXTRA_BOOTSTRAP_COMPOSE="$override"
      elif [[ -z "${DL59_PULL_NEVER_FILE:-}" ]]; then
        slot=DL59_PULL_NEVER_FILE
        DL59_PULL_NEVER_FILE="$override"
      elif [[ -z "${DL06_LABELS_FILE:-}" ]]; then
        slot=DL06_LABELS_FILE
        DL06_LABELS_FILE="$override"
      else
        printf '%s\n' "AUTHORITY_CONFLICT: authority compose pin cannot be attached" >&2
        return 2
      fi
    fi
    dl15_orig_docker_compose "$@" || rc=$?
    case "$slot" in
      EXTRA_BOOTSTRAP_COMPOSE) EXTRA_BOOTSTRAP_COMPOSE="" ;;
      DL59_PULL_NEVER_FILE) DL59_PULL_NEVER_FILE="" ;;
      DL06_LABELS_FILE) DL06_LABELS_FILE="" ;;
      DL15_AUTHORITY_COMPOSE_FILE) DL15_AUTHORITY_COMPOSE_FILE="" ;;
    esac
    return "$rc"
  }
  DL15_WIZARD_GUARDS=1
  trap - DEBUG
}

dl15_debug_wrap() {
  if [[ "${DL15_WRAP_BUSY:-}" == 1 ]]; then
    return 0
  fi
  DL15_WRAP_BUSY=1
  dl15_wrap_wizard_guards
  DL15_WRAP_BUSY=0
}

# Install the wrap hook only for the bundled installer. Direct execution of
# this file keeps the standalone manifest entry below.
if [[ -n "${BASH_SOURCE[0]:-}" && "${BASH_SOURCE[0]}" != "$0" ]]; then
  trap 'dl15_debug_wrap' DEBUG
elif [[ -n "${BASH_SOURCE[0]:-}" && "${BASH_SOURCE[0]}" == "$0" && "${0##*/}" == "deploy-local.sh" ]]; then
  trap 'dl15_debug_wrap' DEBUG
fi

# Standalone entry point. The bundled installer reaches these adapters through
# its own dispatch; executing this file directly keeps the manifest helper
# reachable. Interactive wipe and up are guarded after the wizard defines
# apply_stack and tui_run.

dl_has_flag() {
  local needle="$1"
  shift
  local item
  for item in "$@"; do
    if [[ "$item" == "$needle" || "$item" == "$needle"=* ]]; then
      return 0
    fi
  done
  return 1
}

dl_status() {
  dl_manifest status "$@"
}

dl_authority() {
  local action="${1:-}"
  if [[ -n "$action" ]]; then
    shift
  fi
  case "$action" in
    repair|unlock)
      dl_manifest authority "$action" "$@"
      ;;
    *)
      printf 'usage: deploy-local.sh authority repair|unlock [options]\n' >&2
      return 2
      ;;
  esac
}

dl_pinned_override_path() {
  local root
  root=$(dl_authority_root "${1:-mega2}")
  printf '%s/pinned-images-override.yml\n' "$root"
}

dl_ops_command() {
  local command="${1:-deploy}"
  case "$command" in
    deploy|start|rebuild)
      printf '%s\n' "$command"
      ;;
    *)
      printf 'unknown ops command: %s\n' "$command" >&2
      return 2
      ;;
  esac
}

dl_pull_flag_for_up() {
  local requested="${1:-always}" pinned="${2:-0}"
  case "$requested" in
    always|missing|never) ;;
    *)
      printf 'invalid pull policy: %s\n' "$requested" >&2
      return 2
      ;;
  esac
  if [[ "$pinned" == "1" ]]; then
    printf 'never\n'
  else
    printf '%s\n' "$requested"
  fi
}

dl_compose_up_argv() {
  local project="$1" pull="$2" pinned="$3" base="$4" override="${5:-}"
  local flag
  flag=$(dl_pull_flag_for_up "$pull" "$pinned") || return $?
  printf 'compose\n-p\n%s\n-f\n%s\n' "$project" "$base"
  if [[ "$pinned" == "1" && -n "$override" ]]; then
    printf -- '-f\n%s\n' "$override"
  fi
  printf 'up\n-d\n--pull\n%s\n' "$flag"
}

# Print the pull policy for a later start. A deployment whose manifest pins
# and pinned-images-override.yml are both present uses never; otherwise the
# requested policy is kept. Presence alone never proves that the configured
# image refs match the pins: dl15_run_guarded renders the active refs and
# hold-session compares them with the existing pins before any pull or up.
dl_pinned_pull_flag() {
  local project="${1:-mega2}" requested="${2:-always}" root manifest override
  root=$(dl_authority_root "$project")
  manifest="$root/deployment-manifest.json"
  override="$root/pinned-images-override.yml"
  local pinned=0
  if [[ -f "$manifest" ]]; then
    if ! pinned=$(PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c '
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
pins = doc.get("pinned_images") or {}
print("1" if pins else "0")
' "$manifest"); then
      printf 'pinned manifest is unreadable\n' >&2
      return 2
    fi
  fi
  if [[ "$pinned" == "1" && ! -f "$override" ]]; then
    printf 'pinned deployment is missing pinned-images-override.yml\n' >&2
    return 2
  fi
  if [[ "$pinned" != "1" && -f "$override" ]]; then
    printf 'pinned-images-override.yml is present without manifest pins\n' >&2
    return 2
  fi
  if [[ "$pinned" == "1" ]]; then
    printf 'never\n'
    return 0
  fi
  printf '%s\n' "$requested"
}

# Print the canonical pinned override for a later up when the manifest pins
# and the file are both present. This is the wizard's earlier pull-policy
# choice; the guarded up replaces it with the override hold-session published,
# appended last, once the pins are ready.
dl_pinned_override_for_up() {
  local project="${1:-mega2}" root override flag
  root=$(dl_authority_root "$project")
  override="$root/pinned-images-override.yml"
  flag=$(dl_pinned_pull_flag "$project" always) || return $?
  if [[ -f "$override" && "$flag" == "never" ]]; then
    printf '%s\n' "$override"
  fi
}

dl_image_check() {
  dl_manifest image-check "$@"
}

# dl_test_disposable: opt-in isolated stack. The public CLI forwards
# --dry-run, --json and the other runner flags unchanged.
dl_test_disposable() { dl_test --mode=full-disposable "$@"; }

dl_test_disposable_run() {
  local arg dry=0 has_mode=0 prev="" py="" here child rc
  for arg in "$@"; do
    if [[ "$arg" == --mode=* || "$arg" == --mode || "$arg" == full-disposable ]]; then
      has_mode=1
    fi
    if [[ "$arg" == --dry-run || "$arg" == --dry-run=* ]]; then
      dry=1
    fi
    prev="$arg"
  done
  if [[ "$dry" -eq 1 ]]; then
    if [[ "$has_mode" -eq 1 ]]; then
      DL_DISPOSABLE_ADAPTER=1 dl_ops_module test_runner "$@"
    else
      DL_DISPOSABLE_ADAPTER=1 dl_ops_module test_runner --mode=full-disposable "$@"
    fi
    return
  fi
  here="${BASH_SOURCE[0]%/*}"
  if [[ -f "$here/py/test_runner.py" ]]; then
    py="$here/py/test_runner.py"
  elif declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules
    py="$SCRIPT_RUNTIME_DIR/deploy_local/py/test_runner.py"
  else
    py="$here/py/test_runner.py"
  fi
  if [[ -L "$py" || ! -f "$py" ]]; then
    printf 'missing test runtime module: test_runner\n' >&2
    return 2
  fi
  if [[ "$has_mode" -eq 1 ]]; then
    DL_DISPOSABLE_ADAPTER=1 PYTHONDONTWRITEBYTECODE=1 python3 -I -B "$py" "$@" &
  else
    DL_DISPOSABLE_ADAPTER=1 PYTHONDONTWRITEBYTECODE=1 python3 -I -B "$py" --mode=full-disposable "$@" &
  fi
  child=$!
  trap 'kill -TERM "$child" 2>/dev/null || true' INT TERM
  wait "$child"
  rc=$?
  trap - INT TERM
  return "$rc"
}

dl_ops_entry() {
  local command="${1:-}"
  if [[ -z "$command" ]]; then
    printf 'usage: deploy-local.sh deploy|start|rebuild --authority-root DIR --project NAME --config-refs JSON --compose-file FILE\n' >&2
    return 2
  fi
  shift
  dl_ops_command "$command" >/dev/null || return $?
  dl_manifest "$command" "$@"
}

# Standalone entry point. The bundled installer reaches these adapters through
# its own dispatch; executing this file directly keeps every wave4a subcommand
# wired into the manifest helper instead of leaving the adapters orphaned.
if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}" in
    manifest)
      shift
      dl_manifest "$@"
      exit $?
      ;;
    status)
      shift
      dl_status "$@"
      exit $?
      ;;
    authority)
      shift
      dl_authority "$@"
      exit $?
      ;;
    deploy|start|rebuild)
      dl_ops_entry "$@"
      exit $?
      ;;
    image-check)
      shift
      dl_image_check "$@"
      exit $?
      ;;
  esac
fi

# Operations adapters: post-deploy test matrices.
# `deploy-local.sh test` re-enters this file sourced (DL_SH40_DISPATCH=1)
# and dl_test_public runs the read-only runner. Reversible writes use the cleanup adapter.

dl_ops_module() {
  local module="$1" py="" here
  shift
  here="${BASH_SOURCE[0]%/*}"
  if [[ -f "$here/py/$module.py" ]]; then
    py="$here/py/$module.py"
  elif declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules
    py="$SCRIPT_RUNTIME_DIR/deploy_local/py/$module.py"
  else
    py="$here/py/$module.py"
  fi
  if [[ -L "$py" || ! -f "$py" ]]; then
    if declare -F fail >/dev/null 2>&1; then
      fail "missing test runtime module: $module"
    fi
    printf 'missing test runtime module: %s\n' "$module" >&2
    return 2
  fi
  PYTHONDONTWRITEBYTECODE=1 python3 -I -B "$py" "$@"
}

# dl_test [--mode=read-only] [--dry-run] [--json]
dl_test() {
  local arg prev=""
  for arg in "$@"; do
    if [[ "$arg" == "--mode=reversible-write" || "$arg" == "reversible-write" ]]; then
      dl_test_reversible "$@"
      return
    fi
    if [[ "$prev" == "--mode" && "$arg" == "reversible-write" ]]; then
      dl_test_reversible "$@"
      return
    fi
    if [[ "$arg" == "--mode=full-disposable" || "$arg" == "full-disposable" ]]; then
      dl_test_disposable_run "$@"
      return
    fi
    if [[ "$prev" == "--mode" && "$arg" == "full-disposable" ]]; then
      dl_test_disposable_run "$@"
      return
    fi
    prev="$arg"
  done
  dl_ops_module test_runner "$@"
}

# CLI entry for the test adapter. The default mode is read-only.
dl_test_cli() { dl_test "$@"; }

# dl_ops_cleanup_pending [intent-root] [signal-name]
# Replay pending dltest- assets from the 0700 intent log. The public CLI stays
# closed; this adapter is the in-set signal path and obtains a real deleter
# from --config / --state-dir when those values are available.
dl_ops_cleanup_pending() {
  local root="${1:-}"
  local name="${2:-INT}"
  local -a args=(--signal-cleanup)
  if [[ -n "$root" ]]; then
    args+=("$root")
  else
    args+=("$(dl_post_deploy_state_dir)")
  fi
  args+=(--signal-name "$name")
  if [[ -n "${DL_TEST_CONFIG:-}" ]]; then
    args+=(--config "$DL_TEST_CONFIG")
  fi
  args+=(--state-dir "$(dl_post_deploy_state_dir)")
  dl_ops_module test_runner "${args[@]}"
}

# dl_test_arm_cleanup [intent-root]
# Chain the existing cleanup_tmp INT/TERM traps with intent-log replay.
dl_test_arm_cleanup() {
  local root="${1:-${DL_TEST_INTENT_ROOT:-}}"
  if [[ -z "$root" ]]; then
    root=$(dl_post_deploy_state_dir)
  fi
  DL_TEST_CLEANUP_ROOT="$root"
  trap 'dl_ops_cleanup_pending "$DL_TEST_CLEANUP_ROOT" INT || true; if declare -F cleanup_tmp >/dev/null 2>&1; then cleanup_tmp; fi; exit 130' INT
  trap 'dl_ops_cleanup_pending "$DL_TEST_CLEANUP_ROOT" TERM || true; if declare -F cleanup_tmp >/dev/null 2>&1; then cleanup_tmp; fi; exit 143' TERM
}

# Arm signal cleanup for explicit reversible writes. The bundled CLI
# still checks the lifecycle gate before invoking the registered runner.
dl_test_reversible() {
  local arg has_mode=0 dry=0 config=""
  local prev=""
  for arg in "$@"; do
    if [[ "$arg" == --mode=* || "$arg" == --mode || "$arg" == reversible-write ]]; then
      has_mode=1
    fi
    if [[ "$arg" == --dry-run || "$arg" == --dry-run=* ]]; then
      dry=1
    fi
    if [[ "$arg" == --config=* ]]; then
      config="${arg#--config=}"
    fi
    if [[ "$prev" == --config ]]; then
      config="$arg"
    fi
    prev="$arg"
  done
  if [[ "$dry" -eq 0 ]]; then
    if [[ -n "$config" ]]; then
      DL_TEST_CONFIG="$config"
    fi
    if [[ -z "${DL_TEST_INTENT_ROOT:-}" && -n "$config" ]]; then
      DL_TEST_INTENT_ROOT=$(python3 -I -B -c 'import json,sys
doc=json.load(open(sys.argv[1], encoding="utf-8"))
targets=doc.get("targets") or {}
print(targets.get("intent_root") or "")' "$config")
    fi
    if [[ -z "${DL_TEST_INTENT_ROOT:-}" ]]; then
      DL_TEST_INTENT_ROOT="${PWD}/.deploy-local-test-intents"
    fi
    dl_test_arm_cleanup "$DL_TEST_INTENT_ROOT"
  fi
  if declare -F run_py >/dev/null 2>&1; then
    [[ "$has_mode" -eq 1 ]] || set -- --mode=reversible-write "$@"
    run_py cli test "$@"
  elif [[ "$has_mode" -eq 1 ]]; then
    DL_REVERSIBLE_ADAPTER=1 dl_ops_module test_runner "$@"
  else
    DL_REVERSIBLE_ADAPTER=1 dl_ops_module test_runner --mode=reversible-write "$@"
  fi
}

# dl_test_reversible_keep_data: retain created dltest assets and never claim
# a zero-residue pass.
dl_test_reversible_keep_data() {
  dl_test_reversible --mode=reversible-write --keep-test-data "$@"
}

# The whitelist matrix is computed from the effective configuration only.
dl_test_matrix() { dl_test --dry-run --json "$@"; }

# Public `test` entry. Omitted mode and read-only run the in-set runner.
# Reversible writes use the cleanup adapter. full-disposable uses its adapter
# and keeps --dry-run/--json. Other modes use the app.py gate.
dl_test_public() {
  local mode="" seen=0 index=0 token
  local -a args=()
  args=("$@")
  if [[ "${args[0]:-}" == "--non-interactive" ]]; then
    args=("${args[@]:1}")
  fi
  if [[ "${args[0]:-}" != "test" ]]; then
    printf '%s\n' '{"error":{"code":"UNKNOWN_SUBCOMMAND","message":"The subcommand is not registered."}}' >&2
    return 2
  fi
  index=1
  while [[ "$index" -lt "${#args[@]}" ]]; do
    token="${args[$index]}"
    case "$token" in
      --mode)
        if [[ "$seen" == 1 ]]; then
          printf '%s\n' '{"error":{"code":"UNKNOWN_ARGUMENT","message":"Duplicate option is not accepted."}}' >&2
          return 2
        fi
        seen=1
        if [[ $((index + 1)) -ge ${#args[@]} || -z "${args[$((index + 1))]:-}" || "${args[$((index + 1))]:0:1}" == "-" ]]; then
          printf '%s\n' '{"error":{"code":"UNKNOWN_ARGUMENT","message":"The --mode option requires a value."}}' >&2
          return 2
        fi
        mode="${args[$((index + 1))]}"
        index=$((index + 2))
        ;;
      --mode=*)
        if [[ "$seen" == 1 ]]; then
          printf '%s\n' '{"error":{"code":"UNKNOWN_ARGUMENT","message":"Duplicate option is not accepted."}}' >&2
          return 2
        fi
        seen=1
        mode="${token#--mode=}"
        if [[ -z "$mode" || "${mode:0:1}" == "-" ]]; then
          printf '%s\n' '{"error":{"code":"UNKNOWN_ARGUMENT","message":"The --mode option requires a non-empty value."}}' >&2
          return 2
        fi
        index=$((index + 1))
        ;;
      *)
        index=$((index + 1))
        ;;
    esac
  done
  if [[ -z "$mode" || "$mode" == "read-only" ]]; then
    dl_test "${args[@]:1}"
    return $?
  fi
  if [[ "$mode" == "reversible-write" ]]; then
    dl_test_reversible "${args[@]:1}"
    return $?
  fi
  if [[ "$mode" == "full-disposable" ]]; then
    dl_test "${args[@]:1}"
    return $?
  fi
  if declare -F run_py >/dev/null 2>&1; then
    run_py cli "${args[@]}"
    return $?
  fi
  printf '%s\n' '{"error":{"code":"UNKNOWN_ARGUMENT","message":"The test mode is not registered."}}' >&2
  return 2
}

# @@DL_SH40_ENTRY@@
dl_sh40_dispatch_test() {
  [[ "${DL_SH40_DISPATCH:-0}" == "1" ]] || return 1
  set +e
  dl_test_public "$@"
  local dl_rc=$?
  set -e
  exit "$dl_rc"
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then
  if [[ "${1:-}" == "test" ]]; then
    set +e
    dl_test_public "$@"
    dl_rc=$?
    set -e
    exit "$dl_rc"
  fi
fi

# dl_post_deploy_enabled [args...]: false for --skip-post-test, SKIP_POST_TEST=1,
# or MEGA2_POST_DEPLOY_TEST=off. The public wizard accepts --skip-post-test and
# exports SKIP_POST_TEST=1 before the install summary runs.
dl_post_deploy_enabled() {
  local arg val
  val=$(printf '%s' "${MEGA2_POST_DEPLOY_TEST:-}" | tr '[:upper:]' '[:lower:]')
  case "$val" in
    off|0|false|no) return 1 ;;
  esac
  if [[ "${SKIP_POST_TEST:-0}" == 1 ]]; then
    return 1
  fi
  for arg in "$@"; do
    if [[ "$arg" == "--skip-post-test" ]]; then
      return 1
    fi
  done
  return 0
}

# dl_post_deploy_test [--skip-post-test] [--json] [--state-dir DIR] [--events FILE]
# A disabled run still reaches the runner so the skip is persisted.
dl_post_deploy_test() {
  local -a args=()
  local arg
  for arg in "$@"; do
    args+=("$arg")
  done
  if ! dl_post_deploy_enabled ${args[@]+"${args[@]}"}; then
    args+=(--skip-post-test)
  fi
  if [[ ${#args[@]} -gt 0 ]]; then
    dl_test --post-deploy ${args[@]+"${args[@]}"}
  else
    dl_test --post-deploy
  fi
}

dl_post_deploy_state_dir() {
  if [[ -n "${AUTHORITY_ROOT:-}" ]]; then
    printf '%s\n' "$AUTHORITY_ROOT"
  elif [[ -n "${MEGA2_AUTHORITY_ROOT:-}" ]]; then
    printf '%s\n' "$MEGA2_AUTHORITY_ROOT"
  elif [[ -n "${DEPLOY_DIR:-}" ]]; then
    printf '%s/secrets/%s\n' "${DEPLOY_DIR%/}" "${PROJECT:-mega2}"
  elif [[ -n "${STATE_DIR:-}" ]]; then
    printf '%s/secrets/%s\n' "${STATE_DIR%/}" "${PROJECT:-mega2}"
  else
    dl_authority_root "${PROJECT:-mega2}"
  fi
}

# Run the automatic hook after the last health and gateway step. The matrix is
# taken from the effective deployment state. Failure returns non-zero only and
# does not stop containers or remove volumes.
dl_run_post_deploy_after_health() {
  local -a args=()
  local root events rc=0
  local arg
  for arg in "$@"; do
    args+=("$arg")
  done
  if [[ -n "${MEGA2_DEPLOY_DIR:-}" ]]; then
    :
  elif [[ -n "${DEPLOY_DIR:-}" ]]; then
    MEGA2_DEPLOY_DIR="$DEPLOY_DIR"
    export MEGA2_DEPLOY_DIR
  fi
  root=$(dl_post_deploy_state_dir)
  args+=(--state-dir "$root")
  events="${DL_POST_DEPLOY_EVENTS:-}"
  if [[ -z "$events" ]]; then
    events="$root/.post-deploy-events.ndjson"
  fi
  args+=(--events "$events")
  (
    if [[ -n "${PROJECT:-}" ]]; then export PROJECT; fi
    if [[ -n "${PORT_MEGA2:-}" ]]; then export DL_POST_DEPLOY_PORT_MEGA2="$PORT_MEGA2"; fi
    if [[ -n "${MODE:-}" ]]; then export DL_POST_DEPLOY_MODE="$MODE"; fi
    if [[ -n "${PLATFORM:-}" ]]; then export DL_POST_DEPLOY_PLATFORM="$PLATFORM"; fi
    if [[ -n "${ACCESS:-}" ]]; then export DL_POST_DEPLOY_ACCESS="$ACCESS"; fi
    if [[ -n "${OCI_ENABLED:-}" ]]; then export DL_POST_DEPLOY_OCI="$OCI_ENABLED"; fi
    if [[ -n "${ARTIFACTS_ENABLED:-}" ]]; then export DL_POST_DEPLOY_ARTIFACTS="$ARTIFACTS_ENABLED"; fi
    if [[ -n "${BIND_IP:-}" ]]; then export DL_POST_DEPLOY_BIND_IP="$BIND_IP"; fi
    if [[ -n "${DOMAIN:-}" ]]; then export DL_POST_DEPLOY_DOMAIN="$DOMAIN"; fi
    if [[ -n "${GW_WEB:-}" ]]; then export DL_POST_DEPLOY_GW_WEB="$GW_WEB"; fi
    if [[ -n "${GW_GIT:-}" ]]; then export DL_POST_DEPLOY_GW_GIT="$GW_GIT"; fi
    if [[ -n "${GW_S3:-}" ]]; then export DL_POST_DEPLOY_GW_S3="$GW_S3"; fi
    if [[ -n "${GATEWAY_DIR:-}" && -f "$GATEWAY_DIR/ca/ca.crt" ]]; then export DL_POST_DEPLOY_CA_FILE="$GATEWAY_DIR/ca/ca.crt"; fi
    if [[ -n "${GATEWAY_DIR:-}" && -f "$GATEWAY_DIR/push-token" ]]; then export DL_POST_DEPLOY_PUSH_TOKEN_FILE="$GATEWAY_DIR/push-token"; fi
    dl_post_deploy_test ${args[@]+"${args[@]}"}
  ) || rc=$?
  return "$rc"
}

# The wizard is concatenated after this adapter. Wrap print_install_summary only
# after that definition exists, so the shipped bundle order still runs the hook.
dl_install_post_deploy_summary_hook() {
  if ! declare -F print_install_summary >/dev/null 2>&1; then
    return 0
  fi
  if declare -F dl_print_install_summary_base >/dev/null 2>&1; then
    return 0
  fi
  local _dl_summary_definition
  _dl_summary_definition=$(declare -f print_install_summary)
  eval "${_dl_summary_definition/print_install_summary /dl_print_install_summary_base }"
  print_install_summary() {
    local summary_rc=0 hook_rc=0
    dl_print_install_summary_base "$@" || summary_rc=$?
    if [[ "${DL_POST_DEPLOY_RAN:-0}" != 1 ]]; then
      DL_POST_DEPLOY_RAN=1
      dl_run_post_deploy_after_health >&2 || hook_rc=$?
    fi
    if [[ "$summary_rc" -ne 0 ]]; then
      return "$summary_rc"
    fi
    return "$hook_rc"
  }
}

dl_sh40_dispatch_test "$@" || true

# dl_external_probe <connect-host> <port> [ca-file] [--sni NAME] [--host-header NAME] [--object-port PORT] [--web-port PORT] [--mode megaui|storage-only] [--gateway-config PATH]
# Source this file, or the bundled installer, before calling the function.
# The public command ./deploy-local.sh test --external-probe stays unregistered.
dl_external_probe() {
  local root="" rc=0
  if declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules
    root="$SCRIPT_RUNTIME_DIR"
  else
    root="$(cd "${BASH_SOURCE[0]%/*}/.." && pwd)"
  fi
  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c 'import sys
sys.path.insert(0, sys.argv[1])
from deploy_local.py import tls_gateway
raise SystemExit(tls_gateway.dispatch(["--external-probe", *sys.argv[2:]]))' "$root" "$@" || rc=$?
  return "$rc"
}

# Internal backup adapters for the later implementation cards. The public
# `backup` grammar and its closed DL-19 gates remain centralized in app.py;
# these adapters are not an alternate way to bypass that routing table.
dl_backup() { dl_ops_module backup_restore "$@"; }

# dl_backup_verify <archive>: the opened `backup verify` entry (DL-115).
dl_backup_verify() { dl_ops_module backup_restore verify "$@"; }

# dl_backup_fence_path <authority-root>: the fence state written before the stop.
dl_backup_fence_path() {
  printf '%s/backup-fence-state.json\n' "${1%/}"
}

# dl_backup_rollback_compose <authority-root> <tx-id>: the fixed rollback file.
dl_backup_rollback_compose() {
  printf '%s/rollback-compose-%s.yml\n' "${1%/}" "$2"
}

# dl_backup_rollback_up_argv <project> <live-compose> <rollback-compose> [overlay...]
# Canonical -f order: live compose, existing overlays, then the rollback file.
dl_backup_rollback_up_argv() {
  local project="$1" live="$2" rollback="$3"
  shift 3
  printf 'compose\n-p\n%s\n-f\n%s\n' "$project" "$live"
  local overlay
  for overlay in "$@"; do
    printf -- '-f\n%s\n' "$overlay"
  done
  printf -- '-f\n%s\n' "$rollback"
}

# dl_backup_dry_run [archive]: read-only preflight; prints BACKUP_DRY_RUN_PREFLIGHT.
dl_backup_dry_run() { dl_ops_module backup_restore --dry-run "${1:-/nonexistent}"; }

# dl_backup_verify_cli: the opened `backup verify` entry; every argument is forwarded.
dl_backup_verify_cli() { dl_ops_module backup_restore verify "$@"; }

# Restore adapter (DL-136). The public app.py parser accepts
# `restore --confirm-destroy FILE`. This helper forwards every argument to the
# opened Python entry. A missing archive answers RESTORE_ARCHIVE_MISSING.
dl_restore() { dl_ops_module backup_restore restore "$@"; }

# Update adapters (DL-32). Credential handling stays on its existing front door.
# Wave 5c adapter check: DL138
# Wave 5c adapter check: DL107
# Wave 5c adapter check: DL137
# Wave 5c adapter check: DL21
# Wave 5c adapter check: DL48
# Wave 5c adapter check: DL79
# Wave 5c adapter check: DL49
# Wave 5c adapter check: DL113
# Wave 5c adapter check: DL141
# Wave 5c adapter check: DL69
# Wave 5c adapter check: DL77
dl_update() { dl_ops_module updater "$@"; }

# Migrate adapters (DL-22). The `migrate export` and `migrate unfreeze` CLI
# entries stay closed until their unlock cards, so every reachable path goes
# through the Python module and its `*_NOT_YET_ENABLED` gate codes.
# DL-72 / DL-114: drop passphrase source options before the module child is launched.
dl_migrate_passphrase_file_fd() {
  local value="$1"
  if [[ ! -f "$value" || ! -r "$value" || -L "$value" ]]; then
    printf '%s\n' '{"error":{"code":"PASSPHRASE_FILE_UNREADABLE","message":"passphrase file must be a regular readable non-symlink file"}}' >&2
    return 2
  fi
  exec 8<"$value" || return 2
  if ! python3 -I -B -c 'import os,stat,sys; info=os.fstat(8); sys.exit(0 if stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode)==0o600 else 1)'; then
    exec 8<&-
    printf '%s\n' '{"error":{"code":"PASSPHRASE_FILE_PERMISSIONS","message":"passphrase file must be mode 0600"}}' >&2
    return 2
  fi
  export MEGA2_EXPORT_PASSPHRASE_FD=8
}

dl_migrate_strip_passphrase_sources() {
  local -a kept=()
  local tok value="" seen=0
  while [[ $# -gt 0 ]]; do
    tok="$1"
    case "$tok" in
      --passphrase-file|--passphrase-file=*|--passphrase-fd|--passphrase-fd=*)
        if [[ "$seen" == 1 ]]; then
          printf '%s\n' '{"error":{"code":"PASSPHRASE_SOURCE_CONFLICT","message":"use one passphrase source only"}}' >&2
          return 2
        fi
        seen=1
        case "$tok" in
          --passphrase-file)
            shift
            if [[ $# -eq 0 || "$1" == -* ]]; then
              printf '%s\n' '{"error":{"code":"MISSING_VALUE","message":"--passphrase-file needs a value"}}' >&2
              return 2
            fi
            value="$1"
            shift
            ;;
          --passphrase-file=*)
            value="${tok#--passphrase-file=}"
            shift
            ;;
          --passphrase-fd)
            shift
            if [[ $# -eq 0 || "$1" == -* ]]; then
              printf '%s\n' '{"error":{"code":"MISSING_VALUE","message":"--passphrase-fd needs a value"}}' >&2
              return 2
            fi
            export MEGA2_EXPORT_PASSPHRASE_FD="$1"
            shift
            ;;
          --passphrase-fd=*)
            export MEGA2_EXPORT_PASSPHRASE_FD="${tok#--passphrase-fd=}"
            shift
            ;;
        esac
        if [[ "$tok" == --passphrase-file* ]]; then
          dl_migrate_passphrase_file_fd "$value" || return $?
        fi
        ;;
      *)
        kept+=("$tok")
        shift
        ;;
    esac
  done
  dl_ops_module migrator "${kept[@]+"${kept[@]}"}"
}
dl_migrate() {
  # A bare `--revoke-receipt` never reaches the generic missing-value reader.
  # `--revoke-receipt=` stays a parser error, matching app.py.
  if [[ "${1:-}" == "unfreeze" ]]; then
    local arg prev="" saw=0 equals=0 operand=""
    for arg in "$@"; do
      if [[ "$prev" == "--revoke-receipt" ]]; then
        operand="$arg"
      fi
      case "$arg" in
        --revoke-receipt) saw=1 ;;
        --revoke-receipt=*) equals=1 ;;
      esac
      prev="$arg"
    done
    if [[ "$saw" == 1 && "$equals" == 0 && ( -z "$operand" || "$operand" == -* ) ]]; then
      printf '%s\n' '{"error":{"code":"REVOKE_RECEIPT_REQUIRED","message":"migrate unfreeze --revoke-receipt needs a receipt file"}}' >&2
      return 2
    fi
  fi
  dl_migrate_strip_passphrase_sources "$@"
}

# dl_migrate_export [--intent=cutover|drill]: the gated export entry.
dl_migrate_export() { dl_migrate export "$@"; }

# dl_migrate_unfreeze: the gated unfreeze entry.
dl_migrate_unfreeze() { dl_ops_module migrator unfreeze "$@"; }

# DL-36 cutover grant authority adapters; DL-154 opens `authorize-cutover`
# and a missing receipt answers CUTOVER_GRANT_REQUIRED.
dl_migrate_authorize_cutover() { dl_ops_module migrator authorize-cutover "$@"; }

# DL-146: show-grant-pubkey dry-run writes nothing; otherwise O_EXCL 0600.
dl_migrate_show_grant_pubkey() { dl_ops_module migrator show-grant-pubkey "$@"; }
dl_grant_key_path() {
  printf '%s/cutover-grant-signing.key\n' "${1%/}"
}

dl_grant_receipt_path() {
  printf '%s/cutover-grant-receipt.json\n' "${1%/}"
}

# DL-114 opened `migrate export --intent=drill`; DL-154 opens cutover export
# and a missing bundle answers CUTOVER_BUNDLE_REQUIRED.
dl_migrate_export_drill() { dl_ops_module migrator export --intent=drill "$@"; }

dl_migrate_export_cutover() { dl_ops_module migrator export --intent=cutover "$@"; }

# DL-94: revoke-receipt adapter. The entry is open; a missing receipt returns
# REVOKE_RECEIPT_REQUIRED and an unreadable receipt returns REVOKE_RECEIPT_INVALID.
dl_migrate_unfreeze_revoke() { dl_migrate unfreeze --revoke-receipt "$@"; }
dl_revoke_unfreezing_state() { printf '%s\n' "revoke_unfreezing"; }

# dl_freeze_state_path <authority-root>: the 0600 pre-freeze state record.
dl_freeze_state_path() {
  printf '%s/pre_freeze_state.json\n' "${1%/}"
}

# dl_freeze_rollback_compose <authority-root> <tx_id>: fixed pre-stop rollback file.
dl_freeze_rollback_compose() {
  printf '%s/rollback-compose-%s.yml\n' "${1%/}" "$2"
}

# Drill adapters (DL-34). The `migrate import --intent=drill` CLI entry stays
# closed until DL-95, so every reachable path goes through the Python module
# and its `MIGRATE_DRILL_NOT_YET_ENABLED` gate code.
dl_migrate_import() { dl_ops_module migrator import "$@"; }

# dl_drill_workspace_path <work-root> <run_id>: the 0700 plaintext workspace.
dl_drill_workspace_path() {
  printf '%s/mega2-drill-workspace-%s\n' "${1%/}" "$2"
}

# DL-149: the source `.mega2-authority.json` lands only under provenance/.
dl_drill_provenance_anchor_path() {
  printf '%s/provenance/source-authority-anchor.json\n' "${1%/}"
}

# DL-149: restored drill payload root (`/var/lib/mega2`), modes preserved from the archive.
dl_drill_payload_root() {
  printf '%s/var/lib/mega2\n' "${1%/}"
}

# Remap and target-CA adapters (DL-53). The `external` private CA continuation
# reaches the gateway module through this wrapper; no gateway CLI gate opens and
# `issue-target-leaf` stays a module subcommand, not a deploy-local subcommand.
dl_target_leaf_cert() { dl_ops_module tls_gateway "$@"; }

# dl_orb_rustfs_endpoint <project>: the OrbStack published rustfs host.
dl_orb_rustfs_endpoint() {
  printf '%s-rustfs.orb.local\n' "${1:-mega2}"
}

# Drill ledger adapters (DL-95). `--intent=drill` and `drill-cleanup` are open
# now, so these wrappers route straight to the Python module.
dl_drill_cleanup() { dl_ops_module migrator drill-cleanup "$@"; }

# dl_drill_runs_dir <print-config-json>: the ledger root from paths.drill_runs_dir
# or, when that key is absent, <paths.project_dir>/drill-runs.
dl_drill_runs_dir() {
  python3 -I -B -c 'import json,sys; from pathlib import Path; doc=json.loads(sys.argv[1]); paths=doc.get("paths") or {}; value=paths.get("drill_runs_dir") or (str(Path(paths.get("project_dir") or paths.get("secrets_dir") or "") / "drill-runs") if (paths.get("project_dir") or paths.get("secrets_dir")) else ""); print(value)' "$1"
}

# Target CA renewal adapters (DL-150). Runtime extraction stays in the owning
# shell: a command substitution must not be the first caller of dl_ensure_modules.
dl_target_ca_module() {
  local here
  here="${BASH_SOURCE[0]%/*}"
  if [[ -f "$here/py/tls_gateway.py" ]]; then
    printf '%s\n' "$here/py/tls_gateway.py"
    return 0
  fi
  if declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules || return $?
    printf '%s\n' "$SCRIPT_RUNTIME_DIR/deploy_local/py/tls_gateway.py"
    return 0
  fi
  printf '%s\n' "$here/py/tls_gateway.py"
}

# dl_target_ca_remaining_days <cert>: remaining lifetime in days from the certificate.
dl_target_ca_remaining_days() {
  local cert="${1:?}" py here
  here="${BASH_SOURCE[0]%/*}"
  if [[ -f "$here/py/tls_gateway.py" ]]; then
    py="$here/py/tls_gateway.py"
  elif declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules || return $?
    py="$SCRIPT_RUNTIME_DIR/deploy_local/py/tls_gateway.py"
  else
    py="$here/py/tls_gateway.py"
  fi
  python3 -I -B -c 'import sys; from pathlib import Path; py=Path(sys.argv[1]).resolve(); sys.path.insert(0, str(py.parents[2])); from deploy_local.py import tls_gateway as tg; print("%.6f" % tg.certificate_remaining_days(sys.argv[2]))' "$py" "$cert"
}

# dl_target_ca_floor: the minimum remaining CA lifetime in days, read from the module.
dl_target_ca_floor() {
  local py here
  here="${BASH_SOURCE[0]%/*}"
  if [[ -f "$here/py/tls_gateway.py" ]]; then
    py="$here/py/tls_gateway.py"
  elif declare -F dl_ensure_modules >/dev/null 2>&1; then
    dl_ensure_modules || return $?
    py="$SCRIPT_RUNTIME_DIR/deploy_local/py/tls_gateway.py"
  else
    py="$here/py/tls_gateway.py"
  fi
  python3 -I -B -c 'import sys; from pathlib import Path; py=Path(sys.argv[1]).resolve(); sys.path.insert(0, str(py.parents[2])); from deploy_local.py import tls_gateway as tg; print(int(tg.CA_MIN_DAYS))' "$py"
}

# Target adapters (DL-112). `migrate prepare-target` and `migrate revoke-cutover`
# open together. `migrate authorize-cutover` stays closed until DL-154.
dl_migrate_prepare_target() { dl_ops_module migrator prepare-target "$@"; }
dl_migrate_revoke_cutover() { dl_ops_module migrator revoke-cutover "$@"; }

# dl_revoke_receipt_path <authority-root>: the 0600 revoke receipt.
dl_revoke_receipt_path() {
  printf '%s/revoke-receipt.json\n' "${1%/}"
}

# Cutover import adapter (opened by DL-154). A missing bundle answers
# CUTOVER_BUNDLE_REQUIRED; the module verifies the bundle and signed grant.
dl_migrate_import_cutover() { dl_ops_module migrator import --intent=cutover "$@"; }

# Direct execution of this file must still reach the updater after the earlier
# manifest/status/authority/image-check entry has declined the argument.
if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}" in
    update)
      shift
      dl_update "$@"
      exit $?
      ;;
    migrate)
      shift
      dl_migrate "$@"
      exit $?
      ;;
  esac
fi
