# Download adapter. build.py concatenates this file after sh_00 and before
# sh_10. Direct execution re-enters only for download, and only because sh_00
# sees the marker below. Wizard functions are not defined yet when this entry
# runs. watch and hub belong to later cards.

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
  if [[ "${1:-}" == --events && "${2:-}" == download ]]; then
    shift
    set -- "$@" --events
  fi
  case "${1:-}" in
    download)
      if [[ "${2:-}" == "plan-pull" ]]; then
        shift
      fi
      dl_download "$@" || dl_cli_rc=$?
      exit "$dl_cli_rc"
      ;;
  esac
  printf '%s\n' '{"error":{"code":"UNKNOWN_SUBCOMMAND","message":"The requested subcommand is not available in this build."}}' >&2
  exit 2
fi
