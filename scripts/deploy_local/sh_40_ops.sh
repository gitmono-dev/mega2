# Internal adapters for the durable write-authority manifest (DL-15/DL-58).
# Sourceable stand-alone; bundled into deploy-local.sh by build.py.
# sh_40 is sourced before sh_10_wizard.sh. The wizard later redefines
# docker_compose, apply_stack and tui_run, so the write guard is installed
# from a DEBUG trap once those functions exist.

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
  printf '%s\n' "${MEGA2_PROJECT:-${COMPOSE_PROJECT_NAME:-mega2}}"
}

dl_authority_root() {
  local deploy_dir="${DEPLOY_DIR:-${MEGA2_DEPLOY_DIR:-$HOME/.mega2}}"
  local project="${1:-$(dl_default_project)}"
  printf '%s/secrets/%s\n' "${deploy_dir%/}" "$project"
}

dl_manifest_path() {
  local root
  root=$(dl_authority_root "${1:-$(dl_default_project)}")
  printf '%s/deployment-manifest.json\n' "$root"
}

dl_lock_container_name() {
  printf 'mega2-lock-%s\n' "${1:-$(dl_default_project)}"
}

dl_auth_container_name() {
  printf 'mega2-auth-%s\n' "${1:-$(dl_default_project)}"
}

dl_manifest_lock_token() {
  python3 -I -B -c 'import secrets; print(secrets.token_hex(32))'
}

dl_manifest_inspect() {
  local op="${1:-status}" project="${2:-$(dl_default_project)}" root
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

dl15_run_guarded() {
  local op="$1"
  shift
  local project root deploy script scratch ready fifo pid rc hold_rc waited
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
  scratch=$(mktemp -d "${TMPDIR:-/tmp}/dl15-hold.XXXXXX") || return 2
  ready="$scratch/ready"
  fifo="$scratch/release"
  mkfifo "$fifo" || { rm -rf "$scratch"; return 2; }
  python3 -I -B "$script" hold-session \
    --op "$op" \
    --project "$project" \
    --authority-root "$root" \
    --deploy-dir "$deploy" \
    --ready "$ready" \
    --release-fifo "$fifo" &
  pid=$!
  waited=0
  while [[ ! -f "$ready" && "$waited" -lt 300 ]]; do
    if ! kill -0 "$pid" 2>/dev/null; then
      break
    fi
    sleep 0.1
    waited=$((waited + 1))
  done
  if [[ ! -f "$ready" ]] || [[ "$(cat "$ready")" != "ok" ]]; then
    if [[ -f "$ready" ]]; then
      cat "$ready" >&2
    else
      printf '%s\n' "AUTHORITY_CONFLICT: write-authority session did not start" >&2
    fi
    printf 'release\n' >"$fifo" 2>/dev/null || true
    wait "$pid" 2>/dev/null || true
    rm -rf "$scratch"
    return 2
  fi
  rc=0
  "$@" || rc=$?
  printf 'release\n' >"$fifo" || true
  hold_rc=0
  wait "$pid" || hold_rc=$?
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
      elif [[ "${2:-}" == up ]]; then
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
      if [[ -z "${EXTRA_BOOTSTRAP_COMPOSE:-}" ]]; then
        slot=EXTRA_BOOTSTRAP_COMPOSE
        EXTRA_BOOTSTRAP_COMPOSE="$override"
      elif [[ -z "${DL59_PULL_NEVER_FILE:-}" ]]; then
        slot=DL59_PULL_NEVER_FILE
        DL59_PULL_NEVER_FILE="$override"
      else
        printf '%s\n' "AUTHORITY_CONFLICT: authority compose pin cannot be attached" >&2
        return 2
      fi
    fi
    dl15_orig_docker_compose "$@" || rc=$?
    if [[ "$slot" == EXTRA_BOOTSTRAP_COMPOSE ]]; then
      EXTRA_BOOTSTRAP_COMPOSE=""
    elif [[ "$slot" == DL59_PULL_NEVER_FILE ]]; then
      DL59_PULL_NEVER_FILE=""
    fi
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
  local project root
  project=$(dl_default_project)
  root=$(dl_authority_root "$project")
  if dl_has_flag --project "$@"; then
    dl_manifest status "$@"
    return $?
  fi
  if dl_has_flag --authority-root "$@"; then
    dl_manifest status --project "$project" "$@"
    return $?
  fi
  dl_manifest status --authority-root "$root" --project "$project" "$@"
}

dl_authority() {
  local action="${1:-}"
  local project root
  if [[ -n "$action" ]]; then
    shift
  fi
  project=$(dl_default_project)
  root=$(dl_authority_root "$project")
  case "$action" in
    repair|unlock)
      # An explicit --project must not inherit the default project's authority
      # root. Python resolves $MEGA2_DEPLOY_DIR/secrets/<project> itself.
      if dl_has_flag --project "$@"; then
        dl_manifest authority "$action" "$@"
        return $?
      fi
      if dl_has_flag --authority-root "$@"; then
        dl_manifest authority "$action" --project "$project" "$@"
        return $?
      fi
      dl_manifest authority "$action" --authority-root "$root" --project "$project" "$@"
      ;;
    *)
      printf 'usage: deploy-local.sh authority repair|unlock [options]\n' >&2
      return 2
      ;;
  esac
}

dl_pinned_override_path() {
  local root
  root=$(dl_authority_root "${1:-$(dl_default_project)}")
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

dl_ops_entry() {
  local command="${1:-}"
  if [[ -z "$command" ]]; then
    printf 'usage: deploy-local.sh manifest deploy|start|rebuild --authority-root DIR --project NAME --config-refs JSON --compose-file FILE\n' >&2
    return 2
  fi
  shift
  dl_ops_command "$command" >/dev/null || return $?
  dl_manifest "$command" "$@"
}

dl_image_check() {
  dl_manifest image-check "$@"
}

# Standalone entry point. The bundled installer reaches these adapters through
# its own dispatch; executing this file directly keeps every wave4a subcommand
# wired into the manifest helper instead of leaving the adapters orphaned.
# Top-level deploy|start|rebuild are not registered by the bundled CLI.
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
