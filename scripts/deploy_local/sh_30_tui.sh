# Download, deploy-watch, and hub adapters. This file is sourced before the
# wizard. The @@DL_SH30_ENTRY@@ block runs only after sh_00 re-sources the
# whole built script, so wizard functions exist for later watch/hub work.
# download itself needs only sh_00 helpers. sh_10_wizard.sh is not part of
# this card: its curl download and `up --pull` path are unchanged.

dl_watch() {
  if ! command -v python3 >/dev/null 2>&1; then
    printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to run watch."}}\n' >&2
    return 2
  fi
  reset_runtime_state
  dl_ensure_modules
  # Background the watcher so this shell can forward SIGTERM/SIGINT/SIGHUP
  # delivered to the public PID. A foreground wait defers the trap until Python
  # returns, which leaves `up` running after `kill -TERM <deploy-local.sh pid>`.
  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/deploy_watch.py" watch "$@" &
  local dl_watch_pid=$!
  local dl_watch_rc=0
  trap 'kill -TERM "$dl_watch_pid" 2>/dev/null || true' TERM
  trap 'kill -INT "$dl_watch_pid" 2>/dev/null || true' INT
  trap 'kill -HUP "$dl_watch_pid" 2>/dev/null || true' HUP
  while kill -0 "$dl_watch_pid" 2>/dev/null; do
    wait "$dl_watch_pid" || dl_watch_rc=$?
  done
  wait "$dl_watch_pid" 2>/dev/null || dl_watch_rc=$?
  trap - TERM INT HUP
  if declare -F cleanup_tmp >/dev/null 2>&1; then
    cleanup_tmp
  fi
  return "$dl_watch_rc"
}

dl_download() {
  if ! command -v python3 >/dev/null 2>&1; then
    printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to run download."}}\n' >&2
    return 2
  fi
  reset_runtime_state
  dl_ensure_modules
  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/download_pull.py" "$@"
}


# @@DL_SH30_ENTRY@@
if [[ "${DL_SH30_DISPATCH:-0}" == 1 ]]; then
  unset DL_SH30_DISPATCH || true
  dl_cli_rc=0
  case "${1:-}" in
    download)
      # DL-126: `download up` is the lifecycle consumer of plan_pull. The
      # interactive sh_10_wizard.sh installer is outside this write set.
      if [[ "${2:-}" == "plan-pull" || "${2:-}" == "up" ]]; then
        shift
      fi
      dl_download "$@" || dl_cli_rc=$?
      exit "$dl_cli_rc"
      ;;
    watch)
      shift
      dl_watch "$@" || dl_cli_rc=$?
      exit "$dl_cli_rc"
      ;;
  esac
  printf '%s\n' '{"error":{"code":"UNKNOWN_SUBCOMMAND","message":"The requested subcommand is not available in this build."}}' >&2
  exit 2
fi
