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
  exec python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/deploy_watch.py" watch "$@"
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

dl_hub() {
  if ! command -v python3 >/dev/null 2>&1; then
    printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to run hub."}}\n' >&2
    return 2
  fi
  reset_runtime_state
  dl_ensure_modules
  local hub_self="${BASH_SOURCE[0]:-$0}"
  HUB_INSTALLER="$(cd -- "$(dirname -- "$hub_self")" && pwd -P)/$(basename -- "$hub_self")"
  export HUB_INSTALLER
  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/tui_hub.py" hub "$@"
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
    hub)
      shift
      dl_hub "$@" || dl_cli_rc=$?
      exit "$dl_cli_rc"
      ;;
  esac
  printf '%s\n' '{"error":{"code":"UNKNOWN_SUBCOMMAND","message":"The requested subcommand is not available in this build."}}' >&2
  exit 2
fi
