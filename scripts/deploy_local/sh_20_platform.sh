# Internal JSON adapter. Use the verified unpacked package when bundled.
dl_platform() {
  if declare -F run_py >/dev/null; then
    run_py platform "$@"
  else
    python3 -I -B "${BASH_SOURCE[0]%/*}/py/platform_probe.py" "$@"
  fi
}

dl_engine_snapshot() { run_py platform snapshot "$@"; }
dl_engine_check() { run_py platform check "$@"; }
dl_resources() {
  [[ -n "${ENGINE_SNAPSHOT:-}" ]] || return 2
  run_py platform resources "$@"
}
dl_compose_caps() {
  if [[ "${1:-}" == --require-upgrade ]]; then
    shift
    # Validate the selected template before acquiring a lock or mutating state.
    if ! docker_compose --profile upgrade config --format json | run_python_code 'import json, sys
services = json.load(sys.stdin).get("services") or {}
migration = services.get("mega2-data-migrate")
cutover = services.get("mega2-snowflake-cutover") or {}
if not isinstance(migration, dict) or migration.get("profiles") or cutover.get("profiles") != ["upgrade"]:
    sys.exit(1)'; then
      ui_text "此模板缺少升级任务，请先更新模板。" "Use an updated template with upgrade jobs." >&2
      return 2
    fi
  fi
  run_py platform compose "$@"
}
dl_volumes() { run_py platform volumes "$@"; }

dl_json_error_summary() {
  local raw="${1:-}"
  if command -v python3 >/dev/null 2>&1; then
    python3 -I -B -c '
import json, sys
for line in reversed(sys.argv[1].splitlines()):
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        err = json.loads(line).get("error") or {}
        code = err.get("code") or ""
        msg = err.get("message") or ""
        if code and msg:
            print(f"{code}: {msg}")
            raise SystemExit(0)
        if code or msg:
            print(code or msg)
            raise SystemExit(0)
    except Exception:
        pass
print(sys.argv[1].splitlines()[-1] if sys.argv[1].splitlines() else "unknown error")
' "$raw" 2>/dev/null && return 0
  fi
  printf '%s' "$raw"
}

dl_docker() {
  # A stubbed docker function must stay a function call. External docker in a
  # subshell is exec'd so signal-to-parent tests still see the installer.
  if [[ "${BASH_SUBSHELL:-0}" -gt 0 ]] && ! declare -F docker >/dev/null 2>&1; then
    unset DOCKER_HOST DOCKER_CONTEXT DOCKER_API_VERSION
    if [[ -n "${ENGINE_ENDPOINT:-}" ]]; then
      exec docker --host "$ENGINE_ENDPOINT" "$@"
    fi
    exec docker "$@"
  fi
  if [[ -z "${ENGINE_ENDPOINT:-}" ]]; then
    docker "$@"
    return $?
  fi
  local dl_had_host=0 dl_had_ctx=0 dl_had_api=0
  local dl_old_host="" dl_old_ctx="" dl_old_api="" dl_rc=0
  if [[ -n "${DOCKER_HOST+x}" ]]; then dl_had_host=1; dl_old_host="$DOCKER_HOST"; fi
  if [[ -n "${DOCKER_CONTEXT+x}" ]]; then dl_had_ctx=1; dl_old_ctx="$DOCKER_CONTEXT"; fi
  if [[ -n "${DOCKER_API_VERSION+x}" ]]; then dl_had_api=1; dl_old_api="$DOCKER_API_VERSION"; fi
  unset DOCKER_HOST DOCKER_CONTEXT DOCKER_API_VERSION
  docker --host "$ENGINE_ENDPOINT" "$@" || dl_rc=$?
  if [[ "$dl_had_host" == 1 ]]; then export DOCKER_HOST="$dl_old_host"; else unset DOCKER_HOST; fi
  if [[ "$dl_had_ctx" == 1 ]]; then export DOCKER_CONTEXT="$dl_old_ctx"; else unset DOCKER_CONTEXT; fi
  if [[ "$dl_had_api" == 1 ]]; then export DOCKER_API_VERSION="$dl_old_api"; else unset DOCKER_API_VERSION; fi
  return "$dl_rc"
}

# Run a shell function or command with the saved endpoint exported, so helpers
# that build plain `docker` argv (secrets_mgr.py, app.py) cannot drift onto a
# different context between two pin checks.
dl_engine_pinned() {
  if [[ -z "${ENGINE_ENDPOINT:-}" ]]; then
    "$@"
    return $?
  fi
  local dl_pin_had_host=0 dl_pin_had_ctx=0 dl_pin_old_host="" dl_pin_old_ctx=""
  if [[ -n "${DOCKER_HOST+x}" ]]; then dl_pin_had_host=1; dl_pin_old_host="$DOCKER_HOST"; fi
  if [[ -n "${DOCKER_CONTEXT+x}" ]]; then dl_pin_had_ctx=1; dl_pin_old_ctx="$DOCKER_CONTEXT"; fi
  export DOCKER_HOST="$ENGINE_ENDPOINT"
  unset DOCKER_CONTEXT
  local dl_pin_rc=0
  "$@" || dl_pin_rc=$?
  if [[ "$dl_pin_had_host" == 1 ]]; then
    export DOCKER_HOST="$dl_pin_old_host"
  else
    unset DOCKER_HOST
  fi
  if [[ "$dl_pin_had_ctx" == 1 ]]; then
    export DOCKER_CONTEXT="$dl_pin_old_ctx"
  fi
  return "$dl_pin_rc"
}

dl_assert_engine_pin() {
  [[ -n "${ENGINE_SNAPSHOT:-}" ]] || return 0
  local err=""
  if ! err=$(printf '%s' "$ENGINE_SNAPSHOT" | dl_engine_check 2>&1); then
    [[ -z "${TUI_LOG:-}" ]] || printf '%s\n' "$err" >>"$TUI_LOG"
    die "$(ui_text "Docker 引擎上下文或 DaemonID 在操作期间发生变化，已停止且未执行后续变更。" "Docker engine context or DaemonID changed during the operation; stopped before further changes.") ($(dl_json_error_summary "$err"))"
  fi
}
