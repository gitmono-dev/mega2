ENGINE_SNAPSHOT="${ENGINE_SNAPSHOT:-}"
ENGINE_ENDPOINT="${ENGINE_ENDPOINT:-}"
COMPOSE_CAPS_JSON="${COMPOSE_CAPS_JSON:-}"
COMPOSE_UP_PULL="${COMPOSE_UP_PULL:-1}"
COMPOSE_RUN_PULL="${COMPOSE_RUN_PULL:-1}"
DL59_PULL_NEVER_FILE="${DL59_PULL_NEVER_FILE:-}"

_dl_compose_pull_flags() {
  local action="$1" policy="$2" supported=1
  if [[ "$action" == up ]]; then
    supported="${COMPOSE_UP_PULL:-1}"
  else
    supported="${COMPOSE_RUN_PULL:-1}"
  fi
  if [[ "$supported" == 1 ]]; then
    printf '%s\n%s\n' "--pull" "$policy"
  fi
}

_dl_load_compose_pull_caps() {
  local payload="$1" parsed line
  [[ -n "${payload//[[:space:]]/}" ]] || return 0
  if ! parsed=$(run_python_code 'import json, sys
payload = json.loads(sys.argv[1]) or {}
c = payload.get("compose") or payload
print("UP_PULL:" + ("1" if (c.get("up") or {}).get("pull") else "0"))
print("RUN_PULL:" + ("1" if (c.get("run") or {}).get("pull") else "0"))
' "$payload" 2>/dev/null); then
    return 1
  fi
  while IFS= read -r line; do
    case "$line" in
      UP_PULL:*) COMPOSE_UP_PULL="${line#UP_PULL:}" ;;
      RUN_PULL:*) COMPOSE_RUN_PULL="${line#RUN_PULL:}" ;;
    esac
  done <<< "$parsed"
}

_dl_storage_list() {
  local path
  for path in "${VOL_DIR_RUSTFS:-}" "${VOL_DIR_MEGA2:-}" "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_REDIS:-}" "${STATE_DIR:-}"; do
    [[ -n "$path" ]] && printf '%s\n' "$path"
  done
}

_dl_write_resource_request() {
  local dest="$1" online="$2" final="$3" policy="$4"
  local -a paths=()
  local path
  while IFS= read -r path; do
    [[ -n "$path" ]] && paths+=("$path")
  done < <(_dl_storage_list)
  [[ ${#paths[@]} -gt 0 ]] || paths+=("${COMPOSE_DIR:-.}")
  run_python_code 'import json, os, platform, sys
dest, online, final, policy, chunk, working, generation, access = sys.argv[1:9]
engine = json.loads(sys.argv[9])
paths = sys.argv[10:]
images = []
if final:
    doc = json.load(open(final, encoding="utf-8"))
    images = sorted({svc["image"] for svc in (doc.get("services") or {}).values() if isinstance(svc, dict) and svc.get("image")})
mach = platform.machine().lower()
arch = "arm64" if mach in ("arm64", "aarch64") else "amd64"
req = {
    "engine": engine,
    "oci.max_upload_chunk_bytes": int(chunk or 1073741824),
    "working_bytes": int(working or 268435456),
    "generation_bytes": int(generation or 536870912),
    "storage": paths[0],
    "storages": paths,
    "access.scope": access or "local",
    "online": online == "1" and bool(images),
    "images": images,
    "platform": "linux/%s" % arch,
    "pull_policy": policy or "never",
}
json.dump(req, open(dest, "w", encoding="utf-8"))
' "$dest" "$online" "$final" "$policy" \
    "${OCI_MAX_UPLOAD:-1073741824}" "${DL_WORKING_BYTES:-268435456}" "${DL_GENERATION_BYTES:-536870912}" "${ACCESS:-local}" \
    "$ENGINE_SNAPSHOT" "${paths[@]}"
}

_dl_consume_resource_output() {
  local raw="$1" final="${2:-}" parsed line
  [[ -n "$raw" ]] || return 0
  printf '%s\n' "$raw" >>"${TUI_LOG:-/dev/stderr}"
  if ! parsed=$(run_python_code 'import json, sys
res = json.loads(sys.argv[1])
final_path = sys.argv[2] if len(sys.argv) > 2 else ""
for w in res.get("warnings") or []:
    print("WARN:" + str(w))
caps = res.get("compose") or {}
if caps:
    print("UP_PULL:" + ("1" if (caps.get("up") or {}).get("pull") else "0"))
    print("RUN_PULL:" + ("1" if (caps.get("run") or {}).get("pull") else "0"))
digests = res.get("digests") or {}
label = "ai.gitmega.deploy-local.operator-image"
if final_path:
    final = json.load(open(final_path, encoding="utf-8"))
    approved = {}
    for name, svc in (final.get("services") or {}).items():
        if not isinstance(svc, dict):
            continue
        img = svc.get("image")
        if not img:
            continue
        labels = svc.get("labels")
        if not isinstance(labels, dict):
            labels = {}
            svc["labels"] = labels
        operator = img
        if img in digests and "@" not in img:
            d = digests[img].get("index") or digests[img].get("platform")
            if d:
                labels[label] = img
                svc["image"] = "%s@%s" % (img, d)
        elif "@" in img:
            labels.setdefault(label, img)
        approved[name] = {"image": svc.get("image"), "operator": labels.get(label) or operator}
    with open(final_path, "w", encoding="utf-8") as fh:
        json.dump(final, fh, indent=2)
    map_path = final_path + ".dl59-images.json"
    with open(map_path, "w", encoding="utf-8") as fh:
        json.dump(approved, fh, indent=2)
' "$raw" "$final"); then
    return 1
  fi
  while IFS= read -r line; do
    case "$line" in
      WARN:*) ui_warn "${line#WARN:}" "${line#WARN:}" ;;
      UP_PULL:*) COMPOSE_UP_PULL="${line#UP_PULL:}" ;;
      RUN_PULL:*) COMPOSE_RUN_PULL="${line#RUN_PULL:}" ;;
    esac
  done <<< "$parsed"
}

_dl_read_compose_caps() {
  local errf="${TMP_DIR:-}/dl59-compose-caps.err" owned=0
  if [[ -z "${TMP_DIR:-}" ]]; then
    errf="$(mktemp)"
    owned=1
  fi
  platform_compose=""
  if ! platform_compose=$(dl_compose_caps 2>"$errf"); then
    platform_compose="${platform_compose}"$'\n'"$(cat "$errf" 2>/dev/null || true)"
    [[ "$owned" == 1 ]] && rm -f "$errf"
    return 1
  fi
  [[ "$owned" == 1 ]] && rm -f "$errf"
  return 0
}

_dl_apply_compose_and_budget() {
  local platform_compose resources_out policy
  if ! _dl_read_compose_caps; then
    printf '%s\n' "$platform_compose" >>"${TUI_LOG:-/dev/stderr}"
    die "$(ui_text "Compose 能力预检失败，已在任何变更前停止。" "Compose capability preflight failed and stopped before any change.") ($(dl_json_error_summary "$platform_compose"))"
  fi
  printf '%s\n' "$platform_compose" >>"${TUI_LOG:-/dev/stderr}"
  COMPOSE_CAPS_JSON=$platform_compose
  _dl_load_compose_pull_caps "$COMPOSE_CAPS_JSON" \
    || die "$(ui_text "Compose 能力快照解析失败，已在任何变更前停止。" "Failed to parse Compose capability snapshot; stopped before any change.")"
  policy="${DEPLOY_PULL_POLICY:-always}"
  _dl_write_resource_request "$TMP_DIR/resources-budget.json" 0 "" "$policy" \
    || die "$(ui_text "无法准备宿主资源预算输入。未启动，也未删除数据卷。" "Could not prepare host resource budget inputs. Services were not started and volumes were preserved.")"
  if ! resources_out=$(dl_resources <"$TMP_DIR/resources-budget.json" 2>&1); then
    printf '%s\n' "$resources_out" >>"${TUI_LOG:-/dev/stderr}"
    die "$(ui_text "宿主资源预检失败，已在任何变更前停止。" "Host resource preflight failed and stopped before any change.") ($(dl_json_error_summary "$resources_out"))"
  fi
  _dl_consume_resource_output "$resources_out" \
    || die "$(ui_text "无法解析宿主资源预检结果。未启动，也未删除数据卷。" "Could not parse host resource preflight output. Services were not started and volumes were preserved.")"
}

_dl_pin_rendered_digests() {
  local resources_out="" policy online=0
  policy="${DEPLOY_PULL_POLICY:-always}"
  if [[ "$policy" == always || "$policy" == missing ]]; then
    online=1
  fi
  _dl_write_resource_request "$TMP_DIR/resources-req.json" "$online" "$TMP_DIR/final.json" "$policy" \
    || return 1
  if ! resources_out=$(dl_resources <"$TMP_DIR/resources-req.json" 2>&1); then
    printf '%s\n' "$resources_out" >>"${TUI_LOG:-/dev/stderr}"
    DL59_RESOURCE_ERROR="$resources_out"
    return 2
  fi
  _dl_consume_resource_output "$resources_out" "$TMP_DIR/final.json" || return 1
}

_dl_probe_volume_binds() {
  local rows errf="$TMP_DIR/dl10-volumes.err" req="$TMP_DIR/dl10-volume-req.json"
  local pre_absent="$TMP_DIR/dl10-pre-absent.json" fresh_binds="$TMP_DIR/dl10-fresh-binds.json"
  : >"$errf"
  # The merge step imports the unpacked package. Install paths unpack it via
  # run_py; tests that stub run_py still need the same files present.
  dl_ensure_modules || return 1
  run_python_code 'import json, os, sys
final, engine, policy, dest, pre_absent = sys.argv[1:]
doc = json.load(open(final, encoding="utf-8"))
services = doc.get("services") or {}
req = {
    "engine": json.loads(engine),
    "pull_policy": policy,
    "services": services,
}
json.dump(req, open(dest, "w", encoding="utf-8"))
absent = []
seen = set()
for svc in services.values():
    if not isinstance(svc, dict):
        continue
    for mount in svc.get("volumes") or []:
        if not isinstance(mount, dict) or mount.get("type") != "bind" or mount.get("read_only", False):
            continue
        src = mount.get("source")
        if isinstance(src, str) and src and src not in seen and not os.path.lexists(src):
            seen.add(src)
            absent.append(src)
fd = os.open(pre_absent, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
try:
    os.write(fd, json.dumps(absent).encode("utf-8"))
finally:
    os.close(fd)
' "$TMP_DIR/final.json" "$ENGINE_SNAPSHOT" "${DEPLOY_PULL_POLICY:-never}" "$req" "$pre_absent" || return 1
  if ! rows=$(dl_volumes <"$req" 2>"$errf"); then
    DL10_VOLUME_ERROR=$(cat "$errf" 2>/dev/null || true)
    printf '%s\n' "$DL10_VOLUME_ERROR" >>"${TUI_LOG:-/dev/stderr}"
    return 2
  fi
  run_python_code 'import json, os, stat, sys
pre_absent, fresh_binds = sys.argv[1:]
entries = {}
if os.path.isfile(fresh_binds) and not os.path.islink(fresh_binds):
    try:
        for item in json.load(open(fresh_binds, encoding="utf-8")):
            if isinstance(item, dict) and isinstance(item.get("path"), str) and isinstance(item.get("dev"), int) and isinstance(item.get("ino"), int):
                entries[(item["path"], item["dev"], item["ino"])] = item
    except (OSError, ValueError):
        pass
for src in json.load(open(pre_absent, encoding="utf-8")):
    try:
        info = os.lstat(src)
    except OSError:
        continue
    if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
        canon = os.path.realpath(src)
        entries[(canon, info.st_dev, info.st_ino)] = {"path": canon, "dev": info.st_dev, "ino": info.st_ino}
if entries:
    fd = os.open(fresh_binds, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps(list(entries.values()), sort_keys=True).encode("utf-8"))
    finally:
        os.close(fd)
    print("1")
' "$pre_absent" "$fresh_binds" | grep -qx 1 && DL10_FRESH_BINDS_FILE="$fresh_binds" || true
  rm -f "$pre_absent"
  printf '%s\n' "$rows" >"$TMP_DIR/dl10-volume-rows.json"
  if ! run_python_code 'import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
from deploy_local.py import compose_gen
final, rows_path = sys.argv[1:]
model = json.load(open(final, encoding="utf-8"))
raw = open(rows_path, encoding="utf-8").read().strip()
if not raw:
    raise SystemExit(2)
rows = json.loads(raw)
if not isinstance(rows, list):
    raise SystemExit(2)
try:
    compose_gen.apply_volume_mounts(model, rows)
except compose_gen.ConfigError as exc:
    sys.stderr.write(json.dumps(exc.as_dict(), ensure_ascii=False) + "\n")
    raise SystemExit(2)
with open(final, "w", encoding="utf-8") as fh:
    json.dump(model, fh, indent=2)
    fh.write("\n")
' "$TMP_DIR/final.json" "$TMP_DIR/dl10-volume-rows.json" 2>"$errf"; then
    DL10_VOLUME_ERROR=$(cat "$errf" 2>/dev/null || true)
    printf '%s\n' "$DL10_VOLUME_ERROR" >>"${TUI_LOG:-/dev/stderr}"
    return 2
  fi
  DL10_OWNERSHIP_PROBED=1
  return 0
}

_dl_reapply_approved_images() {
  local final="${1:-$TMP_DIR/final.json}" map="${1:-$TMP_DIR/final.json}.dl59-images.json"
  [[ -f "$final" && -f "$map" ]] || return 0
  run_python_code 'import json, sys
final_path, map_path = sys.argv[1], sys.argv[2]
final = json.load(open(final_path, encoding="utf-8"))
approved = json.load(open(map_path, encoding="utf-8"))
services = final.get("services") or {}
if set(services) != set(approved):
    raise SystemExit(2)
label = "ai.gitmega.deploy-local.operator-image"
for name, row in approved.items():
    svc = services.get(name)
    if not isinstance(svc, dict) or not isinstance(row, dict) or not row.get("image"):
        raise SystemExit(2)
    svc["image"] = row["image"]
    labels = svc.get("labels")
    if not isinstance(labels, dict):
        labels = {}
        svc["labels"] = labels
    if row.get("operator"):
        labels[label] = row["operator"]
with open(final_path, "w", encoding="utf-8") as fh:
    json.dump(final, fh, indent=2)
for name, row in approved.items():
    if (services.get(name) or {}).get("image") != row.get("image"):
        raise SystemExit(2)
' "$final" "$map"
}

_dl_restart_mega2_with_cedar() {
  EXTRA_BOOTSTRAP_COMPOSE=""
  dl_assert_engine_pin
  tui_task_start "$(ui_text "以强制 Cedar 授权策略重启 Mega2" "Restarting Mega2 with Cedar enforcement")"
  local -a cedar_up=(up -d --no-deps --wait --force-recreate)
  local flag saved_never="${DL59_PULL_NEVER_FILE:-}"
  if [[ "${COMPOSE_UP_PULL:-1}" != 1 ]]; then
    _dl_activate_pull_never mega2 \
      || die "$(ui_text "无法强制 Cedar 重启使用 pull_policy: never，已停止。" "Cannot enforce pull_policy: never for the local Cedar restart.")"
  fi
  while IFS= read -r flag; do
    [[ -n "$flag" ]] && cedar_up+=("$flag")
  done < <(_dl_compose_pull_flags up never)
  cedar_up+=(mega2)
  dl_assert_engine_pin
  if ! tui_run docker_compose "${cedar_up[@]}"; then
    DL59_PULL_NEVER_FILE="$saved_never"
    tui_task_end fail
    tui_logs_hint mega2
    die "$(ui_text "重启 Mega2 启用 Cedar 强制策略失败。" "Failed to restart Mega2 with Cedar enforcement enabled.")"
  fi
  DL59_PULL_NEVER_FILE="$saved_never"
  check_health "http://127.0.0.1:${PORT_MEGA2}/api/openapi.json" mega2
  tui_task_end ok
}

_dl_activate_pull_never() {
  local file="$TMP_DIR/dl59-pull-never.yml" svc rendered
  [[ $# -gt 0 && -n "${TMP_DIR:-}" ]] || return 1
  {
    printf 'services:\n'
    for svc in "$@"; do
      printf '  %s:\n    pull_policy: never\n' "$svc"
    done
  } >"$file"
  dl_assert_engine_pin
  if ! rendered=$(DL59_PULL_NEVER_FILE="$file" docker_compose config --format json 2>>"${TUI_LOG:-/dev/stderr}"); then
    return 1
  fi
  run_python_code 'import json, sys
doc = json.loads(sys.argv[1])
found = doc.get("services") or {}
for name in sys.argv[2:]:
    if (found.get(name) or {}).get("pull_policy") != "never":
        raise SystemExit(1)
' "$rendered" "$@" || return 1
  DL59_PULL_NEVER_FILE="$file"
}

_dl_surface_listener_warnings() {
  local raw line errf="${TMP_DIR:-}/dl59-listener-warn.err"
  [[ -n "${TMP_DIR:-}" ]] || errf=""
  if [[ -n "$errf" ]]; then
    raw=$(printf '%s' "{\"access.scope\":\"${ACCESS:-local}\"}" | dl_platform warnings 2>"$errf") || {
      [[ -z "${TUI_LOG:-}" ]] || cat "$errf" >>"$TUI_LOG" 2>/dev/null || true
      return 0
    }
  else
    raw=$(printf '%s' "{\"access.scope\":\"${ACCESS:-local}\"}" | dl_platform warnings 2>/dev/null) || return 0
  fi
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    ui_warn "$line" "$line"
  done < <(run_python_code 'import json, sys
try:
    data = json.loads(sys.argv[1])
except Exception:
    data = {}
for item in data.get("warnings") or []:
    print(item)
' "$raw")
}

if [[ -z "${DL28_AMBIENT_FEISHU_INIT:-}" ]]; then
  DL28_AMBIENT_FEISHU_ENABLED="${MEGA2_FEISHU_ENABLED:-${FEISHU_ENABLED:-}}"
  DL28_AMBIENT_FEISHU_INIT=1
fi

trim() {
  local value="$1"
  value="${value#"${value%%[![:space:]]*}"}"
  value="${value%"${value##*[![:space:]]}"}"
  printf '%s' "$value"
}

strip_one_pair() {
  local value="$1" first last
  first=${value%"${value#?}"}
  last=${value#"${value%?}"}
  if [[ ${#value} -ge 2 && "$first" == "$last" && ( "$first" == '"' || "$first" == "'" ) ]]; then
    value=${value#?}
    value=${value%?}
  fi
  printf '%s' "$value"
}

strip_comments() {
  awk '
    BEGIN { sq = sprintf("%c", 39) }
    {
      q = ""
      out = ""
      n = length($0)
      for (i = 1; i <= n; i++) {
        c = substr($0, i, 1)
        if (q == "") {
          if (c == "#") {
            break
          }
          if (c == "\"" || c == sq) {
            q = c
          }
          out = out c
        } else {
          out = out c
          if (c == q) {
            q = ""
          }
        }
      }
      sub(/[[:space:]]+$/, "", out)
      if (out != "") {
        print out
      }
    }
  ' "$1"
}

platform_of_file() {
  local stripped has_orb=0 has_host=0
  PLATFORM=invalid
  PLATFORM_REASON=""
  stripped=$(strip_comments "$1")
  if grep -F -e '.orb.local' >/dev/null <<< "$stripped"; then
    has_orb=1
  fi
  if grep -E -e '^[[:space:]]*network_mode:[[:space:]]*"?host"?[[:space:]]*$' >/dev/null <<< "$stripped"; then
    has_host=1
  fi
  if [[ "$has_orb" -eq 1 && "$has_host" -eq 1 ]]; then
    PLATFORM=invalid
    PLATFORM_REASON=both
  elif [[ "$has_orb" -eq 1 ]]; then
    PLATFORM=macos
    PLATFORM_REASON=orb
  elif [[ "$has_host" -eq 1 ]]; then
    PLATFORM=linux
    PLATFORM_REASON=host
  else
    PLATFORM=invalid
    PLATFORM_REASON=neither
  fi
}

service_csv_of_file() {
  awk -v view="${2:-all}" '
    function flush() {
      if (name && (view != "default" || !profile)) print name
      name = ""; profile = 0
    }
    /^services:[[:space:]]*$/ { ins = 1; next }
    ins && /^[^[:space:]#]/ { flush(); ins = 0 }
    ins && /^  [A-Za-z0-9_-]+:[[:space:]]*$/ {
      flush()
      name = $1
      sub(/:$/, "", name)
    }
    ins && /^    profiles:/ { profile = 1 }
    END { flush() }
  ' "$1" | LC_ALL=C sort | paste -sd, -
}

mode_of_csv() {
  local item storage=0 web=0 seen=","
  local -a names
  MODE=invalid
  [[ "$1" =~ ^[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*$ ]] || return 0
  IFS=, read -r -a names <<< "$1"
  for item in "${names[@]}"; do
    [[ "$seen" != *",$item,"* ]] || return 0
    seen+="$item,"
    case "$item" in
      mega2|postgres|redis|rustfs|rustfs-init) storage=$((storage + 1)) ;;
      megaui-collab|megaui-next|website-db-init) web=$((web + 1)) ;;
      mega2-data-migrate|mega2-snowflake-cutover) ;;
      *) return 0 ;;
    esac
  done
  case "$storage,$web" in
    5,3) MODE=megaui ;;
    5,0) MODE=storage ;;
  esac
}

source_name_of_file() {
  local line value
  line=$(strip_comments "$1" | awk '/^name:/ && !seen { print; seen = 1 }')
  if [[ -z "$line" ]]; then
    SOURCE_NAME=""
    return 1
  fi
  value=${line#name:}
  value=$(trim "$value")
  value=$(strip_one_pair "$value")
  SOURCE_NAME=$value
}

cedar_is_off() {
  local line value
  CEDAR_BAD=""
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    value=${line#*MEGA_CEDAR__ENFORCEMENT:}
    value=$(trim "$value")
    value=$(strip_one_pair "$value")
    if [[ "$value" != "off" ]]; then
      CEDAR_BAD=$value
      return 1
    fi
  done < <(strip_comments "$1" | awk '/MEGA_CEDAR__ENFORCEMENT:/ { print }')
  return 0
}

valid_port() {
  local port="$1" min="${2:-1024}" max="${3:-65535}" number
  [[ "$port" =~ ^[1-9][0-9]*$ ]] || return 1
  [[ ${#port} -le 5 ]] || return 1
  number=$((10#$port))
  [[ "$number" -ge "$min" && "$number" -le "$max" ]]
}

valid_http_url() {
  local url="$1"
  [[ "$url" == http://?* || "$url" == https://?* ]] || return 1
  case "$url" in
    *[[:space:]]*) return 1 ;;
  esac
}

classify_shared_choice() {
  local tag
  tag=$(trim "$1")
  case "$tag" in
    ""|latest)
      SHARED_KIND=default
      ;;
    separate|分别)
      SHARED_KIND=separate
      ;;
    *)
      if [[ "$tag" == *[!A-Za-z0-9_.-]* ]]; then
        SHARED_KIND=reject
        return 1
      fi
      SHARED_KIND=tag
      SHARED_TAG=$tag
      ;;
  esac
}

normalize_image() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_IMAGE=$(run_py normalize-image "$1" "$2" 2>"$err"); then
    IMAGE_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

normalize_admins() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! ADMIN_LIST=$(run_py normalize-admins "$1" 2>"$err"); then
    ADMIN_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

normalize_emails() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! EMAIL_LIST=$(run_py normalize-emails "$1" 2>"$err"); then
    EMAIL_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

# Open terminal descriptors once so menus also work when the script arrives on stdin.
open_wizard_terminal() {
  if [[ -t 2 ]]; then exec 4>&2
  elif [[ -t 1 ]]; then exec 4>&1
  else exec 4>/dev/tty || die "$(ui_text "需要交互终端来运行安装向导。" "The installer requires an interactive terminal.")"; fi

  if [[ -t 0 ]]; then exec 3<&0
  elif run_python_code 'import os, fcntl, sys; sys.exit((fcntl.fcntl(4, fcntl.F_GETFL) & os.O_ACCMODE) != os.O_RDWR)'; then
    exec 3<&4
  else exec 3</dev/tty || die "$(ui_text "无法读取交互终端。" "Cannot read the interactive terminal.")"; fi
}

# tui_prompt text|secret|confirm <label> [default]: sets PROMPT_REPLY. After
# prompt_invalid, the next call redraws the same prompt in place with the message.
tui_prompt() {
  local kind="$1" label="$2" fallback="${3:-}" erase=0 error="" out status=0
  if [[ -n "$PROMPT_ERROR" && "$TUI_LAST_LINES" -gt 0 ]]; then
    erase=$TUI_LAST_LINES
    error=$PROMPT_ERROR
    PROMPT_ERROR=""
  fi
  tui_flush
  out=$(run_py prompt "$kind" "$label" "$fallback" "$erase" "$error" <&3 2>&4) || status=$?
  if [[ "$status" == 130 ]]; then quit_clean "$(ui_text "已退出安装。" "Installer exited.")"; fi
  [[ "$status" == 0 ]] || die "$(ui_text "无法读取输入" "Cannot read input.")"
  TUI_LAST_LINES=${out%%:*}
  PROMPT_REPLY=${out#*:}
  PROMPT_REPLY=${PROMPT_REPLY%$'\r'}
}

prompt_line() {
  tui_prompt text "$1"
}

prompt_default() {
  local reply
  tui_prompt text "$1" "$2"
  reply=$(trim "$PROMPT_REPLY")
  if [[ -z "$reply" ]]; then
    PROMPT_REPLY=$2
  else
    PROMPT_REPLY=$reply
  fi
}

prompt_secret() {
  tui_prompt secret "$1"
}

ask_yes() {
  local reply
  tui_prompt confirm "$1"
  reply=$(trim "$PROMPT_REPLY")
  case "$reply" in
    y|Y|yes|YES|是) return 0 ;;
    *) return 1 ;;
  esac
}

ask_image_into() {
  local __var="$1" repo="$2" label="$3" fallback="$4"
  while true; do
    prompt_default "$label" "$fallback"
    if normalize_image "$repo" "$PROMPT_REPLY"; then
      printf -v "$__var" '%s' "$NORMALIZED_IMAGE"
      return
    fi
    prompt_invalid "镜像引用无效：${IMAGE_ERROR}" "Invalid image reference: ${IMAGE_ERROR}"
  done
}

ask_megaui_images() {
  while true; do
    ui_note "MegaUI 的网页、数据库初始化和协作镜像使用同一个发布标签。" "The MegaUI web, database initialization and collaboration images share a release tag."
    ui_note "回车保留当前镜像。输入标签可统一修改，也可输入「分别」逐个设置。" "Press Enter to keep the current images, enter a shared tag, or type separate to set them individually."
    prompt_line "$(ui_text "MegaUI 标签" "MegaUI tag")"
    if [[ -z "$PROMPT_REPLY" ]]; then return; fi
    if classify_shared_choice "$PROMPT_REPLY"; then
      case "$SHARED_KIND" in
        default)
          IMAGE_WEB="genedna/megaui:latest"
          IMAGE_DBINIT="genedna/megaui-db-init:latest"
          IMAGE_COLLAB="genedna/megaui-collab:latest"
          return
          ;;
        tag)
          normalize_image megaui "$SHARED_TAG" || die "$(ui_text "标签未能转换成网页镜像" "Cannot resolve the web image from the tag.")"
          IMAGE_WEB=$NORMALIZED_IMAGE
          normalize_image megaui-db-init "$SHARED_TAG" || die "$(ui_text "标签未能转换成数据库初始化镜像" "Cannot resolve the database initialization image from the tag.")"
          IMAGE_DBINIT=$NORMALIZED_IMAGE
          normalize_image megaui-collab "$SHARED_TAG" || die "$(ui_text "标签未能转换成协作镜像" "Cannot resolve the collaboration image from the tag.")"
          IMAGE_COLLAB=$NORMALIZED_IMAGE
          return
          ;;
        separate)
          ask_image_into IMAGE_WEB megaui "$(ui_text "网页镜像" "Web image")" "$IMAGE_WEB"
          ask_image_into IMAGE_DBINIT megaui-db-init "$(ui_text "数据库初始化镜像" "Database initialization image")" "$IMAGE_DBINIT"
          ask_image_into IMAGE_COLLAB megaui-collab "$(ui_text "协作镜像" "Collaboration image")" "$IMAGE_COLLAB"
          return
          ;;
      esac
    fi
    prompt_invalid "共用标签不能包含 /、@ 或空格。请输入标签，或输入 分别。" "A shared tag cannot contain /, @ or spaces. Enter a tag or type separate."
  done
}

ask_pair() {
  local id_var="$1" secret_var="$2" label="$3" id secret
  printf -v "$id_var" '%s' ""
  printf -v "$secret_var" '%s' ""
  if ! ask_yes "$(ui_text "启用 ${label} 登录？" "Enable ${label} sign-in?")"; then
    case "$id_var" in
      GOOGLE_ID) DL28_WIZARD_GOOGLE_EDITED=1 ;;
      GITHUB_ID) DL28_WIZARD_GITHUB_EDITED=1 ;;
    esac
    return
  fi
  while true; do
    prompt_line "${label} client id"
    id=$(trim "$PROMPT_REPLY")
    if [[ -n "$id" ]]; then
      break
    fi
    prompt_invalid "client id 不能为空。" "Client ID is required."
  done
  while true; do
    prompt_secret "${label} client secret"
    secret=$PROMPT_REPLY
    if [[ -n "$secret" ]]; then
      break
    fi
    prompt_invalid "client secret 不能为空。" "Client secret is required."
  done
  printf -v "$id_var" '%s' "$id"
  printf -v "$secret_var" '%s' "$secret"
  case "$id_var" in
    GOOGLE_ID) DL28_WIZARD_GOOGLE_EDITED=1 ;;
    GITHUB_ID) DL28_WIZARD_GITHUB_EDITED=1 ;;
  esac
}

ask_email() {
  SMTP_HOST=""
  SMTP_PORT=""
  SMTP_USER=""
  SMTP_PASS=""
  RESEND_KEY=""
  while true; do
    prompt_default "$(ui_text "邮件方式 test、smtp 或 resend" "Email provider (test, smtp or resend)")" "test"
    case "$PROMPT_REPLY" in
      test|smtp|resend)
        EMAIL_PROVIDER=$PROMPT_REPLY
        break
        ;;
      *)
        prompt_invalid "请输入 test、smtp 或 resend。" "Enter test, smtp or resend."
        ;;
    esac
  done
  if [[ "$EMAIL_PROVIDER" == test ]]; then
    EMAIL_FROM="noreply@mega2-local.test"
    DL28_WIZARD_EMAIL_EDITED=1
    return
  fi
  if [[ "$EMAIL_PROVIDER" == smtp ]]; then
    while true; do
      prompt_line "$(ui_text "SMTP 主机" "SMTP host")"
      SMTP_HOST=$(trim "$PROMPT_REPLY")
      if [[ -n "$SMTP_HOST" ]]; then
        break
      fi
      prompt_invalid "SMTP 主机不能为空。" "SMTP host is required."
    done
    while true; do
      prompt_default "$(ui_text "SMTP 端口" "SMTP port")" "587"
      if valid_port "$PROMPT_REPLY" 1 65535; then
        SMTP_PORT=$PROMPT_REPLY
        break
      fi
      prompt_invalid "端口需要是 1–65535 的整数。" "Enter an integer from 1 to 65535."
    done
    prompt_default "$(ui_text "发件人" "Sender address")" "noreply@mega2-local.test"
    EMAIL_FROM=$PROMPT_REPLY
    prompt_line "$(ui_text "SMTP 用户（直接回车表示不使用认证）" "SMTP user (press Enter for no authentication)")"
    SMTP_USER=$(trim "$PROMPT_REPLY")
    if [[ -n "$SMTP_USER" ]]; then
      while true; do
        prompt_secret "$(ui_text "SMTP 密码" "SMTP password")"
        SMTP_PASS=$PROMPT_REPLY
        if [[ -n "$SMTP_PASS" ]]; then
          break
        fi
        prompt_invalid "已经填写了用户，密码不能为空。" "A password is required when an SMTP user is set."
      done
    fi
    DL28_WIZARD_EMAIL_EDITED=1
    return
  fi
  while true; do
    prompt_secret "Resend API key"
    RESEND_KEY=$PROMPT_REPLY
    if [[ -n "$RESEND_KEY" ]]; then
      break
    fi
    prompt_invalid "API key 不能为空。" "API key is required."
  done
  prompt_default "$(ui_text "发件人" "Sender address")" "noreply@mega2-local.test"
  EMAIL_FROM=$PROMPT_REPLY
  DL28_WIZARD_EMAIL_EDITED=1
}

ask_site_name() {
  local value
  while true; do
    prompt_default "$(ui_text "项目名称（显示在 MegaUI 界面与浏览器标题栏）" "Project name (shown in MegaUI and the browser title)")" "$SITE_NAME"
    value=$(trim "$PROMPT_REPLY")
    if [[ -z "$value" ]]; then
      SITE_NAME="Mega"
      DL28_WIZARD_SITE_NAME_EDITED=1
      return
    fi
    if [[ ${#value} -gt 80 ]]; then
      prompt_invalid "项目名称不能超过 80 个字符。" "Use at most 80 characters for the project name."
      continue
    fi
    SITE_NAME=$value
    DL28_WIZARD_SITE_NAME_EDITED=1
    return
  done
}

ask_admin_emails() {
  while true; do
    prompt_line "$(ui_text "系统管理员邮箱，逗号分隔（使用此邮箱注册/登录将自动设为管理员，无需邮件激活；直接回车跳过）" "System administrator emails, comma-separated (these accounts become admins on sign-in without email activation; Enter to skip)")"
    if normalize_emails "$PROMPT_REPLY"; then
      ADMIN_EMAILS=$EMAIL_LIST
      DL28_WIZARD_ADMIN_EMAILS_EDITED=1
      return
    fi
    prompt_invalid "邮箱名单无效：${EMAIL_ERROR}" "Invalid email list: ${EMAIL_ERROR}"
  done
}

ask_ai() {
  AI_BASE=""
  AI_KEY=""
  AI_MODEL=""
  DL28_WIZARD_AI_EDITED=1
  if ! ask_yes "$(ui_text "配置 AI（OpenAI 兼容接口）？" "Configure AI using an OpenAI-compatible API?")"; then
    return
  fi
  while true; do
    prompt_line "$(ui_text "AI base URL（http 或 https）" "AI base URL (http or https)")"
    AI_BASE=$(trim "$PROMPT_REPLY")
    if valid_http_url "$AI_BASE"; then
      break
    fi
    prompt_invalid "地址需要以 http:// 或 https:// 开头。" "The address must begin with http:// or https://."
  done
  while true; do
    prompt_secret "AI API key"
    AI_KEY=$PROMPT_REPLY
    if [[ -n "$AI_KEY" ]]; then
      break
    fi
    prompt_invalid "API key 不能为空。" "API key is required."
  done
  while true; do
    prompt_line "$(ui_text "模型名" "Model name")"
    AI_MODEL=$(trim "$PROMPT_REPLY")
    if [[ -n "$AI_MODEL" ]]; then
      break
    fi
    prompt_invalid "模型名不能为空。" "A model name is required."
  done
}

parse_bool_env() {
  local raw
  raw=$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')
  raw=$(trim "$raw")
  case "$raw" in
    1|true|yes|on) printf 'true' ;;
    0|false|no|off) printf 'false' ;;
    *) return 1 ;;
  esac
}

normalize_test_user_val() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_TEST_USER=$(run_py normalize-test-user "$1" 2>"$err"); then
    TEST_ACCOUNT_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

normalize_test_email_val() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_TEST_EMAIL=$(run_py normalize-test-email "$1" 2>"$err"); then
    TEST_ACCOUNT_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

normalize_test_password_val() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_TEST_PASSWORD=$(run_py normalize-test-password "$1" 2>"$err"); then
    TEST_ACCOUNT_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

normalize_ssh_pubkey_val() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_SSH_PUBKEY=$(run_py normalize-ssh-pubkey "$1" "$PWD" 2>"$err"); then
    TEST_ACCOUNT_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

test_account_summary() {
  if [[ "${FEISHU_ENABLED:-0}" == 1 ]]; then
    ui_text "已禁用（飞书登录激活）" "disabled (Feishu active)"
  elif [[ "${TEST_ACCOUNT_ENABLED:-false}" == true ]]; then
    ui_text "启用 · ${TEST_USER} (/project push)" "enabled · ${TEST_USER} (/project push)"
  else
    ui_text "关闭" "disabled"
  fi
}

ssh_summary() {
  if [[ "${SSH_ENABLED:-false}" == true ]]; then
    if [[ "$MODE" == megaui ]]; then
      ui_text "启用 · 端口 ${SSH_PORT:-2222} (可 push)" "enabled · port ${SSH_PORT:-2222} (push + pull)"
    else
      ui_text "启用 · 端口 ${SSH_PORT:-2222} (仅只读)" "enabled · port ${SSH_PORT:-2222} (read-only)"
    fi
  else
    ui_text "关闭" "disabled"
  fi
}

test_password_label() {
  if [[ -n "${TEST_PASSWORD:-}" ]]; then
    ui_text "已自定义" "custom"
  else
    ui_text "自动生成" "auto-generated"
  fi
}

ssh_pubkey_label() {
  if [[ -n "${TEST_SSH_PUBKEY:-}" ]]; then
    ui_text "已配置" "configured"
  else
    ui_text "未设置（可选）" "not set (optional)"
  fi
}

edit_test_account() {
  if [[ "${FEISHU_ENABLED:-0}" == 1 ]]; then
    ui_info "当前配置启用了飞书登录，不使用默认测试账号。" "Feishu sign-in is active; default test account creation is disabled."
    return
  fi
  while true; do
    local status_label
    if [[ "${TEST_ACCOUNT_ENABLED:-false}" == true ]]; then
      status_label=$(ui_text "启用" "enabled")
    else
      status_label=$(ui_text "关闭" "disabled")
    fi
    setup_menu "$(ui_text "测试账号设置（非飞书模式，自动授予 /project push 权限）" "Test account settings (non-Feishu default with /project push)")" 0 \
      "$(ui_text "完成测试账号设置" "Done editing test account")" \
      "$(ui_text "状态  ·  $status_label" "Status  ·  $status_label")" \
      "$(ui_text "用户名  ·  $TEST_USER" "Username  ·  $TEST_USER")" \
      "$(ui_text "邮箱  ·  $TEST_EMAIL" "Email  ·  $TEST_EMAIL")" \
      "$(ui_text "密码  ·  $(test_password_label)" "Password  ·  $(test_password_label)")" \
      "$(ui_text "SSH 公钥  ·  $(ssh_pubkey_label)" "SSH public key  ·  $(ssh_pubkey_label)")"
    case "$MENU_CHOICE" in
      1) return ;;
      2)
        if [[ "${TEST_ACCOUNT_ENABLED:-false}" == true ]]; then
          TEST_ACCOUNT_ENABLED=false
        else
          TEST_ACCOUNT_ENABLED=true
        fi
        ;;
      3)
        while true; do
          prompt_default "$(ui_text "测试用户名（同时作为 Cedar 与 Git 用户名）" "Test username (Cedar & Git principal)")" "$TEST_USER"
          if normalize_test_user_val "$PROMPT_REPLY"; then
            TEST_USER=$NORMALIZED_TEST_USER
            break
          fi
          prompt_invalid "用户名无效：${TEST_ACCOUNT_ERROR}" "Invalid username: ${TEST_ACCOUNT_ERROR}"
        done
        ;;
      4)
        while true; do
          prompt_default "$(ui_text "测试账号邮箱" "Test account email")" "$TEST_EMAIL"
          if normalize_test_email_val "$PROMPT_REPLY"; then
            TEST_EMAIL=$NORMALIZED_TEST_EMAIL
            break
          fi
          prompt_invalid "邮箱无效：${TEST_ACCOUNT_ERROR}" "Invalid email: ${TEST_ACCOUNT_ERROR}"
        done
        ;;
      5)
        while true; do
          prompt_secret "$(ui_text "测试账号密码（至少 8 位，直接回车自动生成）" "Test account password (at least 8 chars; Enter to auto-generate)")"
          if normalize_test_password_val "$PROMPT_REPLY"; then
            TEST_PASSWORD=$NORMALIZED_TEST_PASSWORD
            break
          fi
          prompt_invalid "密码无效：${TEST_ACCOUNT_ERROR}" "Invalid password: ${TEST_ACCOUNT_ERROR}"
        done
        ;;
      6)
        while true; do
          prompt_line "$(ui_text "测试账号 SSH 公钥（输入 ~/.ssh/id_ed25519.pub 等文件路径或公钥内容；直接回车或输入 none 清除）" "SSH public key (path like ~/.ssh/id_ed25519.pub or raw key; Enter or none to clear)")"
          if normalize_ssh_pubkey_val "$PROMPT_REPLY"; then
            TEST_SSH_PUBKEY=$NORMALIZED_SSH_PUBKEY
            break
          fi
          prompt_invalid "SSH 公钥无效：${TEST_ACCOUNT_ERROR}" "Invalid SSH public key: ${TEST_ACCOUNT_ERROR}"
        done
        ;;
    esac
  done
}

edit_ssh() {
  if [[ "$MODE" == megaui ]]; then
    ui_note "说明：MegaUI 模式下开启 SSH 将通过 service multi 暴露 Git SSH 端口，支持 clone/fetch 与 Git SSH push。" \
      "Note: Enabling SSH in MegaUI mode runs service multi with SSH push (receive-pack) and clone/fetch."
  else
    ui_note "说明：storage-only 模式下开启 SSH 将通过 service multi 暴露 Git SSH 端口（仅支持 clone/fetch 只读，推送仍走 HTTP）。" \
      "Note: Enabling SSH in storage-only mode exposes read-only Git SSH (upload-pack only; pushes use HTTP)."
  fi
  while true; do
    local status_label
    if [[ "${SSH_ENABLED:-false}" == true ]]; then
      status_label=$(ui_text "启用" "enabled")
    else
      status_label=$(ui_text "关闭" "disabled")
    fi
    setup_menu "$(ui_text "Git SSH 服务配置" "Git SSH service settings")" 0 \
      "$(ui_text "完成 SSH 设置" "Done editing SSH settings")" \
      "$(ui_text "SSH 服务  ·  $status_label" "SSH service  ·  $status_label")" \
      "$(ui_text "SSH 端口  ·  $SSH_PORT" "SSH port  ·  $SSH_PORT")"
    case "$MENU_CHOICE" in
      1) return ;;
      2)
        if [[ "${SSH_ENABLED:-false}" == true ]]; then
          SSH_ENABLED=false
        else
          SSH_ENABLED=true
        fi
        ;;
      3)
        while true; do
          prompt_default "$(ui_text "SSH 端口（1024–65535）" "SSH port (1024-65535)")" "$SSH_PORT"
          if valid_port "$PROMPT_REPLY"; then
            SSH_PORT=$PROMPT_REPLY
            PREFERRED_SSH=$PROMPT_REPLY
            break
          fi
          prompt_invalid "端口需要是 1024–65535 的整数，不能有前导 0。" "Enter a port from 1024 to 65535 without leading zeros."
        done
        ;;
    esac
  done
}

apply_test_account_and_ssh_env_overrides() {
  local parsed
  if [[ -n "${MEGA2_TEST_USER:-}" ]]; then
    normalize_test_user_val "$MEGA2_TEST_USER" || die "MEGA2_TEST_USER: ${TEST_ACCOUNT_ERROR}"
    TEST_USER=$NORMALIZED_TEST_USER
  fi
  if [[ -n "${MEGA2_TEST_EMAIL:-}" ]]; then
    normalize_test_email_val "$MEGA2_TEST_EMAIL" || die "MEGA2_TEST_EMAIL: ${TEST_ACCOUNT_ERROR}"
    TEST_EMAIL=$NORMALIZED_TEST_EMAIL
  fi
  if [[ -n "${MEGA2_TEST_PASSWORD+x}" ]]; then
    normalize_test_password_val "$MEGA2_TEST_PASSWORD" || die "MEGA2_TEST_PASSWORD: ${TEST_ACCOUNT_ERROR}"
    TEST_PASSWORD=$NORMALIZED_TEST_PASSWORD
  fi
  if [[ -n "${MEGA2_TEST_SSH_PUBKEY+x}" ]]; then
    normalize_ssh_pubkey_val "$MEGA2_TEST_SSH_PUBKEY" || die "MEGA2_TEST_SSH_PUBKEY: ${TEST_ACCOUNT_ERROR}"
    TEST_SSH_PUBKEY=$NORMALIZED_SSH_PUBKEY
  fi
  if [[ -n "${MEGA2_TEST_ACCOUNT:-}" ]]; then
    parsed=$(parse_bool_env "$MEGA2_TEST_ACCOUNT") || die "$(ui_text "MEGA2_TEST_ACCOUNT 必须为 true 或 false。" "MEGA2_TEST_ACCOUNT must be true or false.")"
    TEST_ACCOUNT_ENABLED=$parsed
  fi
  if [[ "$MODE" != megaui || "${FEISHU_ENABLED:-0}" == 1 ]]; then
    TEST_ACCOUNT_ENABLED=false
  fi
  if [[ -n "${MEGA2_SSH_ENABLED:-}" ]]; then
    parsed=$(parse_bool_env "$MEGA2_SSH_ENABLED") || die "$(ui_text "MEGA2_SSH_ENABLED 必须为 true 或 false。" "MEGA2_SSH_ENABLED must be true or false.")"
    SSH_ENABLED=$parsed
  fi
  if [[ -n "${MEGA2_SSH_PORT:-}" ]]; then
    valid_port "$MEGA2_SSH_PORT" || die "$(ui_text "MEGA2_SSH_PORT 需要是 1024–65535 的整数。" "MEGA2_SSH_PORT must be an integer from 1024 to 65535.")"
    SSH_PORT=$MEGA2_SSH_PORT
    PREFERRED_SSH=$MEGA2_SSH_PORT
  fi
}

normalize_size_val() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_SIZE=$(run_py normalize-size "$1" 2>"$err"); then
    SIZE_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

# size_label <bytes>: 1073741824 -> 1 GiB
size_label() {
  local bytes="$1"
  if [[ ! "$bytes" =~ ^[0-9]+$ ]]; then printf '%s' "$bytes"
  elif [[ $((bytes % 1073741824)) == 0 ]]; then printf '%s GiB' $((bytes / 1073741824))
  elif [[ $((bytes % 1048576)) == 0 ]]; then printf '%s MiB' $((bytes / 1048576))
  else printf '%s B' "$bytes"; fi
}

ask_oci_max_upload() {
  ui_note "docker push 用一个请求上传一层，超过上限的层会被拒绝。请求体会缓存在内存中，请按可用内存设置，默认 1G。" \
    "docker push uploads each layer in one request; larger layers are rejected. The body is buffered in memory, so size it to the available RAM. Default: 1G."
  while true; do
    prompt_default "$(ui_text "单层镜像上限（如 1G、512M、4G）" "Largest image layer (for example 1G, 512M or 4G)")" "$(size_label "$OCI_MAX_UPLOAD")"
    if normalize_size_val "$PROMPT_REPLY"; then
      OCI_MAX_UPLOAD=$NORMALIZED_SIZE
      DL44_WIZARD_OCI_MAX_UPLOAD_EDITED=1
      return
    fi
    prompt_invalid "$SIZE_ERROR" "$SIZE_ERROR"
  done
}

choose_oci() {
  local selected=0
  [[ "$OCI_ENABLED" != false ]] || selected=1
  setup_menu "$(ui_text "是否启用 Mega2 OCI Registry（容器镜像仓库）？" "Enable Mega2 OCI Registry (container images)?")" "$selected" \
    "$(ui_text "启用  ·  单层上限 $(size_label "$OCI_MAX_UPLOAD")" "Enable  ·  layer limit $(size_label "$OCI_MAX_UPLOAD")")" \
    "$(ui_text "关闭" "Disable")" \
    "$(ui_text "启用并修改单层上限" "Enable and change the layer limit")"
  case "$MENU_CHOICE" in
    1) OCI_ENABLED=true; DL44_WIZARD_OCI_ENABLED_EDITED=1 ;;
    2) OCI_ENABLED=false; DL44_WIZARD_OCI_ENABLED_EDITED=1 ;;
    *) OCI_ENABLED=true; DL44_WIZARD_OCI_ENABLED_EDITED=1; ask_oci_max_upload ;;
  esac
}

normalize_volume_dir_val() {
  local err
  err=$(mktemp "${TMPDIR:-/tmp}/deploy-local-err.XXXXXX")
  if ! NORMALIZED_VOLUME_DIR=$(run_py normalize-volume-dir "$1" "$PWD" 2>"$err"); then
    VOLUME_ERROR=$(cat "$err")
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
}

has_custom_volume_dirs() {
  [[ -n "${VOL_DIR_RUSTFS:-}" || -n "${VOL_DIR_POSTGRES:-}" || -n "${VOL_DIR_REDIS:-}" || -n "${VOL_DIR_MEGA2:-}" ]]
}

volume_dir_conflict() {
  local candidate="$1" self_var="$2" pair name val existing cand_norm ex_norm cand_prefix ex_prefix
  [[ -n "$candidate" ]] || return 1
  cand_norm="${candidate%/}"
  cand_norm="${cand_norm:-/}"
  cand_prefix="${cand_norm%/}"
  for pair in "RustFS:VOL_DIR_RUSTFS" "PostgreSQL:VOL_DIR_POSTGRES" "Redis:VOL_DIR_REDIS" "Mega2:VOL_DIR_MEGA2"; do
    name=${pair%%:*}
    val=${pair#*:}
    [[ "$val" != "$self_var" ]] || continue
    existing="${!val:-}"
    [[ -n "$existing" ]] || continue
    ex_norm="${existing%/}"
    ex_norm="${ex_norm:-/}"
    ex_prefix="${ex_norm%/}"
    if [[ "$cand_norm" == "$ex_norm" || "$cand_norm" == "${ex_prefix}/"* || "$ex_norm" == "${cand_prefix}/"* ]]; then
      VOLUME_CONFLICT_NAME=$name
      return 0
    fi
    if [[ -n "${SCRIPT_RUNTIME_DIR:-}" && -f "${SCRIPT_RUNTIME_DIR}/deploy_local/py/compose_gen.py" ]]; then
      if dl06_run_compose_gen paths-overlap "$cand_norm" "$ex_norm" >/dev/null 2>&1; then
        VOLUME_CONFLICT_NAME=$name
        return 0
      fi
    fi
  done
  return 1
}

volume_dir_label() {
  local value="$1"
  if [[ -n "$value" ]]; then
    printf '%s' "$value"
  else
    ui_text "默认 Docker 命名卷" "Default Docker named volume"
  fi
}

ask_volume_dir() {
  local __var="$1" label="$2" current="${!1:-}" hint
  hint=$(ui_text "输入宿主机目录（直接回车保留当前设置，输入 default 恢复为 Docker 命名卷）" "Enter a host directory (press Enter to keep current, or type default for a Docker named volume)")
  ui_note "$hint" "$hint"
  while true; do
    prompt_default "$label" "$(volume_dir_label "$current")"
    if [[ "$PROMPT_REPLY" == "$(volume_dir_label "$current")" ]]; then
      return
    fi
    if ! normalize_volume_dir_val "$PROMPT_REPLY"; then
      prompt_invalid "目录无效：${VOLUME_ERROR}" "Invalid directory: ${VOLUME_ERROR}"
      continue
    fi
    if volume_dir_conflict "$NORMALIZED_VOLUME_DIR" "$__var"; then
      prompt_invalid "目录已被 ${VOLUME_CONFLICT_NAME} 使用，请为不同服务指定独立目录。" "This directory is already used by ${VOLUME_CONFLICT_NAME}; choose distinct directories per service."
      continue
    fi
    printf -v "$__var" '%s' "$NORMALIZED_VOLUME_DIR"
    return
  done
}

ask_shared_data_root() {
  local root_dir=""
  ui_note "将自动在该根目录下使用 rustfs、postgres、redis、mega2 子目录；输入 default 恢复全部为 Docker 命名卷。" "Subdirectories rustfs, postgres, redis and mega2 will be used under this root; type default to reset all to Docker named volumes."
  while true; do
    prompt_line "$(ui_text "数据卷宿主机根目录（直接回车取消）" "Host data root directory (Enter to cancel)")"
    local reply
    reply=$(trim "$PROMPT_REPLY")
    [[ -n "$reply" ]] || return
    if ! normalize_volume_dir_val "$reply"; then
      prompt_invalid "目录无效：${VOLUME_ERROR}" "Invalid directory: ${VOLUME_ERROR}"
      continue
    fi
    root_dir=$NORMALIZED_VOLUME_DIR
    if [[ -z "$root_dir" ]]; then
      VOL_DIR_RUSTFS=""
      VOL_DIR_POSTGRES=""
      VOL_DIR_REDIS=""
      VOL_DIR_MEGA2=""
      return
    fi
    if ! normalize_volume_dir_val "$root_dir/rustfs"; then prompt_invalid "目录无效：${VOLUME_ERROR}" "Invalid directory: ${VOLUME_ERROR}"; continue; fi
    local d_rustfs="$NORMALIZED_VOLUME_DIR"
    if ! normalize_volume_dir_val "$root_dir/postgres"; then prompt_invalid "目录无效：${VOLUME_ERROR}" "Invalid directory: ${VOLUME_ERROR}"; continue; fi
    local d_pg="$NORMALIZED_VOLUME_DIR"
    if ! normalize_volume_dir_val "$root_dir/redis"; then prompt_invalid "目录无效：${VOLUME_ERROR}" "Invalid directory: ${VOLUME_ERROR}"; continue; fi
    local d_redis="$NORMALIZED_VOLUME_DIR"
    if ! normalize_volume_dir_val "$root_dir/mega2"; then prompt_invalid "目录无效：${VOLUME_ERROR}" "Invalid directory: ${VOLUME_ERROR}"; continue; fi
    local d_mega2="$NORMALIZED_VOLUME_DIR"
    VOL_DIR_RUSTFS=$d_rustfs
    VOL_DIR_POSTGRES=$d_pg
    VOL_DIR_REDIS=$d_redis
    VOL_DIR_MEGA2=$d_mega2
    return
  done
}

edit_volume_dirs() {
  while true; do
    setup_menu "$(ui_text "数据卷宿主机目录（留空则使用默认 Docker 命名卷）" "Host volume directories (defaults to Docker named volumes)")" 0 \
      "$(ui_text "完成目录设置" "Done editing volume directories")" \
      "$(ui_text "统一设置数据根目录（自动划分 rustfs/postgres/redis/mega2）" "Set a shared data root directory (rustfs/postgres/redis/mega2)")" \
      "$(ui_text "RustFS 卷目录（/data）  ·  $(volume_dir_label "$VOL_DIR_RUSTFS")" "RustFS volume directory (/data)  ·  $(volume_dir_label "$VOL_DIR_RUSTFS")")" \
      "$(ui_text "PostgreSQL 卷目录（/var/lib/postgresql）  ·  $(volume_dir_label "$VOL_DIR_POSTGRES")" "PostgreSQL volume directory (/var/lib/postgresql)  ·  $(volume_dir_label "$VOL_DIR_POSTGRES")")" \
      "$(ui_text "Redis 卷目录（/data）  ·  $(volume_dir_label "$VOL_DIR_REDIS")" "Redis volume directory (/data)  ·  $(volume_dir_label "$VOL_DIR_REDIS")")" \
      "$(ui_text "Mega2 数据目录（/var/lib/mega2）  ·  $(volume_dir_label "$VOL_DIR_MEGA2")" "Mega2 data directory (/var/lib/mega2)  ·  $(volume_dir_label "$VOL_DIR_MEGA2")")" \
      "$(ui_text "全部恢复为默认 Docker 命名卷" "Reset all to Docker named volumes")"
    case "$MENU_CHOICE" in
      1) return ;;
      2) ask_shared_data_root ;;
      3) ask_volume_dir VOL_DIR_RUSTFS "$(ui_text "RustFS 卷宿主机目录（/data）" "RustFS host volume directory (/data)")" ;;
      4) ask_volume_dir VOL_DIR_POSTGRES "$(ui_text "PostgreSQL 卷宿主机目录（/var/lib/postgresql）" "PostgreSQL host volume directory (/var/lib/postgresql)")" ;;
      5) ask_volume_dir VOL_DIR_REDIS "$(ui_text "Redis 卷宿主机目录（/data）" "Redis host volume directory (/data)")" ;;
      6) ask_volume_dir VOL_DIR_MEGA2 "$(ui_text "Mega2 数据宿主机目录（/var/lib/mega2）" "Mega2 data host directory (/var/lib/mega2)")" ;;
      7)
        VOL_DIR_RUSTFS=""
        VOL_DIR_POSTGRES=""
        VOL_DIR_REDIS=""
        VOL_DIR_MEGA2=""
        ;;
    esac
  done
}

apply_volume_env_overrides() {
  local root="" pair env_name target_var val
  if [[ -n "${MEGA2_DATA_DIR:-}" ]]; then
    normalize_volume_dir_val "$MEGA2_DATA_DIR" || die "MEGA2_DATA_DIR: ${VOLUME_ERROR}"
    root=$NORMALIZED_VOLUME_DIR
    if [[ -n "$root" ]]; then
      normalize_volume_dir_val "$root/rustfs" || die "MEGA2_DATA_DIR/rustfs: ${VOLUME_ERROR}"
      VOL_DIR_RUSTFS=$NORMALIZED_VOLUME_DIR
      normalize_volume_dir_val "$root/postgres" || die "MEGA2_DATA_DIR/postgres: ${VOLUME_ERROR}"
      VOL_DIR_POSTGRES=$NORMALIZED_VOLUME_DIR
      normalize_volume_dir_val "$root/redis" || die "MEGA2_DATA_DIR/redis: ${VOLUME_ERROR}"
      VOL_DIR_REDIS=$NORMALIZED_VOLUME_DIR
      normalize_volume_dir_val "$root/mega2" || die "MEGA2_DATA_DIR/mega2: ${VOLUME_ERROR}"
      VOL_DIR_MEGA2=$NORMALIZED_VOLUME_DIR
    else
      VOL_DIR_RUSTFS=""; VOL_DIR_POSTGRES=""; VOL_DIR_REDIS=""; VOL_DIR_MEGA2=""
    fi
  fi
  for pair in \
    "MEGA2_RUSTFS_DIR:VOL_DIR_RUSTFS" \
    "MEGA2_POSTGRES_DIR:VOL_DIR_POSTGRES" \
    "MEGA2_REDIS_DIR:VOL_DIR_REDIS" \
    "MEGA2_MEGA2_DATA_DIR:VOL_DIR_MEGA2"
  do
    env_name=${pair%%:*}
    target_var=${pair#*:}
    if [[ -n "${!env_name+x}" ]]; then
      val=${!env_name}
      normalize_volume_dir_val "$val" || die "${env_name}: ${VOLUME_ERROR}"
      printf -v "$target_var" '%s' "$NORMALIZED_VOLUME_DIR"
    fi
  done
  for pair in \
    "RustFS:VOL_DIR_RUSTFS" \
    "PostgreSQL:VOL_DIR_POSTGRES" \
    "Redis:VOL_DIR_REDIS" \
    "Mega2:VOL_DIR_MEGA2"
  do
    target_var=${pair#*:}
    if volume_dir_conflict "${!target_var:-}" "$target_var"; then
      die "$(ui_text "环境变量指定的数据卷目录重复（与 ${VOLUME_CONFLICT_NAME} 冲突）：${!target_var}" "Duplicate volume directory configured in environment (conflicts with ${VOLUME_CONFLICT_NAME}): ${!target_var}")"
    fi
  done
}

prepare_host_volume_dirs() {
  has_custom_volume_dirs || return 0
  # Only the held-inode probe may create or repair an exclusive directory.
  if [[ "${DL10_OWNERSHIP_PROBED:-}" != 1 ]]; then
    die "$(ui_text "数据目录尚未通过写入检查，已停止。" "Host volume write probe required before startup.")"
    return 2
  fi
}

confirm_wipe() {
  ui_warn "清空会删掉这个项目的数据库、对象存储和 mega2 仓库数据。" "Wiping deletes the database, object storage and Mega2 repository data for this project."
  if has_custom_volume_dirs; then
    ui_note "注意：docker compose down -v 只删除 Docker 命名卷，不会删除自定义宿主机目录中的文件。" "Note: docker compose down -v only removes Docker named volumes and preserves files in custom host directories."
  fi
  prompt_line "$(ui_text "输入 wipe 确认清空" "Type wipe to confirm deletion")"
  [[ "$(trim "$PROMPT_REPLY")" == wipe ]]
}

inspect_existing_project() {
  local ids labeled volume
  ids=$(dl_docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")
  RECREATE=0
  if [[ -n "$ids" ]]; then RECREATE=1; fi
  labeled=$(dl_docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")
  VOLUME_ACTION=create
  if [[ -n "$labeled" ]]; then VOLUME_ACTION=keep; return; fi
  for volume in mega2-postgres mega2-redis mega2-rustfs mega2-data; do
    if dl_docker volume inspect "${PROJECT}_$volume" >/dev/null 2>&1; then VOLUME_ACTION=keep; return; fi
  done
}

edit_volumes() {
  if [[ "$VOLUME_ACTION" == create ]]; then
    edit_volume_dirs
    return
  fi
  while true; do
    setup_menu "$(ui_text "已有数据卷" "Existing volumes")" 0 \
      "$(ui_text "保留现有数据" "Keep existing data")" \
      "!$(ui_text "清空并重新初始化" "Wipe and reinitialize")" \
      "$(ui_text "配置宿主机数据卷目录（RustFS / PostgreSQL / Redis / Mega2）" "Configure host volume directories (RustFS / PostgreSQL / Redis / Mega2)")"
    case "$MENU_CHOICE" in
      1)
        VOLUME_ACTION=keep
        ADMIN_LIST=$SAVED_ADMIN_LIST
        return ;;
      2)
        if confirm_wipe; then
          VOLUME_ACTION=wipe
        else
          VOLUME_ACTION=keep
          ADMIN_LIST=$SAVED_ADMIN_LIST
        fi
        return ;;
      3)
        edit_volume_dirs ;;
    esac
  done
}

ask_cedar_admins() {
  if [[ "$VOLUME_ACTION" == keep ]]; then
    ui_info "保留数据卷时沿用现有 Cedar 管理员。" "Keeping existing volumes also keeps the current Cedar administrators."
    return
  fi
  while true; do
    prompt_default "$(ui_text "Cedar 初始写入管理员（逗号分隔）" "Initial Cedar write administrators (comma-separated)")" "$ADMIN_LIST"
    if normalize_admins "$PROMPT_REPLY"; then return; fi
    prompt_invalid "名单无效：$ADMIN_ERROR" "Invalid list: $ADMIN_ERROR"
  done
}

pid_is_ours() {
  local pid="$1" guard=0 ppid root
  while [[ "$guard" -lt 30 ]]; do
    for root in $OUR_PIDS; do
      if [[ "$pid" == "$root" ]]; then
        return 0
      fi
    done
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    if [[ "$pid" -le 1 ]]; then
      return 1
    fi
    ppid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d '[:space:]' || true)
    if [[ -z "$ppid" || "$ppid" == "$pid" ]]; then
      return 1
    fi
    pid=$ppid
    guard=$((guard + 1))
  done
  return 1
}

collect_listeners() {
  local port="$1" line pid="" name="" has_tool=0
  LISTENER_INFO=""
  LISTENER_SCAN_LIVE=1
  if command -v lsof >/dev/null 2>&1; then
    has_tool=1
    while IFS= read -r line; do
      case "$line" in
        p*) pid=${line#p} ;;
        c*)
          name=${line#c}
          LISTENER_INFO="${LISTENER_INFO}${pid} ${name}"$'\n'
          ;;
      esac
    done < <(lsof -nP -iTCP:"$port" -sTCP:LISTEN -Fpc 2>/dev/null || true)
    if [[ -n "$LISTENER_INFO" ]]; then
      return
    fi
  fi
  if command -v ss >/dev/null 2>&1; then
    has_tool=1
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      pid=$(sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' <<< "$line")
      name=$(sed -n 's/.*users:(("\([^"]*\)".*/\1/p' <<< "$line")
      if [[ -z "$pid" ]]; then
        pid=0
        name=${name:-$(ui_text "未知进程" "unknown process")}
      fi
      LISTENER_INFO="${LISTENER_INFO}${pid} ${name}"$'\n'
    done < <(ss -H -ltnp "sport = :${port}" 2>/dev/null || true)
    return
  fi
  if [[ "$has_tool" -eq 1 ]]; then
    return
  fi
  if [[ -n "${TMP_DIR:-}" ]] && declare -F dl83_check_port >/dev/null 2>&1; then
    return
  fi
  die "$(ui_text "无法检查端口占用：需要 lsof 或 ss。" "Checking port availability requires lsof or ss.")"
}

port_is_available() {
  local port="$1" bind_ip="${2:-127.0.0.1}" pid name blockers="" chk_out="" chk_rc=0
  PORT_BLOCKER=""
  PORT_CHECK_FATAL=0
  LISTENER_SCAN_LIVE=0
  collect_listeners "$port"
  if [[ -z "$LISTENER_INFO" && "$LISTENER_SCAN_LIVE" -eq 0 ]]; then
    return 0
  fi
  if [[ -n "${TMP_DIR:-}" ]] && declare -F dl83_check_port >/dev/null 2>&1; then
    if chk_out=$(dl83_check_port "$bind_ip" "$port" 2>/dev/null); then
      chk_rc=0
    else
      chk_rc=$?
    fi
    case "$chk_rc" in
      0) return 0 ;;
      4)
        ui_warn \
          "端口 ${port} 的现有进程归属暂未能通过非特权检查确认，保留原端口并在启动前严格复核。" \
          "Ownership of existing listener on port ${port} could not be confirmed interactively; keeping selection for strict pre-start verification."
        return 0
        ;;
      3)
        PORT_CHECK_FATAL=1
        PORT_BLOCKER=$(ui_text "绑定地址不可用 (${bind_ip})" "bind address unavailable (${bind_ip})")
        return 1
        ;;
      2)
        if [[ "$chk_out" != "occupied" && "$chk_out" != "probe_error" ]]; then
          PORT_CHECK_FATAL=1
          PORT_BLOCKER=$(ui_text "无效绑定地址 (${bind_ip})" "invalid bind address (${bind_ip})")
          return 1
        fi
        while IFS= read -r pid name; do
          [[ -z "${pid:-}" ]] && continue
          if [[ "$pid" != 0 ]] && pid_is_ours "$pid"; then
            continue
          fi
          blockers="$(ui_text "${blockers}${name:-进程 ${pid}} " "${blockers}${name:-process ${pid}} ")"
        done <<< "$LISTENER_INFO"
        PORT_BLOCKER=$(trim "${blockers:-${bind_ip}:${port}}")
        return 1
        ;;
      *)
        while IFS= read -r pid name; do
          [[ -z "${pid:-}" ]] && continue
          if [[ "$pid" != 0 ]] && pid_is_ours "$pid"; then
            continue
          fi
          blockers="$(ui_text "${blockers}${name:-进程 ${pid}} " "${blockers}${name:-process ${pid}} ")"
        done <<< "$LISTENER_INFO"
        PORT_BLOCKER=$(trim "${blockers:-${bind_ip}:${port}}")
        return 1
        ;;
    esac
  fi
  case "$OUR_PORTS" in
    *" ${port} "*) return 0 ;;
  esac
  if [[ -z "$LISTENER_INFO" ]]; then
    return 0
  fi
  while IFS= read -r pid name; do
    [[ -z "${pid:-}" ]] && continue
    if [[ "$pid" != 0 ]] && pid_is_ours "$pid"; then
      continue
    fi
    blockers="$(ui_text "${blockers}${name:-进程 ${pid}} " "${blockers}${name:-process ${pid}} ")"
  done <<< "$LISTENER_INFO"
  if [[ -z "$blockers" ]]; then
    return 0
  fi
  PORT_BLOCKER=$(trim "$blockers")
  return 1
}

dl83_norm_bind_ip() {
  local raw="${1:-127.0.0.1}"
  raw=${raw#[}
  raw=${raw%]}
  if [[ -z "$raw" || "$raw" == "*" ]]; then
    raw="0.0.0.0"
  fi
  printf '%s' "$raw"
}

dl83_is_wildcard_bind() {
  case "${1:-}" in
    ""|"0.0.0.0"|"::"|"[::]"|"*") return 0 ;;
    *) return 1 ;;
  esac
}

dl83_bindings_overlap() {
  local ip_a port_a ip_b port_b
  ip_a=$(dl83_norm_bind_ip "${1:-0.0.0.0}")
  port_a="$2"
  ip_b=$(dl83_norm_bind_ip "${3:-127.0.0.1}")
  port_b="$4"
  [[ "$port_a" == "$port_b" ]] || return 1
  if [[ "$ip_a" == "$ip_b" ]] || dl83_is_wildcard_bind "$ip_a" || dl83_is_wildcard_bind "$ip_b"; then
    return 0
  fi
  return 1
}

port_taken() {
  local port="$1" bind_ip="${2:-127.0.0.1}" entry entry_ip entry_port
  for entry in ${TAKEN_PORTS:-}; do
    [[ -n "$entry" ]] || continue
    if [[ "$entry" == *:* ]]; then
      entry_port=${entry##*:}
      entry_ip=${entry%:*}
    else
      entry_port=$entry
      entry_ip="0.0.0.0"
    fi
    if dl83_bindings_overlap "$entry_ip" "$entry_port" "$bind_ip" "$port"; then
      return 0
    fi
  done
  return 1
}

mark_taken() {
  local port="$1" bind_ip
  bind_ip=$(dl83_norm_bind_ip "${2:-127.0.0.1}")
  TAKEN_PORTS="${TAKEN_PORTS}${bind_ip}:${port} "
}

load_our_runtime() {
  local text line
  OUR_PIDS=" "
  OUR_PORTS=" "
  if [[ "$RECREATE" != 1 ]]; then
    return 0
  fi
  if ! text=$(dl_engine_pinned run_py running-ports "$PROJECT" 2>"$TMP_DIR/ports.err"); then
    cat "$TMP_DIR/ports.err" >&2
    die "$(ui_text "无法读取项目 ${PROJECT} 的容器端口。" "Cannot read container ports for project ${PROJECT}.")"
  fi
  while IFS= read -r line; do
    case "$line" in
      pid\ *) OUR_PIDS="${OUR_PIDS}${line#pid } " ;;
      port\ *) OUR_PORTS="${OUR_PORTS}${line#port } " ;;
      "") ;;
      *) die "$(ui_text "无法读取容器端口信息。" "Cannot read container port information.")" ;;
    esac
  done <<< "$text"
}

ask_new_port() {
  local label="$1" suggested="${2:-}" bind_ip="${3:-127.0.0.1}" reply
  while true; do
    if [[ -n "$suggested" ]]; then
      prompt_default "$(ui_text "${label} 请输入新的空闲端口（1024–65535）" "${label}: enter an available port (1024–65535)")" "$suggested"
    else
      prompt_line "$(ui_text "${label} 请输入新的空闲端口（1024–65535）" "${label}: enter an available port (1024–65535)")"
    fi
    reply=$(trim "$PROMPT_REPLY")
    if [[ -z "$reply" ]]; then
      prompt_invalid "必须输入一个端口。" "A port is required."
      continue
    fi
    if ! valid_port "$reply"; then
      prompt_invalid "端口需要是 1024–65535 的整数，不能有前导 0。" "Enter a port from 1024 to 65535 without leading zeros."
      continue
    fi
    if port_taken "$reply" "$bind_ip"; then
      prompt_invalid "端口 ${reply} 已经选过。" "Port ${reply} was already selected."
      continue
    fi
    if ! port_is_available "$reply" "$bind_ip"; then
      prompt_invalid "端口 ${reply} 已被占用（${PORT_BLOCKER}）。" "Port ${reply} is in use (${PORT_BLOCKER})."
      continue
    fi
    printf '%s\n' "$reply"
    return
  done
}

choose_port() {
  local __var="$1" port="$2" label="$3" bind_ip="${4:-127.0.0.1}" fixed="${5:-0}" role_key="${6:-}" replacement="" suggested=""
  local key_zh="${role_key:+（${role_key}）}" key_en="${role_key:+ (${role_key})}"
  if ! valid_port "$port"; then
    die "$(ui_text "${label}${key_zh} 在 Compose 文件里的端口 ${port} 不在 1024–65535。" "The Compose port ${port} for ${label}${key_en} is outside 1024–65535.")"
  fi
  if port_taken "$port" "$bind_ip"; then
    if [[ "$fixed" == 1 ]]; then
      die "$(ui_text "${label}${key_zh} 的端口 ${port} 已固定在 Compose 命令覆写中，并与本栈另一个服务冲突。" "Port ${port} for ${label}${key_en} is fixed by a Compose command override and conflicts with another service in this stack.")"
    fi
    ui_warn "${label}${key_zh} 的端口 ${port} 已经分给本栈的另一个服务。" "Port ${port} for ${label}${key_en} is assigned to another service in this stack."
    suggested=$(dl83_suggest_port "$bind_ip" "$port" 2>/dev/null || true)
    replacement=$(ask_new_port "$label" "$suggested" "$bind_ip")
    port=$replacement
  elif ! port_is_available "$port" "$bind_ip"; then
    if [[ "${PORT_CHECK_FATAL:-0}" == 1 ]]; then
      die "$(ui_text "${label}${key_zh} 的端口 ${port} 无法绑定（${PORT_BLOCKER}）。" "Port ${port} for ${label}${key_en} cannot bind (${PORT_BLOCKER}).")"
    fi
    if [[ "$fixed" == 1 ]]; then
      die "$(ui_text "${label}${key_zh} 的端口 ${port} 已固定在 Compose 命令覆写中，但当前不可用（${PORT_BLOCKER}）。" "Port ${port} for ${label}${key_en} is fixed by a Compose command override and is unavailable (${PORT_BLOCKER}).")"
    fi
    ui_warn "${label}${key_zh} 的端口 ${port} 已被占用（${PORT_BLOCKER}）。" "Port ${port} for ${label}${key_en} is in use (${PORT_BLOCKER})."
    suggested=$(dl83_suggest_port "$bind_ip" "$port" 2>/dev/null || true)
    replacement=$(ask_new_port "$label" "$suggested" "$bind_ip")
    port=$replacement
  fi
  mark_taken "$port" "$bind_ip"
  printf -v "$__var" '%s' "$port"
}

assign_ports() {
  local text line role port bind_ip fixed source="$TMP_DIR/config.json" seen_roles=" "
  local -a extract_args=(--with-meta)
  [[ "${SSH_ENABLED:-false}" != true ]] || extract_args+=(--ssh-enabled)
  [[ ! -f "$TMP_DIR/previous.json" ]] || source="$TMP_DIR/previous.json"
  TAKEN_PORTS=" "
  DL83_ACTIVE_PORT_ROLES=""
  DL83_ACTIVE_PORT_ROLES_SET=1
  load_our_runtime
  if ! text=$(run_py extract-ports "${extract_args[@]}" "$source" "$PLATFORM" "$MODE" 2>"$TMP_DIR/extract.err"); then
    cat "$TMP_DIR/extract.err" >&2
    die "$(ui_text "无法从 Compose 文件读取端口。" "Cannot read ports from the Compose file.")"
  fi
  while IFS=' ' read -r role port bind_ip fixed || [[ -n "${role:-}" ]]; do
    [[ -z "$role" ]] && continue
    bind_ip="${bind_ip:-127.0.0.1}"
    fixed="${fixed:-0}"
    case "$role" in
      mega2)
        seen_roles="${seen_roles}mega2 "
        DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.mega2_http "
        if [[ "$fixed" == 1 && -n "${PORT_MEGA2:-}" && "$PORT_MEGA2" != "$port" ]]; then
          die "$(ui_text "无法将 mega2（ports.mega2_http）端口修改为 ${PORT_MEGA2}：Compose 命令覆写已将端口固定为 ${port}。" "Cannot override mega2 (ports.mega2_http) port to ${PORT_MEGA2}: Compose command wrapper fixes it at ${port}.")"
        fi
        choose_port PORT_MEGA2 "${PORT_MEGA2:-$port}" "mega2 API" "$bind_ip" "$fixed" "ports.mega2_http"
        ;;
      web)
        seen_roles="${seen_roles}web "
        DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.web "
        if [[ "$fixed" == 1 && -n "${PORT_WEB:-}" && "$PORT_WEB" != "$port" ]]; then
          die "$(ui_text "无法将网页（ports.web）端口修改为 ${PORT_WEB}：Compose 命令覆写已将端口固定为 ${port}。" "Cannot override web (ports.web) port to ${PORT_WEB}: Compose command wrapper fixes it at ${port}.")"
        fi
        choose_port PORT_WEB "${PORT_WEB:-$port}" "$(ui_text "网页" "Web")" "$bind_ip" "$fixed" "ports.web"
        ;;
      collab)
        seen_roles="${seen_roles}collab "
        DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.collab "
        if [[ "$fixed" == 1 && -n "${PORT_COLLAB:-}" && "$PORT_COLLAB" != "$port" ]]; then
          die "$(ui_text "无法将协作（ports.collab）端口修改为 ${PORT_COLLAB}：Compose 命令覆写已将端口固定为 ${port}。" "Cannot override collaboration (ports.collab) port to ${PORT_COLLAB}: Compose command wrapper fixes it at ${port}.")"
        fi
        choose_port PORT_COLLAB "${PORT_COLLAB:-$port}" "$(ui_text "协作" "Collaboration")" "$bind_ip" "$fixed" "ports.collab"
        ;;
      postgres)
        seen_roles="${seen_roles}postgres "
        DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.postgres "
        choose_port PORT_POSTGRES "${PORT_POSTGRES:-$port}" "Postgres" "$bind_ip" "$fixed" "ports.postgres"
        ;;
      redis)
        seen_roles="${seen_roles}redis "
        DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.redis "
        choose_port PORT_REDIS "${PORT_REDIS:-$port}" "Redis" "$bind_ip" "$fixed" "ports.redis"
        ;;
      rustfs)
        seen_roles="${seen_roles}rustfs "
        DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.rustfs_api "
        choose_port PORT_RUSTFS "${PORT_RUSTFS:-$port}" "RustFS" "$bind_ip" "$fixed" "ports.rustfs_api"
        ;;
      *) die "$(ui_text "无法识别的端口角色：${role}" "Unknown port role: ${role}")" ;;
    esac
  done <<< "$text"
  if [[ "$seen_roles" != *" mega2 "* ]]; then
    die "$(ui_text "Compose 文件未发布 mega2 HTTP API 端口（ports.mega2_http），安装器无法进行健康检查。" "The Compose file does not publish the mega2 HTTP API port (ports.mega2_http), which is required for health checks.")"
  fi
  [[ "$seen_roles" == *" web "* ]] || PORT_WEB=""
  [[ "$seen_roles" == *" collab "* ]] || PORT_COLLAB=""
  [[ "$seen_roles" == *" postgres "* ]] || PORT_POSTGRES=""
  [[ "$seen_roles" == *" redis "* ]] || PORT_REDIS=""
  [[ "$seen_roles" == *" rustfs "* ]] || PORT_RUSTFS=""
  PORT_SSH=""
  if [[ "${SSH_ENABLED:-false}" == true ]]; then
    DL83_ACTIVE_PORT_ROLES="${DL83_ACTIVE_PORT_ROLES}ports.mega2_ssh "
    if [[ "${ACCESS:-local}" == external ]]; then
      local ssh_internal=12222
      if [[ "${SSH_PORT:-2222}" == 12222 || "${PREFERRED_SSH:-2222}" == 12222 ]]; then
        ssh_internal=12223
      fi
      choose_port PORT_SSH "$ssh_internal" "$(ui_text "mega2 SSH（内部）" "mega2 SSH (internal)")" "127.0.0.1" "0" "ports.mega2_ssh"
    else
      choose_port PORT_SSH "${SSH_PORT:-2222}" "mega2 SSH" "127.0.0.1" "0" "ports.mega2_ssh"
      SSH_PORT=$PORT_SSH
    fi
  fi
}

dl83_role_endpoint_active() {
  local role_key="$1" port_val="$2"
  [[ -n "${port_val:-}" ]] || return 1
  if [[ "${DL83_ACTIVE_PORT_ROLES_SET:-0}" == 1 ]]; then
    [[ " ${DL83_ACTIVE_PORT_ROLES:-} " == *" ${role_key} "* ]] || return 1
  fi
  return 0
}

dl83_require_active_endpoints() {
  if ! dl83_role_endpoint_active "ports.mega2_http" "${PORT_MEGA2:-}"; then
    die "$(ui_text "缺少必需的 mega2 HTTP API 端口（ports.mega2_http），无法执行健康检查。未启动，也未删除数据卷。" "Missing required mega2 HTTP API port (ports.mega2_http) for health checks. Services were not started and volumes were preserved.")"
  fi
  if [[ "$MODE" == megaui && "$ACCESS" == external ]]; then
    if ! dl83_role_endpoint_active "ports.web" "${PORT_WEB:-}"; then
      die "$(ui_text "外部访问模式下的 MegaUI 需要已发布的网页端口（ports.web）。未启动，也未删除数据卷。" "MegaUI with external access requires a published Web port (ports.web). Services were not started and volumes were preserved.")"
    fi
    if ! dl83_role_endpoint_active "ports.collab" "${PORT_COLLAB:-}"; then
      die "$(ui_text "外部访问模式下的 MegaUI 需要已发布的协作端口（ports.collab）。未启动，也未删除数据卷。" "MegaUI with external access requires a published collaboration port (ports.collab). Services were not started and volumes were preserved.")"
    fi
  fi
  if [[ "$MODE" == megaui && "${FEISHU_ENABLED:-0}" == 0 && "${TEST_ACCOUNT_ENABLED:-false}" == true ]]; then
    if ! dl83_role_endpoint_active "ports.web" "${PORT_WEB:-}"; then
      die "$(ui_text "启用默认测试账号需要已发布的网页端口（ports.web）。未启动，也未删除数据卷。" "Provisioning the default test account requires a published Web port (ports.web). Services were not started and volumes were preserved.")"
    fi
  fi
}

print_details() {
  dl26_resolve_wizard_images || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
  local -a cells
  local host="${DOMAIN:-$BIND_IP}" platform="Linux" data
  [[ "$HOST_OS" != macos ]] || platform="macOS（OrbStack）"
  [[ "$HOST_OS" != macos || "${MEGA2_DEPLOY_LANG:-zh}" != en ]] || platform="macOS (OrbStack)"
  case "$VOLUME_ACTION" in
    keep) data=$(ui_text "保留" "keep") ;;
    wipe) data=$(ui_text "清空后重建" "wipe and recreate") ;;
    *) data=$(ui_text "新建" "create") ;;
  esac
  cells=(
    "#$(ui_text "部署" "Deployment")" ""
    "$(ui_text "项目" "Project")" "$PROJECT"
    "$(ui_text "文件" "File")" "${DISPLAY_COMPOSE_FILE:-${COMPOSE_FILE}}"
    "$(ui_text "覆盖" "Override")" "$OVERRIDE_FILE"
    "$(ui_text "系统" "Platform")" "$platform"
  )
  if [[ "$MODE" == megaui ]]; then
    cells+=("$(ui_text "模式" "Mode")" "MegaUI"
      "$(ui_text "mega2 镜像" "Mega2 image")" "$DL26_RESOLVED_IMAGE_MEGA2"
      "$(ui_text "网页镜像" "Web image")" "$DL26_RESOLVED_IMAGE_WEB"
      "$(ui_text "数据库初始化镜像" "Database initialization image")" "$DL26_RESOLVED_IMAGE_DBINIT"
      "$(ui_text "协作镜像" "Collaboration image")" "$DL26_RESOLVED_IMAGE_COLLAB")
  else
    cells+=("$(ui_text "模式" "Mode")" "storage-only" "$(ui_text "mega2 镜像" "Mega2 image")" "$DL26_RESOLVED_IMAGE_MEGA2")
  fi
  if [[ -n "${DL26_RESOLVED_IMAGE_TAG:-}" ]]; then
    if [[ "${DL26_RESOLVED_DIGEST_STRIPPED:-0}" == 1 ]]; then
      cells+=("$(ui_text "全局镜像标签" "Global image tag")" "warn:${DL26_RESOLVED_IMAGE_TAG} ($(ui_text "覆盖镜像标签并移除摘要：${DL26_RESOLVED_DIGEST_SERVICES}" "overrides tags and strips @sha256 digests: ${DL26_RESOLVED_DIGEST_SERVICES}"))")
    else
      cells+=("$(ui_text "全局镜像标签" "Global image tag")" "${DL26_RESOLVED_IMAGE_TAG} ($(ui_text "覆盖镜像标签" "overrides individual tags"))")
    fi
  fi
  cells+=("$(ui_text "镜像拉取策略" "Image pull policy")" "$DEPLOY_PULL_POLICY"
    "OCI Registry" "$(state_cell "$OCI_ENABLED" "$(if [[ "$OCI_ENABLED" == true ]]; then ui_text "启用" "enabled"; else ui_text "关闭" "disabled"; fi)")")
  if [[ "$OCI_ENABLED" == true ]]; then
    cells+=("$(ui_text "OCI 单层上限" "OCI layer limit")" "$(ui_text "$(size_label "$OCI_MAX_UPLOAD")（${OCI_MAX_UPLOAD} 字节）" "$(size_label "$OCI_MAX_UPLOAD") (${OCI_MAX_UPLOAD} bytes)")")
  fi
  cells+=("#$(ui_text "数据" "Data")" ""
    "$(ui_text "数据卷" "Volumes")" "$data"
    "$(ui_text "RustFS 卷目录" "RustFS volume dir")" "$(volume_dir_label "${VOL_DIR_RUSTFS:-}")"
    "$(ui_text "PostgreSQL 卷目录" "PostgreSQL volume dir")" "$(volume_dir_label "${VOL_DIR_POSTGRES:-}")"
    "$(ui_text "Redis 卷目录" "Redis volume dir")" "$(volume_dir_label "${VOL_DIR_REDIS:-}")"
    "$(ui_text "Mega2 数据目录" "Mega2 data dir")" "$(volume_dir_label "${VOL_DIR_MEGA2:-}")"
    "#$(ui_text "端口" "Ports")" ""
    "$(ui_text "mega2 端口" "Mega2 port")" "$PORT_MEGA2")
  if [[ "$MODE" == megaui ]]; then
    if dl83_role_endpoint_active "ports.web" "${PORT_WEB:-}"; then
      cells+=("$(ui_text "网页端口" "Web port")" "$PORT_WEB")
    fi
    if dl83_role_endpoint_active "ports.collab" "${PORT_COLLAB:-}"; then
      cells+=("$(ui_text "协作端口" "Collaboration port")" "$PORT_COLLAB")
    fi
  fi
  if [[ "$PLATFORM" == linux ]]; then
    if [[ -n "${PORT_POSTGRES:-}" ]]; then cells+=("$(ui_text "Postgres 端口" "Postgres port")" "$PORT_POSTGRES"); fi
    if [[ -n "${PORT_REDIS:-}" ]]; then cells+=("$(ui_text "Redis 端口" "Redis port")" "$PORT_REDIS"); fi
    if [[ -n "${PORT_RUSTFS:-}" ]]; then cells+=("$(ui_text "RustFS 端口" "RustFS port")" "$PORT_RUSTFS"); fi
  fi
  cells+=("Git SSH" "$(state_cell "${SSH_ENABLED:-false}" "$(ssh_summary)")" "#$(ui_text "应用" "Application")" "")
  if [[ "$MODE" == storage ]]; then
    cells+=("$(ui_text "Cedar 写入管理员" "Cedar write administrators")" "$ADMIN_LIST")
  else
    cells+=("$(ui_text "项目名称" "Project name")" "${SITE_NAME:-Mega}"
      "$(ui_text "默认测试账号" "Default test account")" "$(state_cell "${TEST_ACCOUNT_ENABLED:-false}" "$(test_account_summary)")")
    if [[ "${TEST_ACCOUNT_ENABLED:-false}" == true ]]; then
      cells+=("" "dim:${TEST_USER} / ${TEST_EMAIL} / /project push")
    fi
    cells+=("Google" "$(configured_cell "$GOOGLE_ID")"
      "GitHub" "$(configured_cell "$GITHUB_ID")")
    if [[ "$EMAIL_PROVIDER" == smtp ]]; then
      cells+=("$(ui_text "邮件" "Email")" "$(ui_text "smtp ${SMTP_HOST}:${SMTP_PORT}，发件人 ${EMAIL_FROM}" "smtp ${SMTP_HOST}:${SMTP_PORT}, sender ${EMAIL_FROM}")")
    else
      cells+=("$(ui_text "邮件" "Email")" "$(ui_text "${EMAIL_PROVIDER}，发件人 ${EMAIL_FROM}" "${EMAIL_PROVIDER}, sender ${EMAIL_FROM}")")
    fi
    if [[ -n "$ADMIN_EMAILS" ]]; then
      cells+=("$(ui_text "系统管理员邮箱" "System administrator emails")" "$ADMIN_EMAILS"
        "" "dim:$(ui_text "使用这些邮箱登录自动设为管理员，无需邮件激活" "These accounts become admins on sign-in without email activation")")
    else
      cells+=("$(ui_text "系统管理员邮箱" "System administrator emails")" "off:$(ui_text "未设置（后续新增管理员需邮件验证激活）" "none (new administrators require email verification)")")
    fi
    if [[ -n "$AI_BASE" ]]; then
      cells+=("AI" "on:$(ui_text "已设置，模型 ${AI_MODEL}" "configured, model ${AI_MODEL}")")
    else
      cells+=("AI" "off:$(ui_text "未设置" "not configured")")
    fi
  fi
  cells+=("#$(ui_text "访问" "Access")" "")
  if [[ "$ACCESS" == external ]]; then
    cells+=("$(ui_text "网关镜像" "Gateway image")" "$DL26_RESOLVED_GATEWAY_IMAGE"
      "$(ui_text "访问范围" "Access")" "$(ui_text "其他设备，仅 Nginx 监听 $BIND_IP" "other devices, only Nginx listens on $BIND_IP")")
    [[ -z "$GW_WEB" ]] || cells+=("$(ui_text "网页" "Web")" "url:https://${host}:$GW_WEB/en/signin")
    cells+=("Git/API" "url:https://${host}:$GW_GIT" "$(ui_text "对象 API" "Object API")" "url:https://${host}:$GW_S3")
    [[ -z "${GW_SSH:-}" ]] || cells+=("Git SSH" "url:ssh://git@${host}:$GW_SSH")
    if [[ "$(dl29_preview_tls_mode)" == "custom" ]]; then
      cells+=("TLS" "$(ui_text "自备证书 · 客户端使用系统信任或指定 CA" "supplied certificate; clients use system trust or the specified CA")")
    else
      cells+=("TLS" "$(ui_text "本地 CA 签发 · 客户端需导入 CA" "clients must trust the local CA")")
    fi
    if [[ "$MODE" == storage ]]; then
      cells+=("$(ui_text "写入" "Writes")" "$(ui_text "trunk + token" "trunk with token")")
    else
      cells+=("$(ui_text "写入" "Writes")" "$(ui_text "review + 用户授权" "review with user authorization")")
    fi
  else
    cells+=("$(ui_text "访问范围" "Access")" "$(ui_text "仅此设备" "this device only")")
  fi
  tui_panel info "$(ui_text "配置明细" "Configuration details")" "${cells[@]}"
}

# Redacting task runner; replaces the sh_00_base.sh version. Keep it above
# apply_stack: sh_40_ops.sh wraps tui_run with the write guard as soon as
# apply_stack exists, and a later definition would drop that guard.
tui_run() {
  if [[ -z "${TUI_LOG:-}" || "${TUI_LOG:-}" == "/dev/null" ]]; then
    "$@" </dev/null >/dev/null 2>&1
    return $?
  fi
  if [[ "${1:-}" == run_py || "${1:-}" == dl_credentials ]]; then
    make_py_runtime
  fi
  dl28_refresh_secret_cache
  local -a ps
  "$@" </dev/null 2>&1 | dl28_redact_stream >>"$TUI_LOG" && ps=("${PIPESTATUS[@]}") || ps=("${PIPESTATUS[@]}")
  return "${ps[0]:-1}"
}

# Populate the caller's array in the exact order used by Compose.
_dl15_compose_files() {
  local item
  files=("${DL26_VERIFIED_COMPOSE_FILE:-$COMPOSE_FILE}")
  for item in "${EXTRA_COMPOSE_FILE:-}" "${ACTIVE_GATEWAY:-}" "${DLWB_OVERRIDE_FILE:-}" \
              "${EXTRA_BOOTSTRAP_COMPOSE:-}" "${DL06_LABELS_FILE:-}" "${DL59_PULL_NEVER_FILE:-}"; do
    if [[ -n "$item" ]]; then files+=("$item"); fi
  done
}

docker_compose() {
  local -a cmd files
  local file
  _dl15_compose_files
  if [[ -n "${ENGINE_ENDPOINT:-}" ]]; then
    cmd=(docker --host "$ENGINE_ENDPOINT" compose --project-directory "$COMPOSE_DIR")
  else
    cmd=(docker compose --project-directory "$COMPOSE_DIR")
  fi
  if [[ -n "${PROJECT:-}" ]]; then
    cmd+=(-p "$PROJECT")
  fi
  for file in "${files[@]}"; do
    if [[ -n "${DL59_PULL_NEVER_FILE:-}" && "$file" == "${DL59_PULL_NEVER_FILE}" ]]; then
      continue
    fi
    cmd+=(-f "$file")
  done
  if [[ -n "${DL15_AUTHORITY_COMPOSE_FILE:-}" ]]; then cmd+=(-f "$DL15_AUTHORITY_COMPOSE_FILE"); fi
  if [[ -n "${DL59_PULL_NEVER_FILE:-}" ]]; then cmd+=(-f "$DL59_PULL_NEVER_FILE"); fi
  if [[ -n "${dl15_authority_file:-}" ]]; then cmd+=(-f "$dl15_authority_file"); fi
  if [[ -n "${dl15_pin_file:-}" ]]; then cmd+=(-f "$dl15_pin_file"); fi
  if [[ "${1:-}" == "_prepare_stack" ]]; then
    local -a ps_cmd
    if [[ -n "${2:-}" && -f "${2:-}" ]]; then
      if [[ -n "${ENGINE_ENDPOINT:-}" ]]; then
        ps_cmd=(docker --host "$ENGINE_ENDPOINT" compose --project-directory "$COMPOSE_DIR")
      else
        ps_cmd=(docker compose --project-directory "$COMPOSE_DIR")
      fi
      [[ -n "${PROJECT:-}" ]] && ps_cmd+=(-p "$PROJECT")
      ps_cmd+=(-f "$2")
    else
      ps_cmd=("${cmd[@]}")
    fi
    make_py_runtime
    env \
      -u COMPOSE_PROJECT_NAME \
      -u DOCKER_HOST \
      -u DOCKER_CONTEXT \
      -u DOCKER_API_VERSION \
      -u MEGA2_IMAGE \
      -u MEGA2_PULL_POLICY \
      -u MEGAUI_IMAGE \
      -u MEGAUI_DB_INIT_IMAGE \
      -u MEGAUI_COLLAB_IMAGE \
      -u MEGAUI_PULL_POLICY \
      -u MEGA_SITE_NAME \
      -u MEGA_WORKSPACE_NAME \
      DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" \
      COMPOSE_PROFILES= python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" \
      prepare-stack "$GATEWAY_DIR" "${ACTIVE_GATEWAY:-}" "$DEPLOY_PULL_POLICY" "$VOLUME_ACTION" "${ps_cmd[@]}"
    return $?
  fi
  if [[ "${1:-}" == "up" ]]; then
    env \
      -u COMPOSE_PROJECT_NAME \
      -u DOCKER_HOST \
      -u DOCKER_CONTEXT \
      -u DOCKER_API_VERSION \
      -u MEGA2_IMAGE \
      -u MEGA2_PULL_POLICY \
      -u MEGAUI_IMAGE \
      -u MEGAUI_DB_INIT_IMAGE \
      -u MEGAUI_COLLAB_IMAGE \
      -u MEGAUI_PULL_POLICY \
      -u MEGA_SITE_NAME \
      -u MEGA_WORKSPACE_NAME \
      COMPOSE_PROFILES= "${cmd[@]}" "$@" </dev/null
  else
    env \
      -u COMPOSE_PROJECT_NAME \
      -u DOCKER_HOST \
      -u DOCKER_CONTEXT \
      -u DOCKER_API_VERSION \
      -u MEGA2_IMAGE \
      -u MEGA2_PULL_POLICY \
      -u MEGAUI_IMAGE \
      -u MEGAUI_DB_INIT_IMAGE \
      -u MEGAUI_COLLAB_IMAGE \
      -u MEGAUI_PULL_POLICY \
      -u MEGA_SITE_NAME \
      -u MEGA_WORKSPACE_NAME \
      COMPOSE_PROFILES= "${cmd[@]}" "$@"
  fi
}

logs_cmd() {
  printf 'docker compose --project-directory %q -p %q -f %q' "$COMPOSE_DIR" "$PROJECT" "$COMPOSE_FILE"
  if [[ "$USE_OVERRIDE" == 1 ]]; then
    printf ' -f %q' "$OVERRIDE_FILE"
  fi
  if [[ -n "${ACTIVE_GATEWAY:-}" ]]; then printf ' -f %q' "$ACTIVE_GATEWAY"; fi
  if [[ -n "${DLWB_OVERRIDE_FILE:-}" && -f "$DLWB_OVERRIDE_FILE" ]]; then printf ' -f %q' "$DLWB_OVERRIDE_FILE"; fi
  if [[ -n "${DL06_LABELS_FILE:-}" && -f "$DL06_LABELS_FILE" ]]; then printf ' -f %q' "$DL06_LABELS_FILE"; fi
  if [[ -n "${DL15_AUTHORITY_COMPOSE_FILE:-}" && -f "$DL15_AUTHORITY_COMPOSE_FILE" ]]; then printf ' -f %q' "$DL15_AUTHORITY_COMPOSE_FILE"; fi
  printf ' logs %s\n' "$1"
}

# Prints how to read the logs of the given services.
tui_logs_hint() {
  local service
  {
    printf '%s  %s\n' "$(tui_bar)" "$(ui_text "查看日志：" "View logs:")"
    for service in "$@"; do
      printf '%s    %s%s%s\n' "$(tui_bar)" "$T_CYAN" "$(logs_cmd "$service")" "$T_RESET"
    done
  } >&2
}

# fail_with_logs <zh> <en> <service>...: ends the current task as failed and exits.
fail_with_logs() {
  local message
  message=$(ui_text "$1" "$2")
  shift 2
  tui_task_end fail
  printf '%s\n%s■%s  %s\n' "$(tui_bar)" "$T_RED" "$T_RESET" "$message" >&2
  tui_logs_hint "$@"
  if [[ "$TUI_LOG_KEPT" == 1 ]]; then
    printf '%s  %s%s%s\n' "$(tui_bar)" "$T_DIM" "$(ui_text "完整日志：${TUI_LOG}" "Full log: ${TUI_LOG}")" "$T_RESET" >&2
  fi
  exit 1
}

check_health() {
  local url="$1" service="$2"
  if ! dl28_run_stderr_to_log curl --noproxy '*' -fsS --max-time 15 "$url" >/dev/null; then
    fail_with_logs "健康检查失败：${url}" "Health check failed: ${url}" "$service"
  fi
}

# Shortens paths under $HOME for display.
tui_path() {
  if [[ -n "${HOME:-}" && "$1" == "${HOME%/}/"* ]]; then printf '~/%s' "${1#"${HOME%/}"/}"; else printf '%s' "$1"; fi
}

reset_builder_env() {
  if [[ "${DL26_BUILDER_ENV_RESET:-0}" == 0 ]]; then
    DL26_CALLER_DL_IMAGE_MEGA2=${DL_IMAGE_MEGA2:-}
    DL26_CALLER_DL_IMAGE_WEB=${DL_IMAGE_WEB:-}
    DL26_CALLER_DL_IMAGE_DBINIT=${DL_IMAGE_DBINIT:-}
    DL26_CALLER_DL_IMAGE_COLLAB=${DL_IMAGE_COLLAB:-}
    DL26_CALLER_DL_IMAGE_NGINX=${DL_IMAGE_NGINX:-}
    DL26_CALLER_DL_IMAGE_GATEWAY=${DL_IMAGE_GATEWAY:-}
    DL44_CALLER_DL_OCI_ENABLED=${DL_OCI_ENABLED:-}
    DL44_CALLER_DL_ARTIFACTS_ENABLED=${DL_ARTIFACTS_ENABLED:-}
    DL44_CALLER_DL_OCI_MAX_UPLOAD=${DL_OCI_MAX_UPLOAD:-}
    DL28_CALLER_DL_SITE_NAME=${DL_SITE_NAME:-}
    DL28_CALLER_DL_EMAIL_PROVIDER=${DL_EMAIL_PROVIDER:-}
    DL28_CALLER_DL_EMAIL_FROM=${DL_EMAIL_FROM:-}
    DL28_CALLER_DL_ADMIN_EMAILS=${DL_ADMIN_EMAILS:-}
    DL28_CALLER_DL_SMTP_HOST=${DL_SMTP_HOST:-}
    DL28_CALLER_DL_SMTP_PORT=${DL_SMTP_PORT:-}
    DL28_CALLER_DL_SMTP_USER=${DL_SMTP_USER:-}
    DL28_CALLER_DL_SMTP_PASS=${DL_SMTP_PASS:-}
    DL28_CALLER_DL_RESEND_KEY=${DL_RESEND_KEY:-}
    DL28_CALLER_DL_GOOGLE_ID=${DL_GOOGLE_ID:-}
    DL28_CALLER_DL_GOOGLE_SECRET=${DL_GOOGLE_SECRET:-}
    DL28_CALLER_DL_GITHUB_ID=${DL_GITHUB_ID:-}
    DL28_CALLER_DL_GITHUB_SECRET=${DL_GITHUB_SECRET:-}
    DL28_CALLER_DL_AI_BASE=${DL_AI_BASE:-}
    DL28_CALLER_DL_AI_KEY=${DL_AI_KEY:-}
    DL28_CALLER_DL_AI_MODEL=${DL_AI_MODEL:-}
    DL26_BUILDER_ENV_RESET=1
  fi
  DL_PLATFORM=$PLATFORM
  DL_MODE=$MODE
  DL_ARTIFACTS_ENABLED=${ARTIFACTS_ENABLED:-}
  DL_OCI_ENABLED=${OCI_ENABLED:-}
  DL_OCI_MAX_UPLOAD=${OCI_MAX_UPLOAD:-}
  DL_IMAGE_MEGA2=$IMAGE_MEGA2
  DL_IMAGE_WEB=${IMAGE_WEB:-}
  DL_IMAGE_DBINIT=${IMAGE_DBINIT:-}
  DL_IMAGE_COLLAB=${IMAGE_COLLAB:-}
  DL_ADMIN=${ADMIN_LIST:-}
  DL_SITE_NAME=${SITE_NAME:-}
  DL_GOOGLE_ID=${GOOGLE_ID:-}
  DL_GOOGLE_SECRET=${GOOGLE_SECRET:-}
  DL_GITHUB_ID=${GITHUB_ID:-}
  DL_GITHUB_SECRET=${GITHUB_SECRET:-}
  DL_EMAIL_PROVIDER=${EMAIL_PROVIDER:-}
  DL_EMAIL_FROM=${EMAIL_FROM:-}
  DL_SMTP_HOST=${SMTP_HOST:-}
  DL_SMTP_PORT=${SMTP_PORT:-}
  DL_SMTP_USER=${SMTP_USER:-}
  DL_SMTP_PASS=${SMTP_PASS:-}
  DL_RESEND_KEY=${RESEND_KEY:-}
  DL_ADMIN_EMAILS=${ADMIN_EMAILS:-}
  DL_AI_BASE=${AI_BASE:-}
  DL_AI_KEY=${AI_KEY:-}
  DL_AI_MODEL=${AI_MODEL:-}
  DL_PORT_MEGA2=${PORT_MEGA2:-}
  DL_PORT_WEB=${PORT_WEB:-}
  DL_PORT_COLLAB=${PORT_COLLAB:-}
  DL_PORT_POSTGRES=${PORT_POSTGRES:-}
  DL_PORT_REDIS=${PORT_REDIS:-}
  DL_PORT_RUSTFS=${PORT_RUSTFS:-}
  DL_VOL_RUSTFS=${VOL_DIR_RUSTFS:-}
  DL_VOL_POSTGRES=${VOL_DIR_POSTGRES:-}
  DL_VOL_REDIS=${VOL_DIR_REDIS:-}
  DL_VOL_MEGA2=${VOL_DIR_MEGA2:-}
  DL_SSH_ENABLED=${SSH_ENABLED:-false}
  DL_PORT_SSH=${PORT_SSH:-}
}

run_builder() {
  (
    umask 077
    export DL_PLATFORM DL_MODE DL_ARTIFACTS_ENABLED DL_OCI_ENABLED DL_OCI_MAX_UPLOAD DL_IMAGE_MEGA2 DL_IMAGE_WEB DL_IMAGE_DBINIT DL_IMAGE_COLLAB \
      DL_ADMIN DL_SITE_NAME DL_GOOGLE_ID DL_GOOGLE_SECRET DL_GITHUB_ID DL_GITHUB_SECRET \
      DL_EMAIL_PROVIDER DL_EMAIL_FROM DL_SMTP_HOST DL_SMTP_PORT DL_SMTP_USER DL_SMTP_PASS \
      DL_RESEND_KEY DL_ADMIN_EMAILS DL_AI_BASE DL_AI_KEY DL_AI_MODEL \
      DL_PORT_MEGA2 DL_PORT_WEB DL_PORT_COLLAB DL_PORT_POSTGRES DL_PORT_REDIS DL_PORT_RUSTFS \
      DL_VOL_RUSTFS DL_VOL_POSTGRES DL_VOL_REDIS DL_VOL_MEGA2 DL_SSH_ENABLED DL_PORT_SSH
    export DL_INITDB_GRACE=${3:-0}
    run_py build-override "$1" "$2"
  )
}

dl07_verify_file_digest() {
  local path="$1" exp_sha="$2" exp_sz="$3"
  python3 -I -B -c '
import hashlib, os, stat, sys
path, exp_sha, exp_sz_s = sys.argv[1:4]
exp_sz = int(exp_sz_s)
st = os.lstat(path)
if not stat.S_ISREG(st.st_mode) or st.st_size != exp_sz:
    sys.exit(1)
h = hashlib.sha256()
with open(path, "rb") as fh:
    while True:
        chunk = fh.read(65536)
        if not chunk:
            break
        h.update(chunk)
if h.hexdigest() != exp_sha:
    sys.exit(1)
' "$path" "$exp_sha" "$exp_sz"
}

dl07_verify_compose_stage() {
  local tmp_path="$1" staged_path="$2" stage_dir="${3:-}"
  python3 -I -B -c '
import hashlib, json, os, stat, sys
tmp_path, staged_path, stage_dir = sys.argv[1:4]
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size

tmp_sha, tmp_sz = digest_regular(tmp_path)
staged_sha, staged_sz = digest_regular(staged_path)
if tmp_sz == 0 or tmp_sz != staged_sz or tmp_sha != staged_sha:
    sys.exit(1)
if stage_dir:
    meta_path = os.path.join(stage_dir, "stage-meta.json")
    live_path = os.path.join(stage_dir, "live-compose.json")
    if not os.path.isfile(meta_path) or os.path.islink(meta_path) or not os.path.isfile(live_path) or os.path.islink(live_path):
        sys.exit(1)
    with open(meta_path, "r", encoding="utf-8") as fh:
        meta = json.load(fh)
    exp_sha = meta.get("live_compose_sha256", "")
    live_sha, live_sz = digest_regular(live_path)
    if not exp_sha or live_sha != exp_sha or tmp_sz != live_sz or tmp_sha != exp_sha:
        sys.exit(1)
' "$tmp_path" "$staged_path" "$stage_dir"
}

dl07_verify_copied_private() {
  local target="$1" source="$2"
  python3 -I -B -c '
import hashlib, os, stat, sys
target, source = sys.argv[1:3]
def digest_regular(path, req_mode=None):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        sys.exit(1)
    if req_mode is not None and stat.S_IMODE(st.st_mode) != req_mode:
        sys.exit(1)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size
tgt_sha, tgt_sz = digest_regular(target, req_mode=0o600)
src_sha, src_sz = digest_regular(source)
if tgt_sz != src_sz or tgt_sha != src_sha:
    sys.exit(1)
' "$target" "$source"
}

dl28_recover_pending_otp() {
  if [[ -z "${GATEWAY_DIR:-}" ]]; then
    return 0
  fi
  local priv_dir="${GATEWAY_DIR}/private"
  local pending="${priv_dir}/.otp-commit.pending.json"
  local pub_tx="${GATEWAY_DIR}/.install-publish.pending.json"
  if [[ -e "$pending" || -L "$pending" || -e "$pub_tx" || -L "$pub_tx" ]]; then
    dl28_run_stderr_to_log dl06_run_compose_gen dl28-recover-pending "$priv_dir" || return 1
  fi
  return 0
}

dl28_snapshot_otp_pre_bak() {
  DL28_OTP_PREBAK_READY=0
  DL28_OTP_PREBAK_STATE=""
  DL28_OTP_PREBAK_SHA=""
  DL28_OTP_PREBAK_SZ="0"
  DL28_OTP_EXPECT_PRE_ARMED=0
  DL28_OTP_EXPECT_PRE_SHA=""
  DL28_OTP_POST_ARMED=0
  DL28_OTP_POST_EXISTS=""
  DL28_OTP_POST_SHA=""
  DL28_OTP_POST_WRITER=""
  DL28_OTP_RETAINED_BACKUP_DIR=""
  if [[ -n "${DL28_OTP_PREBAK_DIR:-}" && -d "${DL28_OTP_PREBAK_DIR:-}" ]]; then
    rm -rf -- "$DL28_OTP_PREBAK_DIR" || true
    DL28_OTP_PREBAK_DIR=""
  fi
  if [[ -z "${GATEWAY_DIR:-}" ]]; then
    return 0
  fi
  if [[ -z "${SECURE_TMP_BASE:-}" ]]; then
    secure_tmp_base || return 1
  fi
  local priv_dir="${GATEWAY_DIR}/private"
  if [[ -L "$priv_dir" ]] || { [[ -e "$priv_dir" ]] && [[ ! -d "$priv_dir" ]]; }; then
    return 1
  fi
  local pre_dir="" snap_out="" snap_state="" snap_sha="" snap_sz=""
  pre_dir=$(umask 077; mktemp -d "${SECURE_TMP_BASE}/dl28-otp-bak.XXXXXX") || return 1
  chmod 700 "$pre_dir" || { rm -rf -- "$pre_dir"; return 1; }
  if ! snap_out=$(dl28_run_stderr_to_log dl06_run_compose_gen dl28-otp-snapshot "$priv_dir" "$pre_dir/key"); then
    rm -rf -- "$pre_dir"
    return 1
  fi
  read -r snap_state snap_sha snap_sz <<< "$snap_out"
  if [[ "$snap_state" == "present" ]]; then
    if [[ ! -f "$pre_dir/key" || -L "$pre_dir/key" || ! "$snap_sha" =~ ^[0-9a-f]{64}$ ]]; then
      rm -rf -- "$pre_dir"
      return 1
    fi
    DL28_OTP_PREBAK_STATE="present"
    DL28_OTP_PREBAK_SHA="$snap_sha"
    DL28_OTP_PREBAK_SZ="$snap_sz"
    DL28_OTP_EXPECT_PRE_ARMED=1
    DL28_OTP_EXPECT_PRE_SHA="$snap_sha"
  elif [[ "$snap_state" == "absent" ]]; then
    DL28_OTP_PREBAK_STATE="absent"
    DL28_OTP_PREBAK_SHA=""
    DL28_OTP_PREBAK_SZ="0"
    DL28_OTP_EXPECT_PRE_ARMED=1
    DL28_OTP_EXPECT_PRE_SHA=""
  else
    rm -rf -- "$pre_dir"
    return 1
  fi
  DL28_OTP_PREBAK_DIR="$pre_dir"
  DL28_OTP_PREBAK_READY=1
}

dl28_restore_otp_pre_bak() {
  if [[ "${DL28_OTP_PREBAK_READY:-0}" != 1 ]]; then
    return 0
  fi
  local pre_dir="${DL28_OTP_PREBAK_DIR:-}" st="${DL28_OTP_PREBAK_STATE:-}"
  local pre_sha="${DL28_OTP_PREBAK_SHA:-}" pre_sz="${DL28_OTP_PREBAK_SZ:-0}"
  local post_armed="${DL28_OTP_POST_ARMED:-0}" post_exists="${DL28_OTP_POST_EXISTS:-0}" post_sha="${DL28_OTP_POST_SHA:-}" post_writer="${DL28_OTP_POST_WRITER:-}"
  local priv_dir="${GATEWAY_DIR}/private"
  local rc=0 bak_file_arg="-"
  if [[ "$st" == "present" ]]; then
    if [[ -z "$pre_dir" || -L "$pre_dir/key" || ! -f "$pre_dir/key" ]]; then
      rc=3
    elif [[ -n "$pre_sha" ]] && ! dl07_verify_file_digest "$pre_dir/key" "$pre_sha" "$pre_sz"; then
      rc=3
    else
      bak_file_arg="$pre_dir/key"
    fi
  elif [[ "$st" != "absent" ]]; then
    rc=3
  fi
  if [[ "$rc" == 0 ]]; then
    dl28_run_stderr_to_log dl06_run_compose_gen dl28-otp-restore "$priv_dir" "$st" "$pre_sha" "$pre_sz" "$bak_file_arg" "$post_armed" "$post_exists" "$post_sha" "$post_writer" || rc=3
  fi
  if [[ "$rc" == 0 ]]; then
    DL28_OTP_PREBAK_READY=0
    DL28_OTP_PREBAK_STATE=""
    DL28_OTP_PREBAK_DIR=""
    DL28_OTP_PREBAK_SHA=""
    DL28_OTP_PREBAK_SZ="0"
    DL28_OTP_EXPECT_PRE_ARMED=0
    DL28_OTP_EXPECT_PRE_SHA=""
    DL28_OTP_POST_ARMED=0
    DL28_OTP_POST_EXISTS=""
    DL28_OTP_POST_SHA=""
    DL28_OTP_POST_WRITER=""
    DL28_OTP_RETAINED_BACKUP_DIR=""
    if [[ -n "$pre_dir" && -d "$pre_dir" ]]; then
      rm -rf -- "$pre_dir" || true
    fi
    return 0
  fi
  DL28_OTP_RETAINED_BACKUP_DIR="$pre_dir"
  printf 'dl28 OTP rollback incomplete; recovery backup retained at: %s\n' "${pre_dir:-<unset>}" >&2
  return 3
}

dl07_backup_publication() {
  local bak_parent="" bak="" f name d ovr_key="" fc_key="" inv_sha="" env_list="" env_name="" pre_otp_arg="-"
  DL07_BACKUP_ARMED=0
  DL07_PUBLICATION_BACKED_UP=0
  DL07_RECOVERY_DIR=""
  DL07_RETAINED_BACKUP_DIR=""
  DL07_BACKUP_FINAL_COMPOSE_STATE=""
  DL07_BACKUP_FINAL_COMPOSE_SHA=""
  DL07_BACKUP_FINAL_COMPOSE_SZ=""
  DL07_BACKUP_FINAL_COMPOSE_MODE=""
  DL07_BACKUP_FC_SEQ="0"
  DL07_TX_TOKEN=""
  DL07_FINAL_COMPOSE_TOUCHED=0
  DL07_FINAL_COMPOSE_PENDING=0
  DL07_FINAL_COMPOSE_WRITTEN_SEQ=""
  DL07_FINAL_COMPOSE_WRITTEN_SHA=""
  DL07_FINAL_COMPOSE_WRITTEN_SZ=""
  DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
  DL86_TX_CA_OWNED=0
  DL86_TX_CA_DIR=""
  DL86_TX_CA_CERT_SHA=""
  DL86_TX_CA_KEY_SHA=""
  DL86_TX_TLS_OWNED=0
  DL86_TX_TLS_DIR=""
  DL86_TX_TLS_DIGESTS=""
  DL86_TX_GW_DIR=""
  if [[ -z "${SECURE_TMP_BASE:-}" ]]; then
    secure_tmp_base || return 1
  fi
  if [[ -n "${GATEWAY_DIR:-}" ]]; then
    dl28_recover_pending_otp || return 1
  fi
  if [[ -d "$GATEWAY_DIR" ]]; then
    if ! env_list=$(python3 -I -B -c '
import os, stat, sys
gw = sys.argv[1]
for entry in sorted(os.listdir(gw)):
    if not entry.endswith(".env"):
        continue
    if any(c.isspace() for c in entry) or "/" in entry or entry in (".", ".."):
        sys.exit(1)
    p = os.path.join(gw, entry)
    st = os.lstat(p)
    if not stat.S_ISREG(st.st_mode):
        sys.exit(1)
    print(entry)
' "$GATEWAY_DIR"); then
      return 1
    fi
  fi
  if [[ -n "${DL07_BACKUP_PARENT:-}" && -d "${DL07_BACKUP_PARENT:-}" ]]; then
    rm -rf -- "$DL07_BACKUP_PARENT" || true
    DL07_BACKUP_PARENT=""
    DL07_BACKUP_DIR=""
    DL07_BACKUP_FINAL_COMPOSE_FILE=""
    DL07_BACKUP_FINAL_COMPOSE_STATE=""
    DL07_BACKUP_FINAL_COMPOSE_SHA=""
    DL07_BACKUP_FINAL_COMPOSE_SZ=""
    DL07_BACKUP_FINAL_COMPOSE_MODE=""
    DL07_BACKUP_FC_SEQ="0"
    DL07_TX_TOKEN=""
    DL07_FINAL_COMPOSE_TOUCHED=0
    DL07_FINAL_COMPOSE_PENDING=0
    DL07_FINAL_COMPOSE_WRITTEN_SEQ=""
    DL07_FINAL_COMPOSE_WRITTEN_SHA=""
    DL07_FINAL_COMPOSE_WRITTEN_SZ=""
    DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
    DL07_BACKUP_INVENTORY_SHA=""
  fi
  bak_parent=$(umask 077; mktemp -d "${SECURE_TMP_BASE}/dl07-bak.XXXXXX") || return 1
  chmod 700 "$bak_parent" || { rm -rf -- "$bak_parent"; return 1; }
  bak="${bak_parent}/dl07-pub-bak"
  (umask 077; mkdir -p "$bak/env" "$bak/gw" "$bak/private") || { rm -rf -- "$bak_parent"; return 1; }
  if ! : >"$bak/manifest" || ! : >"$bak/env-manifest" || ! : >"$bak/gw-releases"; then
    rm -rf -- "$bak_parent"
    return 1
  fi
  for name in .generation.json deploy-local.compose.yml dlwb-override.yml gateway.json scope-labels.yml \
      rustfs-secret admin-token auth-secret collab-token mail-token push-token; do
    if [[ -f "$GATEWAY_DIR/$name" && ! -L "$GATEWAY_DIR/$name" ]]; then
      (umask 077; cp -p "$GATEWAY_DIR/$name" "$bak/$name") || { rm -rf -- "$bak_parent"; return 1; }
      printf 'present %s\n' "$name" >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
    elif [[ -e "$GATEWAY_DIR/$name" || -L "$GATEWAY_DIR/$name" ]]; then
      rm -rf -- "$bak_parent"
      return 1
    else
      printf 'absent %s\n' "$name" >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
    fi
  done
  if [[ "${DL28_OTP_PREBAK_READY:-0}" == 1 || "${DL07_BACKUP_ARMED:-0}" == 1 ]]; then
    if [[ "${DL28_OTP_PREBAK_STATE:-}" == "present" ]]; then
      if [[ -f "${DL28_OTP_PREBAK_DIR:-}/key" && ! -L "${DL28_OTP_PREBAK_DIR:-}/key" ]]; then
        (umask 077; cp -p "${DL28_OTP_PREBAK_DIR}/key" "$bak/private/ENTERPRISE_OTP_HMAC_KEY") || { rm -rf -- "$bak_parent"; return 1; }
        printf 'present private/ENTERPRISE_OTP_HMAC_KEY\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
        pre_otp_arg="${DL28_OTP_PREBAK_DIR}/key"
      else
        rm -rf -- "$bak_parent"
        return 1
      fi
    else
      printf 'absent private/ENTERPRISE_OTP_HMAC_KEY\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
    fi
  elif [[ -f "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY" && ! -L "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY" ]]; then
    (umask 077; cp -p "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY" "$bak/private/ENTERPRISE_OTP_HMAC_KEY") || { rm -rf -- "$bak_parent"; return 1; }
    printf 'present private/ENTERPRISE_OTP_HMAC_KEY\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  elif [[ -e "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY" || -L "$GATEWAY_DIR/private/ENTERPRISE_OTP_HMAC_KEY" ]]; then
    rm -rf -- "$bak_parent"
    return 1
  else
    printf 'absent private/ENTERPRISE_OTP_HMAC_KEY\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  fi
  if [[ -n "${OVERRIDE_FILE:-}" && "$OVERRIDE_FILE" != "$GATEWAY_DIR/deploy-local.compose.yml" ]]; then
    ovr_key="$OVERRIDE_FILE"
    if [[ -f "$OVERRIDE_FILE" && ! -L "$OVERRIDE_FILE" ]]; then
      (umask 077; cp -p "$OVERRIDE_FILE" "$bak/override-file") || { rm -rf -- "$bak_parent"; return 1; }
      printf 'present override-file\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
    elif [[ -e "$OVERRIDE_FILE" || -L "$OVERRIDE_FILE" ]]; then
      rm -rf -- "$bak_parent"
      return 1
    else
      printf 'absent override-file\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
    fi
  fi
  DL07_BACKUP_FINAL_COMPOSE_FILE=""
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${FINAL_COMPOSE_FILE:-}" ]]; then
    DL07_BACKUP_FINAL_COMPOSE_FILE="$FINAL_COMPOSE_FILE"
    fc_key="$FINAL_COMPOSE_FILE"
    local fc_snap=""
    if ! fc_snap=$(python3 -I -B -c '
import fcntl, hashlib, json, os, secrets, shutil, stat, sys
fc, dst = sys.argv[1:3]
fc_abs = os.path.abspath(fc)
fc_dir = os.path.dirname(fc_abs) or "."
canon_dir = os.path.realpath(fc_dir)
canon_dst = os.path.join(canon_dir, os.path.basename(fc_abs))
seq = 0
state = "absent"
orig_mode_oct = "-"
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        sys.exit(1)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size, st
if os.path.isdir(canon_dir):
    lock_path = os.path.join(canon_dir, ".dl07-final-compose.lock")
    lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lfd, fcntl.LOCK_EX)
        owner_path = os.path.join(canon_dir, ".dl07-final-compose.owner")
        if os.path.lexists(owner_path):
            st_o = os.lstat(owner_path)
            if not stat.S_ISREG(st_o.st_mode) or st_o.st_uid != os.getuid():
                sys.exit(1)
            with open(owner_path, "r", encoding="utf-8") as fh:
                owner_doc = json.load(fh)
            if not isinstance(owner_doc, dict):
                sys.exit(1)
            if owner_doc.get("version") == 2 and isinstance(owner_doc.get("entries"), dict):
                entry = owner_doc["entries"].get(canon_dst)
                seq = int(entry.get("seq", 0)) if isinstance(entry, dict) else 0
            elif os.path.lexists(fc):
                f_sha, f_sz, st_f = digest_regular(fc)
                l_dev, l_ino = owner_doc.get("dev"), owner_doc.get("ino")
                l_sha, l_sz = owner_doc.get("sha256"), owner_doc.get("size")
                if l_dev is not None and l_ino is not None:
                    if st_f.st_dev == l_dev and st_f.st_ino == l_ino:
                        seq = int(owner_doc.get("seq", 0))
                elif l_sha is not None and l_sz is not None:
                    if f_sha == l_sha and f_sz == int(l_sz):
                        seq = int(owner_doc.get("seq", 0))
        if os.path.lexists(fc):
            st_f = os.lstat(fc)
            if not stat.S_ISREG(st_f.st_mode):
                sys.exit(1)
            orig_mode_oct = f"{stat.S_IMODE(st_f.st_mode):04o}"
            shutil.copy2(fc, dst)
            os.chmod(dst, 0o600)
            state = "present"
    finally:
        os.close(lfd)
elif os.path.lexists(fc):
    sys.exit(1)
print(f"{state} {seq} {orig_mode_oct} {secrets.token_hex(16)}")
' "$FINAL_COMPOSE_FILE" "$bak/final-compose-file"); then
      rm -rf -- "$bak_parent"
      return 1
    fi
    local fc_snap_state="" fc_snap_seq="" fc_snap_mode="" fc_snap_tok=""
    read -r fc_snap_state fc_snap_seq fc_snap_mode fc_snap_tok <<< "$fc_snap"
    DL07_BACKUP_FC_SEQ="$fc_snap_seq"
    DL07_BACKUP_FINAL_COMPOSE_MODE="$fc_snap_mode"
    DL07_TX_TOKEN="$fc_snap_tok"
    printf '%s final-compose-file\n' "$fc_snap_state" >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  fi
  if [[ -e "$GATEWAY_DIR/ca" || -L "$GATEWAY_DIR/ca" ]]; then
    printf 'present ca\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  else
    printf 'absent ca\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  fi
  if [[ -d "$GATEWAY_DIR/tls" && ! -L "$GATEWAY_DIR/tls" ]]; then
    (umask 077; cp -a "$GATEWAY_DIR/tls" "$bak/tls") || { rm -rf -- "$bak_parent"; return 1; }
    chmod 700 "$bak/tls" || { rm -rf -- "$bak_parent"; return 1; }
    if [[ -f "$bak/tls/key.pem" && ! -L "$bak/tls/key.pem" ]]; then
      chmod 600 "$bak/tls/key.pem" || { rm -rf -- "$bak_parent"; return 1; }
    fi
    printf 'present tls-dir\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  elif [[ -e "$GATEWAY_DIR/tls" || -L "$GATEWAY_DIR/tls" ]]; then
    rm -rf -- "$bak_parent"
    return 1
  else
    printf 'absent tls-dir\n' >>"$bak/manifest" || { rm -rf -- "$bak_parent"; return 1; }
  fi
  for d in "$GATEWAY_DIR"/gateway-*; do
    [[ -e "$d" || -L "$d" ]] || continue
    printf '%s\n' "$(basename "$d")" >>"$bak/gw-releases" || { rm -rf -- "$bak_parent"; return 1; }
  done
  while IFS= read -r env_name; do
    [[ -n "$env_name" ]] || continue
    f="${GATEWAY_DIR}/${env_name}"
    if [[ -L "$f" || ! -f "$f" ]]; then
      rm -rf -- "$bak_parent"
      return 1
    fi
    (umask 077; cp -p "$f" "$bak/env/") || { rm -rf -- "$bak_parent"; return 1; }
  done <<< "$env_list"
  if ! inv_sha=$(python3 -I -B - "$bak" "$GATEWAY_DIR" "$ovr_key" "$fc_key" "$env_list" "${DL07_BACKUP_FINAL_COMPOSE_MODE:--}" "$pre_otp_arg" <<'PY_DL07_INV'
import hashlib, os, stat, sys
bak, gw_dir, ovr_file, fc_file, env_list_arg, fc_mode_arg, pre_otp_file = sys.argv[1:8]
MANAGED = (
    "postgres.env", "rustfs.env", "rustfs-init.env",
    "mega2.env", "website-db-init.env", "megaui-collab.env", "megaui-next.env",
)
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size

def digest_tls_dir(root, require_key_0600=False):
    st = os.lstat(root)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise RuntimeError("not dir: " + root)
    h = hashlib.sha256()
    count = 0
    seen_names = set()
    for cur, dirs, files in os.walk(root, followlinks=False):
        if dirs:
            raise RuntimeError("unexpected subdirectory in tls dir: " + cur)
        files.sort()
        for f in files:
            fp = os.path.join(cur, f)
            fsha, fsz = digest_regular(fp)
            fmode = stat.S_IMODE(os.lstat(fp).st_mode)
            if f == "key.pem":
                if require_key_0600 and fmode != 0o600:
                    raise RuntimeError("unsafe backup key mode: " + fp)
                fmode = 0o600
            h.update(("F:%s:%04o:%s:%d\n" % (os.path.relpath(fp, root), fmode, fsha, fsz)).encode("utf-8"))
            seen_names.add(f)
            count += 1
    if "server.crt" not in seen_names or "key.pem" not in seen_names:
        raise RuntimeError("incomplete tls dir: " + root)
    unexpected = seen_names - {"server.crt", "key.pem", "ca.crt"}
    if unexpected:
        raise RuntimeError("unexpected files in tls dir: " + ",".join(sorted(unexpected)))
    return h.hexdigest(), count

with open(os.path.join(bak, "manifest"), "r", encoding="utf-8") as fh:
    raw_lines = [ln.strip() for ln in fh if ln.strip()]
manifest_lines = []
for ln in raw_lines:
    parts = ln.split(" ", 1)
    if len(parts) != 2 or parts[0] not in ("present", "absent"):
        raise RuntimeError("bad manifest line: " + ln)
    state, key = parts
    if key == "ca" or state == "absent":
        manifest_lines.append(f"{state} {key} - 0\n")
        continue
    if key == "tls-dir":
        live_sha, live_cnt = digest_tls_dir(os.path.join(gw_dir, "tls"))
        bak_sha, bak_cnt = digest_tls_dir(os.path.join(bak, "tls"), require_key_0600=True)
        if live_sha != bak_sha or live_cnt != bak_cnt:
            raise RuntimeError("backup mismatch for tls-dir")
        manifest_lines.append(f"present {key} {bak_sha} {bak_cnt}\n")
        continue
    if key == "override-file":
        live_path = ovr_file
    elif key == "final-compose-file":
        live_path = fc_file
    elif key == "private/ENTERPRISE_OTP_HMAC_KEY" and pre_otp_file != "-":
        live_path = pre_otp_file
    else:
        live_path = os.path.join(gw_dir, key)
    bak_path = os.path.join(bak, key)
    live_sha, live_sz = digest_regular(live_path)
    bak_sha, bak_sz = digest_regular(bak_path)
    if live_sha != bak_sha or live_sz != bak_sz:
        raise RuntimeError("backup mismatch for " + key)
    manifest_lines.append(f"present {key} {bak_sha} {bak_sz}\n")
with open(os.path.join(bak, "manifest"), "w", encoding="utf-8") as fh:
    fh.writelines(manifest_lines)
os.chmod(os.path.join(bak, "manifest"), 0o600)

enumerated_env = {ln for ln in env_list_arg.splitlines() if ln}
if os.path.isdir(gw_dir):
    live_env = {e for e in os.listdir(gw_dir) if e.endswith(".env")}
    if live_env != enumerated_env:
        raise RuntimeError("env enumeration mismatch")
elif enumerated_env:
    raise RuntimeError("unexpected env enumeration without gw_dir")
for entry in enumerated_env:
    if any(c.isspace() for c in entry) or "/" in entry or entry in (".", ".."):
        raise RuntimeError("bad env filename: " + repr(entry))
env_names = set(MANAGED) | enumerated_env
env_lines = []
for name in sorted(env_names):
    live_path = os.path.join(gw_dir, name)
    bak_path = os.path.join(bak, "env", name)
    if os.path.lexists(live_path):
        live_sha, live_sz = digest_regular(live_path)
        if not os.path.lexists(bak_path):
            raise RuntimeError("missing env backup: " + name)
        bak_sha, bak_sz = digest_regular(bak_path)
        if live_sha != bak_sha or live_sz != bak_sz:
            raise RuntimeError("env backup mismatch: " + name)
        env_lines.append(f"present {name} {bak_sha} {bak_sz}\n")
    else:
        if os.path.lexists(bak_path):
            raise RuntimeError("unexpected env backup for absent file: " + name)
        env_lines.append(f"absent {name} - 0\n")
with open(os.path.join(bak, "env-manifest"), "w", encoding="utf-8") as fh:
    fh.writelines(env_lines)
os.chmod(os.path.join(bak, "env-manifest"), 0o600)

gw_path = os.path.join(bak, "gw-releases")
gw_st = os.lstat(gw_path)
if not stat.S_ISREG(gw_st.st_mode):
    raise RuntimeError("not regular: " + gw_path)
with open(gw_path, "r", encoding="utf-8") as fh:
    gw_raw = fh.read().splitlines()
gw_seen = []
for gname in gw_raw:
    if not gname or "/" in gname or gname in (".", "..") or not gname.startswith("gateway-") or any(c.isspace() for c in gname):
        raise RuntimeError("bad gw-releases entry: " + gname)
    if gname in gw_seen:
        raise RuntimeError("duplicate gw-releases entry: " + gname)
    gw_seen.append(gname)
expected_gw = {e for e in os.listdir(gw_dir) if e.startswith("gateway-")} if os.path.isdir(gw_dir) else set()
if set(gw_seen) != expected_gw:
    raise RuntimeError("gw-releases mismatch")
os.chmod(gw_path, 0o600)

if fc_mode_arg != "-" and (len(fc_mode_arg) != 4 or any(c not in "01234567" for c in fc_mode_arg) or (int(fc_mode_arg, 8) & ~0o777) != 0):
    raise RuntimeError("bad fc mode: " + repr(fc_mode_arg))
inv_lines = [f"meta {1 if ovr_file else 0} {1 if fc_file else 0} {fc_mode_arg}\n"]
for inv_name, exp_cnt in (("manifest", len(manifest_lines)), ("env-manifest", len(env_lines)), ("gw-releases", len(gw_seen))):
    inv_fsha, inv_fsz = digest_regular(os.path.join(bak, inv_name))
    inv_lines.append(f"{inv_name} {inv_fsha} {inv_fsz} {exp_cnt}\n")
inv_path = os.path.join(bak, "inventory.sha256")
with open(inv_path, "w", encoding="utf-8") as fh:
    fh.writelines(inv_lines)
os.chmod(inv_path, 0o600)
inv_digest, _ = digest_regular(inv_path)
print(inv_digest)
PY_DL07_INV
) || [[ ! "$inv_sha" =~ ^[0-9a-f]{64}$ ]]; then
    rm -rf -- "$bak_parent"
    return 1
  fi
  DL07_BACKUP_PARENT="$bak_parent"
  DL07_BACKUP_DIR="$bak"
  DL07_BACKUP_INVENTORY_SHA="$inv_sha"
  if [[ -n "$fc_key" ]]; then
    local fc_line="" fc_st="" fc_nm="" fc_sh="" fc_sz=""
    fc_line=$(grep -E '^(present|absent) final-compose-file ' "$bak/manifest" || true)
    if [[ -n "$fc_line" ]]; then
      read -r fc_st fc_nm fc_sh fc_sz <<< "$fc_line"
      DL07_BACKUP_FINAL_COMPOSE_STATE="$fc_st"
      DL07_BACKUP_FINAL_COMPOSE_SHA="$fc_sh"
      DL07_BACKUP_FINAL_COMPOSE_SZ="$fc_sz"
    fi
  fi
  DL07_BACKUP_ARMED=1
  DL07_PUBLICATION_BACKED_UP=1
  if [[ "${DL28_OTP_POST_ARMED:-0}" == 1 ]]; then
    DL28_OTP_EXPECT_PRE_ARMED=1
    if [[ "${DL28_OTP_POST_EXISTS:-0}" == 1 ]]; then
      DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_POST_SHA:-}"
    else
      DL28_OTP_EXPECT_PRE_SHA=""
    fi
  else
    local otp_line="" otp_st="" otp_nm="" otp_sh="" otp_sz=""
    otp_line=$(grep -E '^(present|absent) private/ENTERPRISE_OTP_HMAC_KEY ' "$bak/manifest" || true)
    if [[ -n "$otp_line" ]]; then
      read -r otp_st otp_nm otp_sh otp_sz <<< "$otp_line"
      DL28_OTP_EXPECT_PRE_ARMED=1
      if [[ "$otp_st" == "present" ]]; then
        DL28_OTP_EXPECT_PRE_SHA="$otp_sh"
      else
        DL28_OTP_EXPECT_PRE_SHA=""
      fi
    fi
  fi
  if [[ "${DL28_OTP_PREBAK_READY:-0}" == 1 || "${DL07_BACKUP_ARMED:-0}" == 1 ]]; then
    DL28_OTP_PREBAK_READY=0
    DL28_OTP_PREBAK_STATE=""
    DL28_OTP_PREBAK_SHA=""
    DL28_OTP_PREBAK_SZ="0"
    if [[ -n "${DL28_OTP_PREBAK_DIR:-}" && -d "${DL28_OTP_PREBAK_DIR:-}" ]]; then
      rm -rf -- "$DL28_OTP_PREBAK_DIR" || true
    fi
    DL28_OTP_PREBAK_DIR=""
  fi
}

_dl07_apply_restore_plan() {
  local bak="$1" plan_out="$2" f kind name action exp_sha exp_sz grep_rc=0 apply_failed=0
  while IFS=' ' read -r kind action name exp_sha exp_sz; do
    [[ -n "$kind" && -n "$action" && -n "$name" ]] || continue
    if [[ "$kind" == ENV ]]; then
      if [[ "$action" == CORRUPT ]]; then
        apply_failed=1
      elif [[ "$action" == DELETE ]]; then
        rm -f "${GATEWAY_DIR}/${name}" || apply_failed=1
      elif [[ "$action" == RESTORE ]]; then
        if ! (umask 077; cp -p "$bak/env/$name" "${GATEWAY_DIR}/.dl07r.$$" \
            && chmod 600 "${GATEWAY_DIR}/.dl07r.$$" \
            && dl07_verify_file_digest "${GATEWAY_DIR}/.dl07r.$$" "$exp_sha" "$exp_sz" \
            && mv -f "${GATEWAY_DIR}/.dl07r.$$" "${GATEWAY_DIR}/${name}"); then
          rm -f "${GATEWAY_DIR}/.dl07r.$$" || true
          apply_failed=1
        fi
      fi
    elif [[ "$kind" == MAN ]]; then
      if [[ "$action" == CORRUPT ]]; then
        apply_failed=1
        continue
      fi
      if [[ "$name" == override-file ]]; then
        if [[ -n "${OVERRIDE_FILE:-}" ]]; then
          if [[ "$action" == RESTORE ]]; then
            local ovr_dir
            ovr_dir=$(dirname "$OVERRIDE_FILE")
            if ! (umask 077; cp -p "$bak/override-file" "${ovr_dir}/.dl07r.$$" \
                && chmod 600 "${ovr_dir}/.dl07r.$$" \
                && dl07_verify_file_digest "${ovr_dir}/.dl07r.$$" "$exp_sha" "$exp_sz" \
                && mv -f "${ovr_dir}/.dl07r.$$" "$OVERRIDE_FILE"); then
              rm -f "${ovr_dir}/.dl07r.$$" || true
              apply_failed=1
            fi
          elif [[ "$action" == DELETE ]]; then
            rm -f "$OVERRIDE_FILE" || apply_failed=1
          fi
        fi
        continue
      fi
      if [[ "$name" == final-compose-file ]]; then
        if [[ "${DL07_DEFER_FC_TO_DL26:-0}" == 1 ]]; then
          continue
        fi
        local fc="${DL07_BACKUP_FINAL_COMPOSE_FILE:-${FINAL_COMPOSE_FILE:-}}"
        if [[ -n "$fc" && "${DL07_FINAL_COMPOSE_RESTORE_ALLOWED:-0}" == 1 ]]; then
          local fc_rc=0
          if python3 -I -B - "$fc" "$bak/final-compose-file" "$action" "$exp_sha" "$exp_sz" "${DL07_FINAL_COMPOSE_WRITTEN_SHA:-}" "${DL07_FINAL_COMPOSE_WRITTEN_SZ:-0}" "${DL07_TX_TOKEN:-}" "${DL07_FINAL_COMPOSE_WRITTEN_SEQ:-0}" "${DL07_BACKUP_FINAL_COMPOSE_MODE:-}" <<'PY_DL07_REST_FC'; then
import fcntl, hashlib, json, os, shutil, stat, sys
fc, bak_file, action, exp_sha, exp_sz_s, wr_sha, wr_sz_s, tx_token, wr_seq_s, exp_mode_s = sys.argv[1:11]
def parse_restore_mode(mode_s):
    if isinstance(mode_s, str) and len(mode_s) == 4 and all(c in "01234567" for c in mode_s):
        val = int(mode_s, 8)
        if (val & ~0o777) == 0:
            return val
    return 0o600
fc_abs = os.path.abspath(fc)
canon_dir = os.path.realpath(os.path.dirname(fc_abs)) or "."
canon_dst = os.path.join(canon_dir, os.path.basename(fc_abs))
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size, st

def load_owner_state(owner_path):
    if not os.path.lexists(owner_path):
        return {}, None
    st_o = os.lstat(owner_path)
    if not stat.S_ISREG(st_o.st_mode) or st_o.st_uid != os.getuid():
        sys.exit(1)
    with open(owner_path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        sys.exit(1)
    if raw.get("version") == 2 and isinstance(raw.get("entries"), dict):
        entries = dict(raw["entries"])
        return entries, entries.get(canon_dst)
    entries = {}
    l_dev, l_ino = raw.get("dev"), raw.get("ino")
    l_sha, l_sz = raw.get("sha256"), raw.get("size")
    cands = [canon_dst]
    if os.path.isdir(canon_dir):
        for fname in sorted(os.listdir(canon_dir)):
            if not fname.startswith("."):
                c = os.path.join(canon_dir, fname)
                if c != canon_dst:
                    cands.append(c)
    for cand in cands:
        if not os.path.lexists(cand):
            continue
        try:
            st_c = os.lstat(cand)
        except OSError:
            continue
        if not stat.S_ISREG(st_c.st_mode):
            continue
        if l_dev is not None and l_ino is not None:
            if st_c.st_dev == l_dev and st_c.st_ino == l_ino:
                entries[cand] = raw
                break
        elif l_sha is not None and l_sz is not None and st_c.st_size == int(l_sz):
            c_sha, c_sz, _ = digest_regular(cand)
            if c_sha == l_sha and c_sz == int(l_sz):
                entries[cand] = raw
                break
    return entries, entries.get(canon_dst)

def write_owner_entry(owner_path, entries, entry):
    new_entries = dict(entries)
    new_entries[canon_dst] = entry
    doc = {"version": 2, "entries": new_entries}
    tmp_o = os.path.join(os.path.dirname(owner_path) or ".", f".dl07o.{os.getpid()}")
    try:
        fd = os.open(tmp_o, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, 0o600)
            fh.write(json.dumps(doc, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fd)
        os.replace(tmp_o, owner_path)
    finally:
        if os.path.lexists(tmp_o):
            os.unlink(tmp_o)

lock_path = os.path.join(canon_dir, ".dl07-final-compose.lock")
if not os.path.isdir(canon_dir):
    sys.exit(0)
lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lfd, fcntl.LOCK_EX)
    owner_path = os.path.join(canon_dir, ".dl07-final-compose.owner")
    if not os.path.lexists(owner_path):
        sys.exit(2)
    entries, owner_doc = load_owner_state(owner_path)
    if not isinstance(owner_doc, dict) or owner_doc.get("adopted") or owner_doc.get("owner") != tx_token or int(owner_doc.get("seq", -1)) != int(wr_seq_s):
        sys.exit(2)
    if not os.path.lexists(fc):
        sys.exit(2)
    cur_sha, cur_sz, cur_st = digest_regular(fc)
    if cur_sha != wr_sha or cur_sz != int(wr_sz_s):
        sys.exit(2)
    if "dev" in owner_doc and "ino" in owner_doc:
        if cur_st.st_dev != owner_doc["dev"] or cur_st.st_ino != owner_doc["ino"]:
            sys.exit(2)
    next_seq = int(owner_doc["seq"]) + 1
    if action == "RESTORE":
        restore_mode = parse_restore_mode(exp_mode_s)
        tmp_path = os.path.join(canon_dir, f".dl07r.{os.getpid()}")
        try:
            shutil.copy2(bak_file, tmp_path)
            os.chmod(tmp_path, restore_mode)
            act_sha, act_sz, _ = digest_regular(tmp_path)
            if act_sha != exp_sha or act_sz != int(exp_sz_s):
                raise RuntimeError("restored digest mismatch")
            os.replace(tmp_path, fc)
        finally:
            if os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        st_res = os.lstat(fc)
        write_owner_entry(owner_path, entries, {
            "seq": next_seq, "owner": None, "pending": False, "adopted": False,
            "sha256": exp_sha, "size": int(exp_sz_s),
            "dev": st_res.st_dev, "ino": st_res.st_ino,
        })
    elif action == "DELETE":
        os.unlink(fc)
        write_owner_entry(owner_path, entries, {
            "seq": next_seq, "owner": None, "pending": False, "adopted": False,
            "sha256": None, "size": None,
        })
finally:
    os.close(lfd)
PY_DL07_REST_FC
            :
          else
            fc_rc=$?
            if [[ "$fc_rc" == 2 ]]; then
              DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
            else
              apply_failed=1
            fi
          fi
        fi
        continue
      fi
      if [[ "$name" == ca ]]; then
        if [[ "$action" == CA_ABSENT && ( -e "${GATEWAY_DIR}/ca" || -L "${GATEWAY_DIR}/ca" ) ]]; then
          if [[ "${DL86_TX_CA_OWNED:-0}" == 1 ]]; then
            if python3 -I -B -c 'import hashlib, os, stat, sys
ca_dir, exp_dir, exp_cert, exp_key = sys.argv[1:5]
def valid_sha(v):
    return isinstance(v, str) and len(v) == 64 and all(c in "0123456789abcdef" for c in v)
if not exp_dir or not valid_sha(exp_cert) or not valid_sha(exp_key):
    sys.exit(1)
st_d = os.lstat(ca_dir)
if not stat.S_ISDIR(st_d.st_mode) or st_d.st_uid != os.getuid() or stat.S_IMODE(st_d.st_mode) != 0o700:
    sys.exit(1)
if os.path.realpath(ca_dir) != exp_dir:
    sys.exit(1)
if sorted(os.listdir(ca_dir)) != ["ca.crt", "key.pem"]:
    sys.exit(1)
expected = {"ca.crt": (exp_cert, None), "key.pem": (exp_key, 0o600)}
for fname, (exp_sha, exp_mode) in expected.items():
    fp = os.path.join(ca_dir, fname)
    st_f = os.lstat(fp)
    if not stat.S_ISREG(st_f.st_mode) or st_f.st_uid != os.getuid() or st_f.st_nlink != 1:
        sys.exit(1)
    if exp_mode is not None and stat.S_IMODE(st_f.st_mode) != exp_mode:
        sys.exit(1)
    with open(fp, "rb") as fh:
        if hashlib.sha256(fh.read()).hexdigest() != exp_sha:
            sys.exit(1)
' "${GATEWAY_DIR}/ca" "${DL86_TX_CA_DIR:-}" "${DL86_TX_CA_CERT_SHA:-}" "${DL86_TX_CA_KEY_SHA:-}"; then
              rm -rf -- "${GATEWAY_DIR}/ca" || apply_failed=1
            else
              apply_failed=1
            fi
          fi
        fi
        continue
      fi
      if [[ "$name" == tls-dir ]]; then
        if [[ "$action" == TLS_ABSENT ]]; then
          if [[ "${DL86_TX_TLS_OWNED:-0}" != 1 ]]; then
            continue
          fi
          if [[ ! -e "${GATEWAY_DIR}/tls" && ! -L "${GATEWAY_DIR}/tls" ]]; then
            continue
          fi
          if ! python3 -I -B -c 'import hashlib, json, os, stat, sys
tls_dir, exp_dir, exp_digests_raw = sys.argv[1:4]
if not exp_dir or not exp_digests_raw:
    sys.exit(1)
try:
    exp_digests = json.loads(exp_digests_raw)
except Exception:
    sys.exit(1)
def valid_sha(v):
    return isinstance(v, str) and len(v) == 64 and all(c in "0123456789abcdef" for c in v)
if (
    not isinstance(exp_digests, dict)
    or not {"server.crt", "key.pem"}.issubset(exp_digests.keys())
    or not set(exp_digests.keys()).issubset({"server.crt", "key.pem", "ca.crt"})
    or not all(valid_sha(v) for v in exp_digests.values())
):
    sys.exit(1)
st_d = os.lstat(tls_dir)
if not stat.S_ISDIR(st_d.st_mode) or st_d.st_uid != os.getuid() or stat.S_IMODE(st_d.st_mode) != 0o700:
    sys.exit(1)
if os.path.realpath(tls_dir) != exp_dir:
    sys.exit(1)
entries = os.listdir(tls_dir)
if set(entries) != set(exp_digests.keys()) or len(entries) != len(exp_digests):
    sys.exit(1)
for fname, exp_sha in exp_digests.items():
    fp = os.path.join(tls_dir, fname)
    st_f = os.lstat(fp)
    if not stat.S_ISREG(st_f.st_mode) or st_f.st_uid != os.getuid() or st_f.st_nlink != 1:
        sys.exit(1)
    if fname == "key.pem" and stat.S_IMODE(st_f.st_mode) != 0o600:
        sys.exit(1)
    with open(fp, "rb") as fh:
        if hashlib.sha256(fh.read()).hexdigest() != exp_sha:
            sys.exit(1)
' "${GATEWAY_DIR}/tls" "${DL86_TX_TLS_DIR:-}" "${DL86_TX_TLS_DIGESTS:-}"; then
            apply_failed=1
            continue
          fi
        fi
        local -a rb_tls_args=(restore-tls-backup --gateway-dir "$GATEWAY_DIR" --action "$action")
        [[ "$action" != TLS_PRESENT ]] || rb_tls_args+=(--backup-dir "$bak/tls")
        if [[ "${DL_IN_INSTALL_LOCK:-0}" == 1 ]]; then
          rb_tls_args+=(--install-lock "$GATEWAY_DIR/install.lock" --in-install-lock --install-lock-fd 8)
        fi
        dl28_run_stderr_to_log dl29_run_tls_gateway "${rb_tls_args[@]}" >/dev/null || apply_failed=1
        continue
      fi
      if [[ "$name" == private/ENTERPRISE_OTP_HMAC_KEY ]]; then
        local otp_pre_state="absent" otp_bak_arg="-"
        if [[ "$action" == RESTORE ]]; then
          otp_pre_state="present"
          otp_bak_arg="$bak/private/ENTERPRISE_OTP_HMAC_KEY"
        fi
        dl28_run_stderr_to_log dl06_run_compose_gen dl28-otp-restore "$GATEWAY_DIR/private" "$otp_pre_state" "$exp_sha" "$exp_sz" "$otp_bak_arg" "${DL28_OTP_POST_ARMED:-0}" "${DL28_OTP_POST_EXISTS:-0}" "${DL28_OTP_POST_SHA:-}" "${DL28_OTP_POST_WRITER:-}" || apply_failed=1
        continue
      fi
      if [[ "$action" == RESTORE ]]; then
        if ! (umask 077; cp -p "$bak/$name" "${GATEWAY_DIR}/.dl07r.$$" \
            && chmod 600 "${GATEWAY_DIR}/.dl07r.$$" \
            && dl07_verify_file_digest "${GATEWAY_DIR}/.dl07r.$$" "$exp_sha" "$exp_sz" \
            && mv -f "${GATEWAY_DIR}/.dl07r.$$" "${GATEWAY_DIR}/${name}"); then
          rm -f "${GATEWAY_DIR}/.dl07r.$$" || true
          apply_failed=1
        fi
      elif [[ "$action" == DELETE ]]; then
        rm -f "${GATEWAY_DIR}/${name}" || apply_failed=1
      fi
    fi
  done <<< "$plan_out"
  for f in "$GATEWAY_DIR"/gateway-*; do
    [[ -e "$f" || -L "$f" ]] || continue
    name=$(basename "$f")
    if grep -Fxq -- "$name" "$bak/gw-releases"; then
      grep_rc=0
    else
      grep_rc=$?
    fi
    if [[ "$grep_rc" == 1 ]]; then
      if [[ -n "${DL86_TX_GW_DIR:-}" && "$name" == "$DL86_TX_GW_DIR" ]]; then
        rm -rf -- "$f" || apply_failed=1
      fi
    elif [[ "$grep_rc" != 0 ]]; then
      apply_failed=1
    fi
  done
  return "$apply_failed"
}

_dl07_verify_destinations() {
  local plan_out="$1"
  DL07_RESTORE_PLAN="$plan_out" python3 -I -B - "$GATEWAY_DIR" "${OVERRIDE_FILE:-}" "${DL07_BACKUP_FINAL_COMPOSE_FILE:-${FINAL_COMPOSE_FILE:-}}" <<'PY'
import hashlib, os, stat, sys
gw_dir, ovr_file, fc_file = sys.argv[1:4]
def digest_regular(path, expected_mode=None):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
        raise RuntimeError("unsafe restored file: " + path)
    if expected_mode is not None and stat.S_IMODE(st.st_mode) != expected_mode:
        raise RuntimeError(f"unsafe restored mode {oct(stat.S_IMODE(st.st_mode))} for {path}")
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size

if os.path.lexists(gw_dir):
    gw_st = os.lstat(gw_dir)
    if not stat.S_ISDIR(gw_st.st_mode) or gw_st.st_uid != os.getuid() or stat.S_IMODE(gw_st.st_mode) != 0o700:
        raise RuntimeError("unsafe secrets dir: " + gw_dir)

for ln in os.environ.get("DL07_RESTORE_PLAN", "").splitlines():
    if not ln.strip():
        continue
    kind, action, name, exp_sha, exp_sz_s = ln.split(" ")
    expected_mode = 0o600
    if kind == "ENV":
        dst = os.path.join(gw_dir, name)
    elif kind == "MAN":
        if name == "override-file":
            if not ovr_file:
                continue
            dst = ovr_file
        elif name == "final-compose-file":
            if not fc_file or os.environ.get("DL07_FC_CHECK", "0") != "1":
                continue
            dst = fc_file
            fc_mode_s = os.environ.get("DL07_FC_RESTORE_MODE", "")
            if len(fc_mode_s) == 4 and all(c in "01234567" for c in fc_mode_s) and (int(fc_mode_s, 8) & ~0o777) == 0:
                expected_mode = int(fc_mode_s, 8)
            else:
                expected_mode = 0o600
        elif name == "ca":
            if action == "CA_ABSENT" and os.environ.get("DL86_VERIFY_CA_ABSENT", "0") == "1" and os.path.lexists(os.path.join(gw_dir, "ca")):
                raise RuntimeError("ca still present")
            continue
        elif name == "tls-dir":
            tls_dst = os.path.join(gw_dir, "tls")
            if action == "TLS_ABSENT":
                if os.environ.get("DL86_VERIFY_TLS_ABSENT", "0") == "1" and os.path.lexists(tls_dst):
                    raise RuntimeError("tls still present")
            elif action == "TLS_PRESENT":
                st_t = os.lstat(tls_dst)
                if stat.S_ISLNK(st_t.st_mode) or not stat.S_ISDIR(st_t.st_mode):
                    raise RuntimeError("tls missing or symlink")
                h = hashlib.sha256()
                cnt = 0
                for cur, dirs, files in os.walk(tls_dst, followlinks=False):
                    dirs.sort()
                    files.sort()
                    for d in dirs:
                        dp = os.path.join(cur, d)
                        if os.path.islink(dp):
                            raise RuntimeError("symlink in tls dir: " + dp)
                        h.update(("D:" + os.path.relpath(dp, tls_dst) + "\n").encode("utf-8"))
                    for f in files:
                        fp = os.path.join(cur, f)
                        fsha, fsz = digest_regular(fp, expected_mode=(0o600 if f == "key.pem" else None))
                        fmode = stat.S_IMODE(os.lstat(fp).st_mode)
                        h.update(("F:%s:%04o:%s:%d\n" % (os.path.relpath(fp, tls_dst), fmode, fsha, fsz)).encode("utf-8"))
                        cnt += 1
                if h.hexdigest() != exp_sha or cnt != int(exp_sz_s):
                    raise RuntimeError("restored tls-dir mismatch")
            else:
                raise RuntimeError("unexpected tls-dir action: " + action)
            continue
        else:
            dst = os.path.join(gw_dir, name)
    else:
        raise RuntimeError("unknown kind: " + kind)
    if action == "DELETE":
        if os.path.lexists(dst):
            raise RuntimeError("deleted file still present: " + dst)
    elif action == "RESTORE":
        act_sha, act_sz = digest_regular(dst, expected_mode=expected_mode)
        if act_sz != int(exp_sz_s) or act_sha != exp_sha:
            raise RuntimeError("restored destination mismatch: " + dst)
    else:
        raise RuntimeError("unexpected action: " + action)
PY
}

_dl07_check_fc_ownership() {
  local fc="${DL07_BACKUP_FINAL_COMPOSE_FILE:-${FINAL_COMPOSE_FILE:-}}"
  DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
  if [[ -z "$fc" || ( "${DL07_FINAL_COMPOSE_TOUCHED:-0}" != 1 && "${DL07_FINAL_COMPOSE_PENDING:-0}" != 1 ) ]]; then
    return 0
  fi
  local chk_out="" chk_rc=0 status="" seq_out="" sha_out="" sz_out=""
  if chk_out=$(python3 -I -B - "$fc" "${DL07_TX_TOKEN:-}" "${DL07_FINAL_COMPOSE_TOUCHED:-0}" "${DL07_FINAL_COMPOSE_PENDING:-0}" \
    "${DL07_FINAL_COMPOSE_WRITTEN_SEQ:-0}" "${DL07_FINAL_COMPOSE_WRITTEN_SHA:-}" "${DL07_FINAL_COMPOSE_WRITTEN_SZ:-0}" \
    "${DL07_BACKUP_FC_SEQ:-0}" "${DL07_BACKUP_FINAL_COMPOSE_STATE:-}" "${DL07_BACKUP_FINAL_COMPOSE_SHA:-}" "${DL07_BACKUP_FINAL_COMPOSE_SZ:-0}" <<'PY_DL07_CHK_FC'
import fcntl, hashlib, json, os, stat, sys
fc, tx_token, touched_s, pending_s, wr_seq_s, wr_sha, wr_sz_s, bak_seq_s, exp_state, exp_sha, exp_sz_s = sys.argv[1:12]
fc_abs = os.path.abspath(fc)
canon_dir = os.path.realpath(os.path.dirname(fc_abs)) or "."
canon_dst = os.path.join(canon_dir, os.path.basename(fc_abs))
if not os.path.isdir(canon_dir):
    sys.exit(0 if touched_s != "1" and exp_state != "present" else 1)

def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size, st

def matches_backup():
    if exp_state == "present":
        if not os.path.lexists(fc):
            return False
        s, z, _ = digest_regular(fc)
        return s == exp_sha and z == int(exp_sz_s or "0")
    return not os.path.lexists(fc)

def load_owner_state(owner_path):
    if not os.path.lexists(owner_path):
        return {}, None
    st_o = os.lstat(owner_path)
    if not stat.S_ISREG(st_o.st_mode) or st_o.st_uid != os.getuid():
        sys.exit(1)
    with open(owner_path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        sys.exit(1)
    if raw.get("version") == 2 and isinstance(raw.get("entries"), dict):
        entries = dict(raw["entries"])
        return entries, entries.get(canon_dst)
    entries = {}
    l_dev, l_ino = raw.get("dev"), raw.get("ino")
    l_sha, l_sz = raw.get("sha256"), raw.get("size")
    cands = [canon_dst]
    if os.path.isdir(canon_dir):
        for fname in sorted(os.listdir(canon_dir)):
            if not fname.startswith("."):
                c = os.path.join(canon_dir, fname)
                if c != canon_dst:
                    cands.append(c)
    for cand in cands:
        if not os.path.lexists(cand):
            continue
        try:
            st_c = os.lstat(cand)
        except OSError:
            continue
        if not stat.S_ISREG(st_c.st_mode):
            continue
        if l_dev is not None and l_ino is not None:
            if st_c.st_dev == l_dev and st_c.st_ino == l_ino:
                entries[cand] = raw
                break
        elif l_sha is not None and l_sz is not None and st_c.st_size == int(l_sz):
            c_sha, c_sz, _ = digest_regular(cand)
            if c_sha == l_sha and c_sz == int(l_sz):
                entries[cand] = raw
                break
    return entries, entries.get(canon_dst)

def write_owner_entry(owner_path, entries, entry):
    new_entries = dict(entries)
    new_entries[canon_dst] = entry
    doc = {"version": 2, "entries": new_entries}
    tmp_o = os.path.join(os.path.dirname(owner_path) or ".", f".dl07o.{os.getpid()}")
    try:
        fd = os.open(tmp_o, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, 0o600)
            fh.write(json.dumps(doc, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fd)
        os.replace(tmp_o, owner_path)
    finally:
        if os.path.lexists(tmp_o):
            os.unlink(tmp_o)

lock_path = os.path.join(canon_dir, ".dl07-final-compose.lock")
lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lfd, fcntl.LOCK_EX)
    owner_path = os.path.join(canon_dir, ".dl07-final-compose.owner")
    entries, owner_doc = load_owner_state(owner_path)
    if touched_s == "1":
        if not isinstance(owner_doc, dict) or owner_doc.get("adopted") or owner_doc.get("owner") != tx_token or int(owner_doc.get("seq", -1)) != int(wr_seq_s):
            print("SKIP")
            sys.exit(0)
        if not os.path.lexists(fc):
            print("SKIP")
            sys.exit(0)
        cur_sha, cur_sz, cur_st = digest_regular(fc)
        if cur_sha != wr_sha or cur_sz != int(wr_sz_s):
            print("SKIP")
            sys.exit(0)
        if "dev" in owner_doc and "ino" in owner_doc:
            if cur_st.st_dev != owner_doc["dev"] or cur_st.st_ino != owner_doc["ino"]:
                print("SKIP")
                sys.exit(0)
        print(f"ALLOW {wr_seq_s} {wr_sha} {wr_sz_s}")
        sys.exit(0)

    # Pending reconciliation: failure/signal between setting DL07_FINAL_COMPOSE_PENDING=1 and TOUCHED/SKIP.
    if not isinstance(owner_doc, dict):
        if int(bak_seq_s) == 0 and matches_backup():
            print("SKIP")
            sys.exit(0)
        sys.exit(1)
    cur_seq = int(owner_doc.get("seq", -1))
    if owner_doc.get("owner") == tx_token:
        if owner_doc.get("adopted"):
            print("SKIP")
            sys.exit(0)
        c_sha = owner_doc.get("sha256")
        c_sz = owner_doc.get("size")
        if os.path.lexists(fc) and c_sha is not None and c_sz is not None:
            cur_sha, cur_sz, cur_st = digest_regular(fc)
            if cur_sha == c_sha and cur_sz == int(c_sz):
                write_owner_entry(owner_path, entries, {
                    "seq": cur_seq, "owner": tx_token, "pending": False, "adopted": False,
                    "sha256": cur_sha, "size": cur_sz,
                    "dev": cur_st.st_dev, "ino": cur_st.st_ino,
                })
                print(f"ALLOW {cur_seq} {cur_sha} {cur_sz}")
                sys.exit(0)
        if matches_backup():
            write_owner_entry(owner_path, entries, {
                "seq": cur_seq, "owner": None, "pending": False, "adopted": False,
                "sha256": exp_sha if exp_state == "present" else None,
                "size": int(exp_sz_s) if exp_state == "present" else None,
            })
            print("SKIP")
            sys.exit(0)
        sys.exit(1)
    if cur_seq == int(bak_seq_s):
        if matches_backup():
            print("SKIP")
            sys.exit(0)
        sys.exit(1)
    print("SKIP")
finally:
    os.close(lfd)
PY_DL07_CHK_FC
); then
    read -r status seq_out sha_out sz_out <<< "$chk_out"
    if [[ "$status" == ALLOW ]]; then
      DL07_FINAL_COMPOSE_WRITTEN_SEQ="$seq_out"
      DL07_FINAL_COMPOSE_WRITTEN_SHA="$sha_out"
      DL07_FINAL_COMPOSE_WRITTEN_SZ="$sz_out"
      DL07_FINAL_COMPOSE_RESTORE_ALLOWED=1
    fi
    return 0
  else
    return 1
  fi
}

_dl07_verify_destinations_wrapper() {
  local fc_chk="${DL07_FINAL_COMPOSE_RESTORE_ALLOWED:-0}"
  if [[ "${DL07_DEFER_FC_TO_DL26:-0}" == 1 || "${DL07_SKIP_FC_VERIFY:-0}" == 1 ]]; then
    fc_chk=0
  fi
  DL07_FC_CHECK="$fc_chk" \
  DL07_FC_RESTORE_MODE="${DL07_BACKUP_FINAL_COMPOSE_MODE:-}" \
  DL86_VERIFY_CA_ABSENT="${DL86_TX_CA_OWNED:-0}" \
  DL86_VERIFY_TLS_ABSENT="${DL86_TX_TLS_OWNED:-0}" \
  _dl07_verify_destinations "$1"
}

_dl08_preserve_py() {
  python3 -I -B - "$@" <<'PY_DL08_PRESERVE'
import hashlib, json, os, stat, sys, tempfile

dst_dir, src_bak, src_rec = sys.argv[1:4]
st_dir = os.lstat(dst_dir)
if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
    raise RuntimeError("invalid recovery dir")
os.chmod(dst_dir, 0o700)

def _read_regular(path):
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not a regular file: " + path)
    with open(path, "rb") as fh:
        data = fh.read()
    return data, hashlib.sha256(data).hexdigest()

def _write_private(path, data):
    fd, tmp_p = tempfile.mkstemp(prefix=os.path.basename(path) + ".tmp-", dir=dst_dir)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_p, path)
    except BaseException:
        try:
            os.unlink(tmp_p)
        except FileNotFoundError:
            pass
        raise
    dfd = os.open(dst_dir, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)

dst_bak = ""
if src_bak and os.path.lexists(src_bak):
    bak_bytes, bak_sha = _read_regular(src_bak)
    cand_bak = os.path.join(dst_dir, "dl08-pre-state.bak")
    _write_private(cand_bak, bak_bytes)
    check_bytes, check_sha = _read_regular(cand_bak)
    if check_sha != bak_sha or check_bytes != bak_bytes:
        raise RuntimeError("backup copy mismatch")
    dst_bak = cand_bak

dst_rec = ""
if src_rec and os.path.lexists(src_rec):
    rec_bytes, _ = _read_regular(src_rec)
    rec_doc = json.loads(rec_bytes.decode("utf-8"))
    if not isinstance(rec_doc, dict):
        raise RuntimeError("invalid recovery metadata")
    if dst_bak:
        rec_doc["backup_path"] = dst_bak
    elif not rec_doc.get("pre_exists"):
        rec_doc["backup_path"] = ""
    out_bytes = (json.dumps(rec_doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    cand_rec = os.path.join(dst_dir, "dl08-state-recovery.json")
    _write_private(cand_rec, out_bytes)
    verify_bytes, _ = _read_regular(cand_rec)
    if verify_bytes != out_bytes:
        raise RuntimeError("recovery metadata copy mismatch")
    dst_rec = cand_rec

print(dst_bak, dst_rec, sep="\x1f")
PY_DL08_PRESERVE
}

_dl08_preserve_recovery_files() {
  local target_dir="${1:-}" rec_root="" rec_dir="" out_dir=""
  if [[ -n "${DL08_RECOVERY_DIR:-}" && ! -L "$DL08_RECOVERY_DIR" && -d "$DL08_RECOVERY_DIR" ]]; then
    if [[ -n "${DL08_STATE_RECOVERY_FILE:-}" && "$DL08_STATE_RECOVERY_FILE" == "$DL08_RECOVERY_DIR/dl08-state-recovery.json" && -f "$DL08_STATE_RECOVERY_FILE" && ! -L "$DL08_STATE_RECOVERY_FILE" ]]; then
      if [[ "${DL08_STATE_PRE_EXISTS:-0}" != 1 || ( -n "${DL08_STATE_PRE_BACKUP:-}" && "$DL08_STATE_PRE_BACKUP" == "$DL08_RECOVERY_DIR/dl08-pre-state.bak" && -f "$DL08_STATE_PRE_BACKUP" && ! -L "$DL08_STATE_PRE_BACKUP" ) ]]; then
        return 0
      fi
    fi
  fi
  if [[ -z "${DL08_STATE_RECOVERY_FILE:-}" || -L "${DL08_STATE_RECOVERY_FILE:-}" || ! -f "${DL08_STATE_RECOVERY_FILE:-}" ]]; then
    if [[ -z "${DL08_STATE_PRE_BACKUP:-}" || -L "${DL08_STATE_PRE_BACKUP:-}" || ! -f "${DL08_STATE_PRE_BACKUP:-}" ]]; then
      return 1
    fi
  fi
  if [[ -n "$target_dir" && ! -L "$target_dir" && -d "$target_dir" && -w "$target_dir" ]]; then
    out_dir="$target_dir"
  else
    rec_root="${STATE_DIR:-${DEPLOY_DIR:-${GATEWAY_DIR:-}}}"
    if [[ -z "$rec_root" && -n "${DL08_STATE_PATH:-}" ]]; then
      rec_root=$(dirname "$DL08_STATE_PATH" 2>/dev/null || true)
    fi
    if [[ -z "$rec_root" ]]; then
      rec_root="${SECURE_TMP_BASE:-}"
    fi
    [[ -n "$rec_root" ]] || return 1
    (umask 077; mkdir -p "$rec_root" 2>/dev/null || true)
    rec_dir=$(umask 077; mktemp -d "${rec_root}/.dl08-recovery.XXXXXX" 2>/dev/null || true)
    [[ -n "$rec_dir" && -d "$rec_dir" ]] || return 1
    out_dir="$rec_dir"
  fi
  local preserved_tsv="" new_bak="" new_rec=""
  if ! preserved_tsv=$(dl28_run_stderr_to_log _dl08_preserve_py "$out_dir" "${DL08_STATE_PRE_BACKUP:-}" "${DL08_STATE_RECOVERY_FILE:-}"); then
    if [[ -n "$rec_dir" && -d "$rec_dir" ]]; then
      rm -rf -- "$rec_dir" 2>/dev/null || true
    fi
    return 1
  fi
  IFS=$'\x1f' read -r new_bak new_rec <<< "$preserved_tsv"
  DL08_RECOVERY_DIR="$out_dir"
  if [[ -n "$new_bak" ]]; then
    DL08_STATE_PRE_BACKUP="$new_bak"
  fi
  if [[ -n "$new_rec" ]]; then
    DL08_STATE_RECOVERY_FILE="$new_rec"
  fi
  return 0
}

dl08_restore_saved_state() {
  local defer_preserve=0
  if [[ "${1:-}" == "--defer-preserve" ]]; then
    defer_preserve=1
  fi
  if [[ "${DL08_STATE_ROLLBACK_ARMED:-0}" != 1 ]]; then
    return 0
  fi
  local rc=0
  if [[ "${DL08_STATE_META_COMMITTED:-0}" != 1 ]]; then
    if [[ -n "${DL08_STATE_RECOVERY_FILE:-}" && -f "${DL08_STATE_RECOVERY_FILE:-}" && ! -L "${DL08_STATE_RECOVERY_FILE:-}" ]]; then
      local dl08_rec_tsv="" dl08_rec_changed=0 dl08_rec_state_path=""
      dl08_rec_tsv=$(dl28_run_stderr_to_log run_python_code 'import json,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); print(d.get("state_path",""), 1 if d.get("changed") else 0, 1 if d.get("pre_exists") else 0, d.get("backup_path",""), 1 if d.get("post_exists") else 0, int(d.get("post_gen", 0)), d.get("post_sha256",""), d.get("pre_sha256",""), 1 if d.get("pre_gen_exists") else 0, int(d.get("pre_gen", 0)), d.get("phase") or "commit", sep="\x1f")' "$DL08_STATE_RECOVERY_FILE") || {
        if [[ "$defer_preserve" != 1 ]]; then
          local had_dir="${DL08_RECOVERY_DIR:-}"
          if _dl08_preserve_recovery_files && [[ -z "$had_dir" && -n "${DL08_RECOVERY_DIR:-}" ]]; then
            printf 'Rollback incomplete; private state recovery backup preserved at: %s\n' "$DL08_RECOVERY_DIR" >&2
          fi
        fi
        return 1
      }
      IFS=$'\x1f' read -r dl08_rec_state_path dl08_rec_changed DL08_STATE_PRE_EXISTS DL08_STATE_PRE_BACKUP DL08_STATE_COMMITTED_EXISTS DL08_STATE_COMMITTED_GEN DL08_STATE_COMMITTED_SHA DL08_STATE_PRE_SHA DL08_STATE_PRE_GEN_EXISTS DL08_STATE_PRE_GEN DL08_STATE_RECOVERY_PHASE <<< "$dl08_rec_tsv"
      if [[ -n "$dl08_rec_state_path" ]]; then
        DL08_STATE_PATH="$dl08_rec_state_path"
      fi
      if [[ "$dl08_rec_changed" != 1 ]]; then
        DL08_STATE_ROLLBACK_ARMED=0
        return 0
      fi
    else
      DL08_STATE_ROLLBACK_ARMED=0
      return 0
    fi
  fi
  if [[ -z "${DL08_STATE_PATH:-}" ]]; then
    DL08_STATE_ROLLBACK_ARMED=0
    return 0
  fi
  dl28_run_stderr_to_log dl06_run_compose_gen dl08-state-restore \
    "$DL08_STATE_PATH" \
    "$DL08_STATE_COMMITTED_EXISTS" \
    "$DL08_STATE_COMMITTED_SHA" \
    "$DL08_STATE_PRE_EXISTS" \
    "$DL08_STATE_PRE_BACKUP" \
    "${DL08_STATE_COMMITTED_GEN:-0}" \
    "${DL08_STATE_PRE_SHA:-}" \
    "${DL08_STATE_PRE_GEN_EXISTS:-0}" \
    "${DL08_STATE_PRE_GEN:-0}" \
    "${DL08_STATE_RECOVERY_PHASE:-commit}" || rc=$?
  if [[ "$rc" == 0 ]]; then
    DL08_STATE_ROLLBACK_ARMED=0
    return 0
  fi
  if [[ "$defer_preserve" != 1 ]]; then
    local had_dir="${DL08_RECOVERY_DIR:-}"
    if _dl08_preserve_recovery_files && [[ -z "$had_dir" && -n "${DL08_RECOVERY_DIR:-}" ]]; then
      printf 'Rollback incomplete; private state recovery backup preserved at: %s\n' "$DL08_RECOVERY_DIR" >&2
    fi
  fi
  return "$rc"
}

dl07_restore_publication() {
  local mode="restore" defer_cleanup=0
  case "${1:-}" in
    "") ;;
    --defer-cleanup) defer_cleanup=1 ;;
    --verify-only) mode="verify_only" ;;
    *) return 1 ;;
  esac
  local bak="${DL07_BACKUP_DIR:-}" bak_parent="${DL07_BACKUP_PARENT:-}" inv_sha="${DL07_BACKUP_INVENTORY_SHA:-}" restore_failed=0 recovery_root="" recovery_dir="" plan_out=""
  local saved_int_trap="" saved_term_trap="" defer_sig_scope=0 deferred_sig=""
  if [[ "$mode" != verify_only && -n "${DL86_GATEWAY_RESERVATION_ID:-}" && -n "${GATEWAY_DIR:-}" ]]; then
    local -a dl86_rel_args=(release-reservation --gateway-dir "$GATEWAY_DIR" --reservation-id "$DL86_GATEWAY_RESERVATION_ID")
    if [[ "${DL_IN_INSTALL_LOCK:-0}" == 1 ]]; then
      dl86_rel_args+=(--install-lock "$GATEWAY_DIR/install.lock" --in-install-lock --install-lock-fd 8)
    fi
    dl28_run_stderr_to_log dl29_run_tls_gateway "${dl86_rel_args[@]}" >/dev/null 2>&1 || true
    DL86_GATEWAY_RESERVATION_ID=""
  fi
  if [[ "$mode" != verify_only && "${DL08_STATE_ROLLBACK_ARMED:-0}" == 1 ]]; then
    dl08_restore_saved_state --defer-preserve || restore_failed=1
  fi
  if [[ "${DL07_BACKUP_ARMED:-0}" != 1 && "${DL07_PUBLICATION_BACKED_UP:-0}" != 1 ]]; then
    if [[ "$mode" != verify_only && "${DL28_OTP_PREBAK_READY:-0}" == 1 ]]; then
      dl28_restore_otp_pre_bak || restore_failed=$?
    fi
    if [[ "$restore_failed" != 0 && "${DL08_STATE_ROLLBACK_ARMED:-0}" == 1 ]]; then
      local had_dl08_dir="${DL08_RECOVERY_DIR:-}"
      if _dl08_preserve_recovery_files && [[ -z "$had_dl08_dir" && -n "${DL08_RECOVERY_DIR:-}" ]]; then
        printf 'Rollback incomplete; private state recovery backup preserved at: %s\n' "$DL08_RECOVERY_DIR" >&2
      fi
    fi
    return "$restore_failed"
  fi
  if [[ "${DL07_IN_TRAP_RESTORE:-0}" != 1 ]]; then
    defer_sig_scope=1
    DL07_RESTORE_DEFERRED_SIG=""
    saved_int_trap=$(trap -p INT 2>/dev/null || true)
    saved_term_trap=$(trap -p TERM 2>/dev/null || true)
    trap 'DL07_RESTORE_DEFERRED_SIG=130' INT
    trap 'DL07_RESTORE_DEFERRED_SIG=143' TERM
  fi
  DL07_BACKUP_ARMED=0
  DL07_PUBLICATION_BACKED_UP=0
  DL07_RECOVERY_DIR=""
  DL07_RETAINED_BACKUP_DIR=""
  if [[ -z "$bak" || -L "$bak" || ! -d "$bak" || ! -r "$bak" || ! -x "$bak" ]]; then
    restore_failed=1
  elif [[ ! "$inv_sha" =~ ^[0-9a-f]{64}$ || ! -f "$bak/inventory.sha256" || -L "$bak/inventory.sha256" || ! -r "$bak/inventory.sha256" \
      || ! -f "$bak/env-manifest" || -L "$bak/env-manifest" || ! -r "$bak/env-manifest" \
      || ! -f "$bak/manifest" || -L "$bak/manifest" || ! -r "$bak/manifest" \
      || ! -f "$bak/gw-releases" || -L "$bak/gw-releases" || ! -r "$bak/gw-releases" ]]; then
    restore_failed=1
  else
    if ! plan_out=$(python3 -I -B - "$bak" "$inv_sha" <<'PY_DL07_PLAN'
import hashlib, os, stat, sys
bak, expected_inv_sha = sys.argv[1:3]
MANAGED = {
    "postgres.env", "rustfs.env", "rustfs-init.env",
    "mega2.env", "website-db-init.env", "megaui-collab.env", "megaui-next.env",
}
REQUIRED_MANIFEST = {
    ".generation.json", "deploy-local.compose.yml", "dlwb-override.yml", "gateway.json", "scope-labels.yml",
    "rustfs-secret", "admin-token", "auth-secret", "collab-token", "mail-token", "push-token", "ca",
    "tls-dir", "private/ENTERPRISE_OTP_HMAC_KEY",
}
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size

def verify_tls_dir(root, exp_sha, exp_cnt_s):
    try:
        exp_cnt = int(exp_cnt_s)
        st = os.lstat(root)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False
        h = hashlib.sha256()
        cnt = 0
        seen_names = set()
        for cur, dirs, files in os.walk(root, followlinks=False):
            if dirs:
                return False
            files.sort()
            for f in files:
                fp = os.path.join(cur, f)
                fsha, fsz = digest_regular(fp)
                fmode = stat.S_IMODE(os.lstat(fp).st_mode)
                if f == "key.pem" and fmode != 0o600:
                    return False
                h.update(("F:%s:%04o:%s:%d\n" % (os.path.relpath(fp, root), fmode, fsha, fsz)).encode("utf-8"))
                seen_names.add(f)
                cnt += 1
        return cnt == exp_cnt and h.hexdigest() == exp_sha and "server.crt" in seen_names and "key.pem" in seen_names
    except (OSError, RuntimeError, ValueError):
        return False

inv_path = os.path.join(bak, "inventory.sha256")
actual_inv_sha, _ = digest_regular(inv_path)
if actual_inv_sha != expected_inv_sha:
    raise RuntimeError("inventory.sha256 digest mismatch")
with open(inv_path, "r", encoding="utf-8") as fh:
    inv_lines = fh.read().splitlines()
if len(inv_lines) != 4:
    raise RuntimeError("malformed inventory.sha256")
meta_parts = inv_lines[0].split(" ")
if len(meta_parts) not in (3, 4) or meta_parts[0] != "meta" or meta_parts[1] not in ("0", "1") or meta_parts[2] not in ("0", "1"):
    raise RuntimeError("malformed inventory meta")
if len(meta_parts) == 4:
    m_mode = meta_parts[3]
    if m_mode != "-" and (len(m_mode) != 4 or any(c not in "01234567" for c in m_mode) or (int(m_mode, 8) & ~0o777) != 0):
        raise RuntimeError("malformed inventory fc mode")
expected_man = set(REQUIRED_MANIFEST)
if meta_parts[1] == "1":
    expected_man.add("override-file")
if meta_parts[2] == "1":
    expected_man.add("final-compose-file")
inv_specs = {}
for ln in inv_lines[1:]:
    parts = ln.split(" ")
    if len(parts) != 4:
        raise RuntimeError("malformed inventory entry")
    iname, isha, isz_s, icnt_s = parts
    if iname not in ("manifest", "env-manifest", "gw-releases") or iname in inv_specs:
        raise RuntimeError("unexpected inventory entry: " + iname)
    inv_specs[iname] = (isha, int(isz_s), int(icnt_s))
if set(inv_specs) != {"manifest", "env-manifest", "gw-releases"}:
    raise RuntimeError("missing inventory entry")

verified_lines = {}
for iname in ("manifest", "env-manifest", "gw-releases"):
    exp_sha, exp_sz, exp_cnt = inv_specs[iname]
    ipath = os.path.join(bak, iname)
    act_sha, act_sz = digest_regular(ipath)
    if act_sha != exp_sha or act_sz != exp_sz:
        raise RuntimeError("inventory digest/size mismatch: " + iname)
    with open(ipath, "r", encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    if any(not ln for ln in lines) or len(lines) != exp_cnt:
        raise RuntimeError("inventory line count mismatch: " + iname)
    verified_lines[iname] = lines

gw_seen = set()
for gname in verified_lines["gw-releases"]:
    if not gname or "/" in gname or gname in (".", "..") or not gname.startswith("gateway-") or any(c.isspace() for c in gname):
        raise RuntimeError("invalid gw-releases line")
    if gname in gw_seen:
        raise RuntimeError("duplicate gw-releases line")
    gw_seen.add(gname)

def verify_payload(bfile, exp_sha, sz_str):
    try:
        exp_sz = int(sz_str)
    except ValueError as exc:
        raise RuntimeError("invalid size") from exc
    if exp_sz < 0:
        raise RuntimeError("negative size")
    try:
        act_sha, act_sz = digest_regular(bfile)
    except (OSError, RuntimeError):
        return False
    return act_sz == exp_sz and act_sha == exp_sha

emitted = []
env_seen = set()
for ln in verified_lines["env-manifest"]:
    parts = ln.split(" ")
    if len(parts) != 4:
        raise RuntimeError("malformed env-manifest line")
    state, name, sha, sz_str = parts
    if not name or "/" in name or name in (".", "..") or any(c.isspace() for c in name) or name in env_seen:
        raise RuntimeError("invalid or duplicate env name")
    env_seen.add(name)
    if state == "absent":
        if sha != "-" or sz_str != "0":
            raise RuntimeError("malformed absent env-manifest entry")
        emitted.append(f"ENV DELETE {name} - 0")
    elif state == "present":
        bfile = os.path.join(bak, "env", name)
        emitted.append(f"ENV RESTORE {name} {sha} {int(sz_str)}" if verify_payload(bfile, sha, sz_str) else f"ENV CORRUPT {name} - 0")
    else:
        raise RuntimeError("invalid env state")
if MANAGED - env_seen:
    raise RuntimeError("incomplete env-manifest")

man_seen = set()
for ln in verified_lines["manifest"]:
    parts = ln.split(" ")
    if len(parts) != 4:
        raise RuntimeError("malformed manifest line")
    state, name, sha, sz_str = parts
    if not name or ("/" in name and name != "private/ENTERPRISE_OTP_HMAC_KEY") or name in (".", "..") or name in man_seen:
        raise RuntimeError("invalid or duplicate manifest name")
    man_seen.add(name)
    if name == "ca":
        if state not in ("present", "absent") or sha != "-" or sz_str != "0":
            raise RuntimeError("malformed ca manifest entry")
        emitted.append(f"MAN CA_{state.upper()} ca - 0")
        continue
    if name == "tls-dir":
        if state == "absent":
            if sha != "-" or sz_str != "0":
                raise RuntimeError("malformed absent tls-dir manifest entry")
            emitted.append("MAN TLS_ABSENT tls-dir - 0")
        elif state == "present":
            bdir = os.path.join(bak, "tls")
            emitted.append(f"MAN TLS_PRESENT tls-dir {sha} {int(sz_str)}" if verify_tls_dir(bdir, sha, sz_str) else "MAN CORRUPT tls-dir - 0")
        else:
            raise RuntimeError("invalid tls-dir state")
        continue
    if state == "absent":
        if sha != "-" or sz_str != "0":
            raise RuntimeError("malformed absent manifest entry")
        emitted.append(f"MAN DELETE {name} - 0")
    elif state == "present":
        bfile = os.path.join(bak, name)
        emitted.append(f"MAN RESTORE {name} {sha} {int(sz_str)}" if verify_payload(bfile, sha, sz_str) else f"MAN CORRUPT {name} - 0")
    else:
        raise RuntimeError("invalid manifest state")
if man_seen != expected_man:
    raise RuntimeError("incomplete manifest")

for row in emitted:
    print(row)
PY_DL07_PLAN
); then
      restore_failed=1
      plan_out=""
    fi
  fi
  if [[ "$restore_failed" == 0 ]]; then
    if [[ "$mode" == restore ]]; then
      if [[ "${DL07_DEFER_FC_TO_DL26:-0}" != 1 ]] && ! _dl07_check_fc_ownership; then
        restore_failed=1
      else
        _dl07_apply_restore_plan "$bak" "$plan_out" || restore_failed=1
        if [[ "$restore_failed" == 0 && ( -e "${GATEWAY_DIR:-}/.tls-activation.pending.json" || -L "${GATEWAY_DIR:-}/.tls-activation.pending.json" ) ]]; then
          local -a dl29_rec_args=(recover-gateway --gateway-dir "$GATEWAY_DIR")
          if [[ "${DL_IN_INSTALL_LOCK:-0}" == 1 ]]; then
            dl29_rec_args+=(--install-lock "$GATEWAY_DIR/install.lock" --in-install-lock --install-lock-fd 8)
          fi
          dl28_run_stderr_to_log dl29_run_tls_gateway "${dl29_rec_args[@]}" >/dev/null || restore_failed=1
        fi
        if [[ "$restore_failed" == 0 ]]; then
          _dl07_verify_destinations_wrapper "$plan_out" || restore_failed=1
        fi
      fi
    else
      if ! _dl07_verify_destinations_wrapper "$plan_out"; then
        if [[ "${DL07_SKIP_FC_VERIFY:-0}" != 1 ]] && ! _dl07_check_fc_ownership; then
          restore_failed=1
        else
          DL07_DEFER_FC_TO_DL26="${DL07_SKIP_FC_VERIFY:-0}" _dl07_apply_restore_plan "$bak" "$plan_out" || true
        fi
        restore_failed=1
      fi
    fi
  fi
  _dl07_finish_restore_traps() {
    if [[ "$defer_sig_scope" == 1 ]]; then
      _dl07_restore_one_trap INT "$saved_int_trap"
      _dl07_restore_one_trap TERM "$saved_term_trap"
      if [[ -n "${DL07_RESTORE_DEFERRED_SIG:-}" ]]; then
        deferred_sig="$DL07_RESTORE_DEFERRED_SIG"
        DL07_RESTORE_DEFERRED_SIG=""
        dl07_on_signal_trap "$deferred_sig"
      fi
    fi
  }
  if [[ "$restore_failed" == 0 ]]; then
    if [[ "$defer_cleanup" == 1 ]]; then
      DL07_BACKUP_ARMED=1
      _dl07_finish_restore_traps
      return 0
    fi
    DL07_BACKUP_ARMED=0
    DL07_PUBLICATION_BACKED_UP=0
    if [[ -n "$bak_parent" && -d "$bak_parent" ]]; then
      rm -rf -- "$bak_parent" || true
    fi
    DL07_BACKUP_PARENT=""
    DL07_BACKUP_DIR=""
    DL07_BACKUP_FINAL_COMPOSE_FILE=""
    DL07_BACKUP_FINAL_COMPOSE_STATE=""
    DL07_BACKUP_FINAL_COMPOSE_SHA=""
    DL07_BACKUP_FINAL_COMPOSE_SZ=""
    DL07_BACKUP_FINAL_COMPOSE_MODE=""
    DL07_BACKUP_FC_SEQ="0"
    DL07_TX_TOKEN=""
    DL07_FINAL_COMPOSE_TOUCHED=0
    DL07_FINAL_COMPOSE_PENDING=0
    DL07_FINAL_COMPOSE_WRITTEN_SEQ=""
    DL07_FINAL_COMPOSE_WRITTEN_SHA=""
    DL07_FINAL_COMPOSE_WRITTEN_SZ=""
    DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
    DL07_BACKUP_INVENTORY_SHA=""
    DL86_TX_CA_OWNED=0
    DL86_TX_CA_DIR=""
    DL86_TX_CA_CERT_SHA=""
    DL86_TX_CA_KEY_SHA=""
    DL86_TX_TLS_OWNED=0
    DL86_TX_TLS_DIR=""
    DL86_TX_TLS_DIGESTS=""
    DL86_TX_GW_DIR=""
    _dl07_finish_restore_traps
    return 0
  fi
  if [[ -n "$bak" && ! -L "$bak" && -d "$bak" && -r "$bak" && -x "$bak" ]]; then
    recovery_root="${STATE_DIR:-${GATEWAY_DIR:-}}"
    if [[ -n "$recovery_root" ]]; then
      (umask 077; mkdir -p "$recovery_root" 2>/dev/null || true)
      recovery_dir=$(umask 077; mktemp -d "${recovery_root}/.dl07-recovery.XXXXXX" 2>/dev/null || true)
    fi
    if [[ -n "$recovery_dir" && -d "$recovery_dir" ]]; then
      if python3 -I -B -c '
import hashlib, os, shutil, stat, sys
src, dst = sys.argv[1], sys.argv[2]
def _fail(err):
    raise err
def _digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size
expected_dirs = set()
expected_files = {}
for root, _dirs, files in os.walk(src, onerror=_fail, followlinks=False):
    rel = os.path.relpath(root, src)
    expected_dirs.add(rel)
    out_dir = dst if rel == "." else os.path.join(dst, rel)
    os.makedirs(out_dir, mode=0o700, exist_ok=True)
    os.chmod(out_dir, 0o700)
    for fname in files:
        sfile = os.path.join(root, fname)
        dfile = os.path.join(out_dir, fname)
        src_sha, src_sz = _digest_regular(sfile)
        shutil.copy2(sfile, dfile)
        os.chmod(dfile, 0o600)
        rel_file = fname if rel == "." else os.path.join(rel, fname)
        expected_files[rel_file] = (src_sha, src_sz)
os.chmod(dst, 0o700)
for req_dir in ("env", "gw"):
    if req_dir not in expected_dirs or not os.path.isdir(os.path.join(dst, req_dir)):
        raise RuntimeError("missing recovery directory: " + req_dir)
for req_file in ("manifest", "env-manifest", "gw-releases", "inventory.sha256"):
    if req_file not in expected_files or not os.path.isfile(os.path.join(dst, req_file)):
        raise RuntimeError("missing recovery file: " + req_file)
if expected_files["manifest"][1] <= 0 or expected_files["env-manifest"][1] <= 0 or expected_files["inventory.sha256"][1] <= 0:
    raise RuntimeError("empty recovery manifest")
copied_dirs = set()
copied_files = {}
for root, _dirs, files in os.walk(dst, onerror=_fail, followlinks=False):
    rel = os.path.relpath(root, dst)
    copied_dirs.add(rel)
    for fname in files:
        dfile = os.path.join(root, fname)
        rel_file = fname if rel == "." else os.path.join(rel, fname)
        copied_files[rel_file] = _digest_regular(dfile)
if copied_dirs != expected_dirs or copied_files != expected_files:
    raise RuntimeError("recovery backup digest/inventory mismatch")
' "$bak" "$recovery_dir"; then
        DL07_RECOVERY_DIR="$recovery_dir"
        if [[ "${DL08_STATE_ROLLBACK_ARMED:-0}" == 1 ]]; then
          _dl08_preserve_recovery_files "$recovery_dir" || true
        fi
        DL07_BACKUP_ARMED=0
        DL07_PUBLICATION_BACKED_UP=0
        if [[ -n "$bak_parent" && -d "$bak_parent" ]]; then
          rm -rf -- "$bak_parent" || true
        fi
        DL07_BACKUP_PARENT=""
        DL07_BACKUP_DIR=""
        DL07_BACKUP_FINAL_COMPOSE_FILE=""
        DL07_BACKUP_INVENTORY_SHA=""
        printf 'Rollback incomplete; private recovery backup preserved at: %s\n' "$recovery_dir" >&2
        _dl07_finish_restore_traps
        return 1
      fi
      rm -rf -- "$recovery_dir" 2>/dev/null || true
    fi
    DL07_RETAINED_BACKUP_DIR="$bak"
    printf 'Rollback incomplete; recovery backup remains at: %s\n' "$bak" >&2
  else
    printf 'Rollback incomplete; backup missing or inaccessible: %s\n' "${bak:-<unset>}" >&2
  fi
  if [[ "${DL08_STATE_ROLLBACK_ARMED:-0}" == 1 ]]; then
    local had_dl08_dir="${DL08_RECOVERY_DIR:-}"
    if _dl08_preserve_recovery_files && [[ -z "$had_dl08_dir" && -n "${DL08_RECOVERY_DIR:-}" ]]; then
      printf 'Rollback incomplete; private state recovery backup preserved at: %s\n' "$DL08_RECOVERY_DIR" >&2
    fi
  fi
  _dl07_finish_restore_traps
  return 1
}

_dl07_sync_fc_owner_after_dl26_restore() {
  local fc="${DL07_BACKUP_FINAL_COMPOSE_FILE:-${FINAL_COMPOSE_FILE:-}}"
  if [[ -z "$fc" || ( "${DL07_FINAL_COMPOSE_TOUCHED:-0}" != 1 && "${DL07_FINAL_COMPOSE_PENDING:-0}" != 1 ) ]]; then
    return 0
  fi
  python3 -I -B -c '
import fcntl, hashlib, json, os, stat, sys
fc, tx_token, exp_state, exp_sha, exp_sz_s = sys.argv[1:6]
fc_abs = os.path.abspath(fc)
canon_dir = os.path.realpath(os.path.dirname(fc_abs)) or "."
canon_dst = os.path.join(canon_dir, os.path.basename(fc_abs))
owner_path = os.path.join(canon_dir, ".dl07-final-compose.owner")
if not os.path.isdir(canon_dir) or not os.path.lexists(owner_path):
    sys.exit(0)
st_o = os.lstat(owner_path)
if not stat.S_ISREG(st_o.st_mode) or st_o.st_uid != os.getuid():
    sys.exit(1)
lock_path = os.path.join(canon_dir, ".dl07-final-compose.lock")
lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lfd, fcntl.LOCK_EX)
    with open(owner_path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict) or raw.get("version") != 2 or not isinstance(raw.get("entries"), dict):
        sys.exit(0)
    entries = dict(raw["entries"])
    cur = entries.get(canon_dst)
    if not isinstance(cur, dict) or cur.get("owner") != tx_token:
        sys.exit(0)
    next_seq = int(cur.get("seq", 0)) + 1
    if exp_state == "present" and os.path.lexists(fc):
        st_f = os.lstat(fc)
        if not stat.S_ISREG(st_f.st_mode):
            sys.exit(1)
        h = hashlib.sha256()
        with open(fc, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        if h.hexdigest() != exp_sha or st_f.st_size != int(exp_sz_s or "0"):
            sys.exit(0)
        entries[canon_dst] = {
            "seq": next_seq, "owner": None, "pending": False, "adopted": False,
            "sha256": exp_sha, "size": int(exp_sz_s or "0"),
            "dev": st_f.st_dev, "ino": st_f.st_ino,
        }
    elif exp_state != "present" and not os.path.lexists(fc):
        entries[canon_dst] = {
            "seq": next_seq, "owner": None, "pending": False, "adopted": False,
            "sha256": None, "size": None,
        }
    else:
        sys.exit(0)
    doc = {"version": 2, "entries": entries}
    tmp_o = os.path.join(canon_dir, f".dl07o.{os.getpid()}")
    try:
        fd = os.open(tmp_o, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, 0o600)
            fh.write(json.dumps(doc, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fd)
        os.replace(tmp_o, owner_path)
    finally:
        if os.path.lexists(tmp_o):
            os.unlink(tmp_o)
finally:
    os.close(lfd)
' "$fc" "${DL07_TX_TOKEN:-}" "${DL07_BACKUP_FINAL_COMPOSE_STATE:-}" "${DL07_BACKUP_FINAL_COMPOSE_SHA:-}" "${DL07_BACKUP_FINAL_COMPOSE_SZ:-0}"
}

_dl07_combined_restore() {
  local dl07_active=0 dl26_active=0
  DL07_COMBINED_RC_07=0
  DL07_COMBINED_RC_26=0
  DL07_COMBINED_RC_08=0
  DL07_IN_TRAP_RESTORE=1
  if [[ ( "${DL07_BACKUP_ARMED:-0}" == 1 || "${DL07_PUBLICATION_BACKED_UP:-0}" == 1 || "${DL28_OTP_PREBAK_READY:-0}" == 1 ) && "${DL07_PUBLICATION_COMMITTED:-0}" != 1 ]]; then
    dl07_active=1
  fi
  if [[ "${DL26_OVERRIDE_SNAP_READY:-0}" == 1 && "${DL07_PUBLICATION_COMMITTED:-0}" != 1 ]]; then
    dl26_active=1
  fi
  if [[ "$dl07_active" == 1 && "$dl26_active" == 1 ]]; then
    if [[ "${DL26_FINAL_COMPOSE_PUBLISHED:-0}" == 1 ]]; then
      local dl07_fc_chk_rc=0 dl07_skip_fc_verify=0
      _dl07_check_fc_ownership || dl07_fc_chk_rc=$?
      if [[ "$dl07_fc_chk_rc" != 0 ]]; then
        DL07_COMBINED_RC_07="$dl07_fc_chk_rc"
        dl07_skip_fc_verify=1
      elif [[ "${DL07_FINAL_COMPOSE_RESTORE_ALLOWED:-0}" != 1 ]]; then
        DL26_FINAL_COMPOSE_PUBLISHED=0
        dl07_skip_fc_verify=1
      fi
      DL07_DEFER_FC_TO_DL26=1 dl07_restore_publication --defer-cleanup || DL07_COMBINED_RC_07=$?
      dl26_restore_published_overrides || DL07_COMBINED_RC_26=$?
      DL26_OVERRIDE_SNAP_READY=0
      DL26_REQUIRE_SNAP_DIGEST=0
      if [[ "$dl07_fc_chk_rc" == 0 && "${DL07_FINAL_COMPOSE_RESTORE_ALLOWED:-0}" == 1 ]]; then
        _dl07_sync_fc_owner_after_dl26_restore || DL07_COMBINED_RC_07=$?
      fi
      if [[ "${DL07_COMBINED_RC_26:-0}" != 0 ]]; then
        dl07_skip_fc_verify=1
      fi
      DL07_SKIP_FC_VERIFY="$dl07_skip_fc_verify" dl07_restore_publication --verify-only || DL07_COMBINED_RC_07=$?
    else
      dl07_restore_publication --defer-cleanup || DL07_COMBINED_RC_07=$?
      dl26_restore_published_overrides || DL07_COMBINED_RC_26=$?
      DL26_OVERRIDE_SNAP_READY=0
      DL26_REQUIRE_SNAP_DIGEST=0
      dl07_restore_publication --verify-only || DL07_COMBINED_RC_07=$?
    fi
    DL07_BACKUP_ARMED=0
    DL07_PUBLICATION_BACKED_UP=0
  elif [[ "$dl07_active" == 1 ]]; then
    dl07_restore_publication || DL07_COMBINED_RC_07=$?
    DL07_BACKUP_ARMED=0
    DL07_PUBLICATION_BACKED_UP=0
  elif [[ "$dl26_active" == 1 ]]; then
    dl26_restore_published_overrides || DL07_COMBINED_RC_26=$?
    DL26_OVERRIDE_SNAP_READY=0
    DL26_REQUIRE_SNAP_DIGEST=0
  fi
  if [[ "${DL08_STATE_ROLLBACK_ARMED:-0}" == 1 && "${DL07_PUBLICATION_COMMITTED:-0}" != 1 ]]; then
    dl08_restore_saved_state || DL07_COMBINED_RC_08=$?
  fi
  DL07_IN_TRAP_RESTORE=0
}

dl07_die_pub() {
  local wiped="${1:-0}" zh_pre="$2" en_pre="$3" zh_post="$4" en_post="$5" dl07_rc=0 dl26_rc=0 dl08_rc=0 msg=""
  trap '' INT TERM
  local DL07_COMBINED_RC_07=0 DL07_COMBINED_RC_26=0 DL07_COMBINED_RC_08=0
  _dl07_combined_restore
  dl07_rc="$DL07_COMBINED_RC_07"
  dl26_rc="$DL07_COMBINED_RC_26"
  dl08_rc="$DL07_COMBINED_RC_08"
  if [[ "$wiped" == 1 ]]; then
    msg=$(ui_text "$zh_post" "$en_post")
  else
    msg=$(ui_text "$zh_pre" "$en_pre")
  fi
  if [[ "$dl07_rc" != 0 || "$dl26_rc" != 0 || "$dl08_rc" != 0 ]]; then
    msg="${msg/；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。/；本地配置文件回滚未完全成功，已删除的数据卷也无法通过文件回滚恢复。}"
    msg="${msg/; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback./; local config file rollback was incomplete, and removed Docker volumes cannot be restored by file rollback.}"
  fi
  if [[ "$dl07_rc" != 0 ]]; then
    if [[ -n "${DL28_OTP_RETAINED_BACKUP_DIR:-}" ]]; then
      msg=$(ui_text "${msg} OTP 密钥回滚未完全成功，恢复备份保留在：${DL28_OTP_RETAINED_BACKUP_DIR}" "${msg} OTP key rollback was incomplete; recovery backup retained at: ${DL28_OTP_RETAINED_BACKUP_DIR}")
    elif [[ -n "${DL07_RECOVERY_DIR:-}" ]]; then
      msg=$(ui_text "${msg} 发布回滚未完全成功，已保留私密恢复备份：${DL07_RECOVERY_DIR}" "${msg} Publication rollback was incomplete; private recovery backup preserved at: ${DL07_RECOVERY_DIR}")
    elif [[ -n "${DL07_RETAINED_BACKUP_DIR:-}" ]]; then
      msg=$(ui_text "${msg} 发布回滚未完全成功，原恢复备份保留在：${DL07_RETAINED_BACKUP_DIR}" "${msg} Publication rollback was incomplete; recovery backup remains at: ${DL07_RETAINED_BACKUP_DIR}")
    else
      msg=$(ui_text "${msg} 发布回滚未完全成功，备份丢失或不可访问：${DL07_BACKUP_DIR:-}" "${msg} Publication rollback was incomplete; backup missing or inaccessible: ${DL07_BACKUP_DIR:-}")
    fi
    if [[ -n "${DL08_RECOVERY_DIR:-}" && "${DL08_RECOVERY_DIR:-}" != "${DL07_RECOVERY_DIR:-}" ]]; then
      msg=$(ui_text "${msg} 状态回滚未完全成功，已保留私密状态恢复备份：${DL08_RECOVERY_DIR}" "${msg} State rollback was incomplete; private state recovery backup preserved at: ${DL08_RECOVERY_DIR}")
    fi
  elif [[ -n "${DL08_RECOVERY_DIR:-}" ]]; then
    msg=$(ui_text "${msg} 状态回滚未完全成功，已保留私密状态恢复备份：${DL08_RECOVERY_DIR}" "${msg} State rollback was incomplete; private state recovery backup preserved at: ${DL08_RECOVERY_DIR}")
  fi
  if [[ "$dl26_rc" != 0 ]]; then
    msg=$(ui_text "${msg} 回滚未完全成功，已保留快照备份：${DL26_RETAINED_BACKUP_DIR:-}" "${msg} Rollback was incomplete; snapshot backup retained at: ${DL26_RETAINED_BACKUP_DIR:-}")
  fi
  die "$msg"
}

dl07_restore_and_die() {
  local zh="$1" en="$2" dl07_rc=0 rc=1
  local msg_zh="$zh" msg_en="$en"
  dl07_restore_publication || dl07_rc=$?
  if [[ "$dl07_rc" != 0 ]]; then
    rc="$dl07_rc"
    [[ "$rc" -gt 1 ]] || rc=3
    if [[ -n "${DL28_OTP_RETAINED_BACKUP_DIR:-}" ]]; then
      msg_zh="${msg_zh} OTP 密钥回滚未完全成功，恢复备份保留在：${DL28_OTP_RETAINED_BACKUP_DIR}"
      msg_en="${msg_en} OTP key rollback was incomplete; recovery backup retained at: ${DL28_OTP_RETAINED_BACKUP_DIR}"
    elif [[ -n "${DL07_RECOVERY_DIR:-}" ]]; then
      msg_zh="${msg_zh} 发布回滚未完全成功，已保留私密恢复备份：${DL07_RECOVERY_DIR}"
      msg_en="${msg_en} Publication rollback was incomplete; private recovery backup preserved at: ${DL07_RECOVERY_DIR}"
    elif [[ -n "${DL07_RETAINED_BACKUP_DIR:-}" ]]; then
      msg_zh="${msg_zh} 发布回滚未完全成功，原恢复备份保留在：${DL07_RETAINED_BACKUP_DIR}"
      msg_en="${msg_en} Publication rollback was incomplete; recovery backup remains at: ${DL07_RETAINED_BACKUP_DIR}"
    else
      msg_zh="${msg_zh} 发布回滚未完全成功。"
      msg_en="${msg_en} Publication rollback was incomplete."
    fi
    dl06_die_code "$rc" "$msg_zh" "$msg_en"
  fi
  die "$(ui_text "$zh" "$en")"
}

dl07_restore_and_die_code() {
  local orig_rc="$1" zh="$2" en="$3" dl07_rc=0 rc="$1"
  local msg_zh="$zh" msg_en="$en"
  dl07_restore_publication || dl07_rc=$?
  if [[ "$dl07_rc" != 0 ]]; then
    rc="$dl07_rc"
    [[ "$rc" -gt 1 ]] || rc=3
    if [[ -n "${DL28_OTP_RETAINED_BACKUP_DIR:-}" ]]; then
      msg_zh="${msg_zh} OTP 密钥回滚未完全成功，恢复备份保留在：${DL28_OTP_RETAINED_BACKUP_DIR}"
      msg_en="${msg_en} OTP key rollback was incomplete; recovery backup retained at: ${DL28_OTP_RETAINED_BACKUP_DIR}"
    elif [[ -n "${DL07_RECOVERY_DIR:-}" ]]; then
      msg_zh="${msg_zh} 发布回滚未完全成功，已保留私密恢复备份：${DL07_RECOVERY_DIR}"
      msg_en="${msg_en} Publication rollback was incomplete; private recovery backup preserved at: ${DL07_RECOVERY_DIR}"
    elif [[ -n "${DL07_RETAINED_BACKUP_DIR:-}" ]]; then
      msg_zh="${msg_zh} 发布回滚未完全成功，原恢复备份保留在：${DL07_RETAINED_BACKUP_DIR}"
      msg_en="${msg_en} Publication rollback was incomplete; recovery backup remains at: ${DL07_RETAINED_BACKUP_DIR}"
    else
      msg_zh="${msg_zh} 发布回滚未完全成功。"
      msg_en="${msg_en} Publication rollback was incomplete."
    fi
  fi
  dl06_die_code "$rc" "$msg_zh" "$msg_en"
}

dl07_on_exit_trap() {
  local rc=$? restore_rc=0
  trap '' INT TERM
  local DL07_COMBINED_RC_07=0 DL07_COMBINED_RC_26=0 DL07_COMBINED_RC_08=0
  _dl07_combined_restore
  if [[ "$DL07_COMBINED_RC_07" != 0 ]]; then
    restore_rc="$DL07_COMBINED_RC_07"
  elif [[ "$DL07_COMBINED_RC_26" != 0 ]]; then
    restore_rc="$DL07_COMBINED_RC_26"
  elif [[ "$DL07_COMBINED_RC_08" != 0 ]]; then
    restore_rc="$DL07_COMBINED_RC_08"
  fi
  if [[ "$restore_rc" != 0 && "$rc" == 0 ]]; then
    rc=$restore_rc
  fi
  if [[ "${DL07_SAVED_EXIT_TRAP:-}" == *cleanup_tmp* ]] && declare -F cleanup_tmp >/dev/null 2>&1; then
    cleanup_tmp || true
  fi
  return "$rc"
}

dl07_on_signal_trap() {
  local sig_rc="$1"
  trap '' INT TERM
  local DL07_COMBINED_RC_07=0 DL07_COMBINED_RC_26=0
  _dl07_combined_restore
  if [[ "$sig_rc" == 130 && "${DL07_SAVED_INT_TRAP:-}" == *tui_interrupted* ]] && declare -F tui_interrupted >/dev/null 2>&1; then
    tui_interrupted
  fi
  exit "$sig_rc"
}
dl07_arm_rollback_traps() {
  if [[ "${DL07_TRAPS_ARMED:-0}" == 1 ]]; then
    return 0
  fi
  DL07_SAVED_EXIT_TRAP=$(trap -p EXIT || true)
  DL07_SAVED_INT_TRAP=$(trap -p INT || true)
  DL07_SAVED_TERM_TRAP=$(trap -p TERM || true)
  trap 'dl07_on_signal_trap 130' INT
  trap 'dl07_on_signal_trap 143' TERM
  trap 'dl07_on_exit_trap' EXIT
  DL07_TRAPS_ARMED=1
}

_dl07_restore_one_trap() {
  local sig="$1" saved="${2:-}"
  case "$sig:$saved" in
    EXIT:*"'dl07_on_exit_trap'"*) trap 'dl07_on_exit_trap' EXIT ;;
    EXIT:*"'cleanup_tmp'"*) trap cleanup_tmp EXIT ;;
    EXIT:*"''"*) trap '' EXIT ;;
    EXIT:*) trap - EXIT ;;
    INT:*"'dl07_on_signal_trap 130'"*) trap 'dl07_on_signal_trap 130' INT ;;
    INT:*"'tui_interrupted'"*) trap tui_interrupted INT ;;
    INT:*"'cleanup_tmp; exit 130'"*) trap 'cleanup_tmp; exit 130' INT ;;
    INT:*"'exit 130'"*) trap 'exit 130' INT ;;
    INT:*"''"*) trap '' INT ;;
    INT:*) trap - INT ;;
    TERM:*"'dl07_on_signal_trap 143'"*) trap 'dl07_on_signal_trap 143' TERM ;;
    TERM:*"'cleanup_tmp; exit 143'"*) trap 'cleanup_tmp; exit 143' TERM ;;
    TERM:*"'exit 143'"*) trap 'exit 143' TERM ;;
    TERM:*"''"*) trap '' TERM ;;
    TERM:*) trap - TERM ;;
  esac
}

dl07_disarm_rollback_traps() {
  DL07_TRAPS_ARMED=0
  _dl07_restore_one_trap EXIT "${DL07_SAVED_EXIT_TRAP:-}"
  _dl07_restore_one_trap INT "${DL07_SAVED_INT_TRAP:-}"
  _dl07_restore_one_trap TERM "${DL07_SAVED_TERM_TRAP:-}"
}

dl07_backup_envs() {
  dl07_backup_publication
}

dl07_restore_envs() {
  dl07_restore_publication
}

dl27_check_wizard_external_topology() {
  local state_db_mode="" state_db_rc=0
  if [[ -n "${STATE_DIR:-}" && ( -e "${STATE_DIR}/deploy-state.json" || -L "${STATE_DIR}/deploy-state.json" ) ]]; then
    if state_db_mode=$(run_python_code '
import json, os, stat, sys
path = sys.argv[1]
flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
fd = os.open(path, flags)
fd_owned = False
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("saved state must be a regular file")
    fh = os.fdopen(fd, "r", encoding="utf-8")
    fd_owned = True
except BaseException:
    if not fd_owned:
        os.close(fd)
    raise
with fh:
    doc = json.load(fh)
if not isinstance(doc, dict):
    raise ValueError("saved state must be a JSON object")
vals = doc.get("values")
if vals is None:
    vals = {}
elif not isinstance(vals, dict):
    raise ValueError("saved state values must be a JSON object")
if "database.mode" in vals:
    db_mode = vals["database.mode"]
    if not isinstance(db_mode, str) or db_mode not in ("local", "external"):
        raise ValueError("invalid database.mode")
else:
    db_mode = None
state_proj = vals.get("deployment.project_name")
if state_proj is not None and not isinstance(state_proj, str):
    raise ValueError("invalid deployment.project_name")
cur_proj = sys.argv[2] if len(sys.argv) > 2 else ""
if db_mode == "external" and (not state_proj or not cur_proj or state_proj == cur_proj):
    print("external")
' "${STATE_DIR}/deploy-state.json" "${PROJECT:-}" 2>/dev/null); then
      :
    else
      state_db_rc=$?
      die "$(ui_text "无法读取已保存状态 ${STATE_DIR}/deploy-state.json（退出码 ${state_db_rc}）；交互向导已安全中止。" "Failed to read saved state ${STATE_DIR}/deploy-state.json (exit ${state_db_rc}); interactive wizard aborted.")"
    fi
    if [[ "$state_db_mode" == external ]]; then
      die "$(ui_text "DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED：已保存状态配置了 database.mode=external，交互向导不支持外置 PostgreSQL；请改用 ./deploy-local.sh --non-interactive --set database.mode=external。" "DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED: saved state configures database.mode=external, which is unsupported in the interactive wizard; use ./deploy-local.sh --non-interactive --set database.mode=external.")"
    fi
  fi
  if [[ -n "${GATEWAY_DIR:-}" && ( -e "${GATEWAY_DIR}/.generation.json" || -L "${GATEWAY_DIR}/.generation.json" ) ]]; then
    local gen_db_mode="" gen_db_rc=0
    if gen_db_mode=$(run_python_code '
import json, os, stat, sys
path = sys.argv[1]
flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
fd = os.open(path, flags)
fd_owned = False
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("generation metadata must be a regular file")
    fh = os.fdopen(fd, "r", encoding="utf-8")
    fd_owned = True
except BaseException:
    if not fd_owned:
        os.close(fd)
    raise
with fh:
    doc = json.load(fh)
if not isinstance(doc, dict):
    raise ValueError("generation metadata must be a JSON object")
if "database_mode" in doc:
    db_mode = doc["database_mode"]
    if not isinstance(db_mode, str) or db_mode not in ("local", "external"):
        raise ValueError("invalid database_mode")
    if db_mode == "external":
        print("external")
' "${GATEWAY_DIR}/.generation.json" 2>/dev/null); then
      :
    else
      gen_db_rc=$?
      die "$(ui_text "无法读取项目代际元数据 ${GATEWAY_DIR}/.generation.json（退出码 ${gen_db_rc}）；交互向导已安全中止。" "Failed to read project generation metadata ${GATEWAY_DIR}/.generation.json (exit ${gen_db_rc}); interactive wizard aborted.")"
    fi
    if [[ "$gen_db_mode" == external ]]; then
      die "$(ui_text "DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED：项目代际元数据标记了 database.mode=external，交互向导不支持外置 PostgreSQL；请改用 ./deploy-local.sh --non-interactive --set database.mode=external。" "DATABASE_MODE_EXTERNAL_WIZARD_UNSUPPORTED: project generation metadata records database.mode=external, which is unsupported in the interactive wizard; use ./deploy-local.sh --non-interactive --set database.mode=external.")"
    fi
  fi
}

# Before any probe can pull, compare the unpinned render to existing pins.
_dl15_preflight_refs() {
  local root
  root=$(dl_authority_root "$PROJECT") || return 2
  [[ -f "$root/deployment-manifest.json" ]] || return 0
  dl_ensure_modules || return 2
  run_python_code 'import json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[0]).resolve().parent))
from deploy_local.py import manifest as m
root, project, model, endpoint = sys.argv[1:]
with open(model, encoding="utf-8") as stream:
    rendered = json.load(stream)
services = rendered["services"]
refs = {k: v["image"] for k, v in services.items()}
env = dict(os.environ, DOCKER_HOST=endpoint)
for key in ("DOCKER_CONTEXT", "DOCKER_API_VERSION"):
    env.pop(key, None)
try:
    # DL59 publishes tag@digest. Reuse that exact digest on a repeat
    # of the same operator tag, without following a moved registry tag.
    pins = m.load_manifest(m.manifest_path(root)).get("pinned_images") or {}
    restored = {}
    for name, ref in refs.items():
        saved = (pins.get(name) or {}).get("image_ref", "")
        if "@" not in ref and saved.startswith(ref + "@sha256:"):
            restored[name] = ref
            refs[name] = saved
    m.preflight_existing_pin_refs(Path(root), project, refs, m.DockerClient(env))
except m.AuthorityError as exc:
    sys.exit(json.dumps(exc.as_dict()))
if restored:
    for name, operator in restored.items():
        services[name]["image"] = refs[name]
        services[name].setdefault("labels", {})["ai.gitmega.deploy-local.operator-image"] = operator
    with open(model, "w", encoding="utf-8") as stream:
        json.dump(rendered, stream)
' "$root" "$PROJECT" "$1" "$ENGINE_ENDPOINT"
}

_dl15_start_pinned() {
  local runner="$1" action="$2" supported="${COMPOSE_UP_PULL:-1}"
  local dl15_authority_file dl15_pin_file="$root/pinned-images-override.yml"
  local -a args=("$action")
  shift 2
  dl15_authority_file=$(dl15_authority_override_path) || return 2
  [[ -f "$dl15_authority_file" && -f "$dl15_pin_file" ]] || return 2
  if [[ "$action" == run ]]; then supported="${COMPOSE_RUN_PULL:-1}"; fi
  # The canonical last override enforces pull_policy even on older Compose.
  if [[ "$supported" == 1 ]]; then args+=(--pull never); fi
  while (( $# )); do
    case "$1" in
      --pull) [[ $# -ge 2 ]] || return 2; shift ;;
      --pull=*) ;;
      *) args+=("$1") ;;
    esac
    shift
  done
  (dl_assert_engine_pin) || return 2
  kill -0 "$pid" 2>/dev/null || return 2
  "$runner" dl15_orig_docker_compose "${args[@]}"
}

# Runtime dl15_run_guarded lives canonically in sh_40_ops.sh (emitted after this file).

apply_stack() {
  local probe_ports=0 result old_umask install_start=$SECONDS label dl06_rc=0 staged_compose dl_base_compose="" dl_ignore_legacy=""
  local -a up_args
  if ! _dl86_is_truthy "${MEGA2_TLS_DRY_RUN:-}" && ! _dl86_is_truthy "${DL45_DRY_RUN:-}"; then
    [[ -n "${ENGINE_SNAPSHOT:-}" ]] || die "$(ui_text "缺少 Docker 引擎快照，已在任何变更前停止。" "Docker engine snapshot is missing; stopped before any change.")"
    dl_assert_engine_pin
  fi
  case "${#}:${1:-}" in
    0:) ;;
    1:--probe-ports) probe_ports=1 ;;
    *) die "$(ui_text "apply_stack 参数无效。" "Invalid apply_stack arguments.")" ;;
  esac
  if [[ -z "${SCRIPT_RUNTIME_DIR:-}" && -n "${GATEWAY_DIR:-}" ]]; then
    local dl86_pre_scratch=""
    dl86_pre_scratch=$(_dl86_gate_scratch_parent "$GATEWAY_DIR") \
      || die "$(ui_text "无法分配位于持久状态目录之外的安全临时目录。未启动，也未改动任何状态。" "Cannot allocate a safe scratch directory outside persistent state. Services were not started and no state was modified.")"
    local TMPDIR="$dl86_pre_scratch"
    dl29_resolve_tls || die "$(ui_text "TLS 配置无效。未启动，也未改动任何状态。" "Invalid TLS configuration. Services were not started and no state was modified.")"
  else
    dl29_resolve_tls || die "$(ui_text "TLS 配置无效。未启动，也未改动任何状态。" "Invalid TLS configuration. Services were not started and no state was modified.")"
  fi
  if _dl86_is_truthy "${MEGA2_TLS_DRY_RUN:-}" || _dl86_is_truthy "${DL45_DRY_RUN:-}"; then
    if [[ "${ACCESS:-}" == external && "${DL29_TLS_MODE:-${MEGA2_TLS_MODE:-auto-ca}}" != "custom" ]]; then
      _dl86_run_auto_ca_gate "${GATEWAY_DIR:-}" "${BIND_IP:-}" "${DOMAIN:-}" 1
    else
      run_python_code 'import json, sys; print(json.dumps({"dry_run": True, "access": sys.argv[1], "tls_mode": sys.argv[2], "status": "dry-run-noop", "message": "dry run, nothing applied"}, sort_keys=True))' "${ACCESS:-local}" "${DL29_TLS_MODE:-${MEGA2_TLS_MODE:-auto-ca}}"
    fi
    return 0
  fi
  if [[ "${ACCESS:-}" == external && "$(_dl86_tls_mode)" != "custom" && -n "${GATEWAY_DIR:-}" ]]; then
    _dl86_check_conflict_prelock "$GATEWAY_DIR"
  fi
  dl27_check_wizard_external_topology
  dl83_require_active_endpoints
  if dl06_validate_scope_evidence 2>"$TMP_DIR/dl06-val.err"; then :; else
    dl06_rc=$?
    cat "$TMP_DIR/dl06-val.err" >&2
    dl06_die_code "$dl06_rc" \
      "作用域或宿主机目录预检失败。未创建锁，未启动，也未删除数据卷。" \
      "Scope or host volume preflight failed. Lock was not created, services were not started and volumes were preserved."
  fi
  _dl_apply_compose_and_budget
  DL_IN_INSTALL_LOCK=0
  local dl29_lock_json="" dl29_canon_gw=""
  dl29_lock_json=$(dl28_run_stderr_to_log dl29_run_tls_gateway init-install-lock --gateway-dir "$GATEWAY_DIR" --install-lock "$GATEWAY_DIR/install.lock") \
    || die "$(ui_text "无法安全初始化安装锁目录。" "Could not safely initialize install lock.")"
  dl29_canon_gw=$(run_python_code 'import json, sys
try:
    print(json.loads(sys.argv[1]).get("gateway_dir") or "")
except Exception:
    pass' "$dl29_lock_json" 2>/dev/null || true)
  if [[ -n "$dl29_canon_gw" && "$dl29_canon_gw" != "$GATEWAY_DIR" ]]; then
    if [[ "${OVERRIDE_FILE:-}" == "$GATEWAY_DIR/deploy-local.compose.yml" ]]; then
      OVERRIDE_FILE="$dl29_canon_gw/deploy-local.compose.yml"
    fi
    GATEWAY_DIR="$dl29_canon_gw"
  fi
  [[ ! -L "$GATEWAY_DIR/install.lock" && -f "$GATEWAY_DIR/install.lock" ]] \
    || die "$(ui_text "安装锁路径无效。" "Invalid install lock path.")"
  exec 8>>"$GATEWAY_DIR/install.lock"
  run_python_code '
import fcntl, os, stat, sys
lock_path = sys.argv[1]
if os.path.islink(lock_path):
    sys.exit(2)
fst = os.fstat(8)
lst = os.lstat(lock_path)
if not stat.S_ISREG(fst.st_mode) or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino):
    sys.exit(2)
fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)
' "$GATEWAY_DIR/install.lock" 8>&8 \
    || die "$(ui_text "此项目的另一次安装仍在执行。" "Another installation is running for this project.")"
  export DL28_INSTALL_LOCK_FD=8
  DL_IN_INSTALL_LOCK=1
  chmod 700 "$GATEWAY_DIR"
  if [[ -e "$GATEWAY_DIR/.tls-activation.pending.json" || -L "$GATEWAY_DIR/.tls-activation.pending.json" || -e "$GATEWAY_DIR/.tls-auto-ca.pending.json" || -L "$GATEWAY_DIR/.tls-auto-ca.pending.json" ]]; then
    dl28_run_stderr_to_log dl29_run_tls_gateway recover-gateway --gateway-dir "$GATEWAY_DIR" --install-lock "$GATEWAY_DIR/install.lock" --in-install-lock --install-lock-fd 8 >/dev/null \
      || die "$(ui_text "无法恢复中断的 TLS 激活状态。未启动，也未删除数据卷。" "Could not recover interrupted TLS activation state. Services were not started and volumes were preserved.")"
  fi
  dl27_check_wizard_external_topology
  if [[ -e "$GATEWAY_DIR/secrets-rotation.pending.json" || -L "$GATEWAY_DIR/secrets-rotation.pending.json" ]]; then
    local resume_mode="$MODE"
    [[ "$resume_mode" != storage ]] || resume_mode="storage-only"
    local resume_dir="${DEPLOY_DIR:-${STATE_DIR:-}}"
    die "$(ui_text "检测到未完成的凭据轮换待决文件 ($GATEWAY_DIR/secrets-rotation.pending.json)，请先按 docs/deployment.zh.md 在仓库根目录执行恢复（例如：MEGA2_DEPLOY_DIR=$(printf '%q' "$resume_dir") python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p $(printf '%q' "$PROJECT") --mode $(printf '%q' "$resume_mode")，无仓库检出的单脚本/管道模式请改按 docs/deployment.zh.md 中的单脚本恢复命令执行；外置 PostgreSQL 请附带原 --secret-file 参数）。" "Pending credential rotation journal found ($GATEWAY_DIR/secrets-rotation.pending.json); resume from the repository root per docs/deployment.md first (e.g. MEGA2_DEPLOY_DIR=$(printf '%q' "$resume_dir") python3 -I -B scripts/deploy_local/py/secrets_mgr.py --non-interactive -p $(printf '%q' "$PROJECT") --mode $(printf '%q' "$resume_mode"), or see docs/deployment.md for bundle/pipe-mode recovery; add the original --secret-file options for external PostgreSQL).")"
  fi
  DL26_COMPOSE_BASE_LOCK_PATH=""
  DL26_COMPOSE_BASE_LOCK_MODE=""
  DL26_FINAL_COMPOSE_PUBLISHED=0
  DL26_VERIFIED_COMPOSE_FILE=""
  local dl26_lock_target="" dl26_lpath="" dl26_rebound=""
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${FINAL_COMPOSE_FILE:-}" ]]; then
    dl26_acquire_compose_base_lock "$FINAL_COMPOSE_FILE" exclusive 1 \
      || die "$(ui_text "共享基础 Compose 文件正被另一个部署进程占用：${FINAL_COMPOSE_FILE}。未启动，也未删除数据卷。" "Shared base Compose file is locked by another installation: ${FINAL_COMPOSE_FILE}. Services were not started and volumes were preserved.")"
    if [[ -n "${COMPOSE_FILE:-}" ]]; then
      if ! dl26_lock_target=$(dl26_resolve_base_compose_target "$COMPOSE_FILE" 2>/dev/null) || [[ -z "$dl26_lock_target" ]]; then
        dl26_release_compose_base_lock
        if [[ -n "${DL26_CACHED_BASE_COMPOSE_ID:-}" ]]; then
          die "$(ui_text "基础 Compose 文件在预览后发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" "Base Compose file changed after preview: ${COMPOSE_FILE}. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
        fi
        die "$(ui_text "无法读取 Compose 文件：${COMPOSE_FILE}。未启动，也未删除数据卷。" "Could not read Compose file: ${COMPOSE_FILE}. Services were not started and volumes were preserved.")"
      fi
      DL26_VERIFIED_COMPOSE_FILE="$dl26_lock_target"
    fi
  elif [[ -n "${COMPOSE_FILE:-}" ]]; then
    if ! dl26_lock_target=$(dl26_resolve_base_compose_target "$COMPOSE_FILE" 2>/dev/null) || [[ -z "$dl26_lock_target" ]]; then
      if [[ -n "${DL26_CACHED_BASE_COMPOSE_ID:-}" ]]; then
        die "$(ui_text "基础 Compose 文件在预览后发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" "Base Compose file changed after preview: ${COMPOSE_FILE}. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
      fi
      die "$(ui_text "无法读取 Compose 文件：${COMPOSE_FILE}。未启动，也未删除数据卷。" "Could not read Compose file: ${COMPOSE_FILE}. Services were not started and volumes were preserved.")"
    fi
    if dl26_lpath=$(dl26_compose_base_lock_path "$dl26_lock_target" 2>/dev/null) && [[ -n "$dl26_lpath" && -L "$dl26_lpath" ]]; then
      die "$(ui_text "Compose 文件锁路径为符号链接，已拒绝：${dl26_lpath}" "Refusing symlinked Compose base lock: ${dl26_lpath}")"
    fi
    if dl26_compose_base_in_state_dir "$dl26_lock_target"; then
      dl26_acquire_compose_base_lock "$dl26_lock_target" shared 1 \
        || die "$(ui_text "共享基础 Compose 文件正被另一个写入进程更新：${COMPOSE_FILE}。未启动，也未删除数据卷。" "Shared base Compose file is locked by another writer: ${COMPOSE_FILE}. Services were not started and volumes were preserved.")"
    elif [[ -n "$dl26_lpath" && -f "$dl26_lpath" ]]; then
      dl26_acquire_compose_base_lock "$dl26_lock_target" shared 0 \
        || die "$(ui_text "共享基础 Compose 文件正被另一个写入进程更新：${COMPOSE_FILE}。未启动，也未删除数据卷。" "Shared base Compose file is locked by another writer: ${COMPOSE_FILE}. Services were not started and volumes were preserved.")"
    fi
    if ! dl26_rebound=$(dl26_resolve_base_compose_target "$COMPOSE_FILE" 2>/dev/null) || [[ "$dl26_rebound" != "$dl26_lock_target" ]]; then
      dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件在预览后发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" "Base Compose file changed after preview: ${COMPOSE_FILE}. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
    fi
    DL26_VERIFIED_COMPOSE_FILE="$dl26_lock_target"
  fi
  local dl26_preview_sha=""
  if [[ -n "${DL26_CACHED_BASE_COMPOSE_ID:-}" ]]; then
    local dl26_cached_path="${DL26_CACHED_BASE_COMPOSE_PATH:-${COMPOSE_FILE:-}}" dl26_cur_base_id=""
    if [[ -z "$dl26_cached_path" || "$dl26_cached_path" != "${COMPOSE_FILE:-}" ]]; then
      dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件路径在预览后发生变化，请重新预览后再应用。未启动，也未删除数据卷。" "Base Compose file path changed after preview. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
    fi
    if [[ -n "${DL26_CACHED_BASE_COMPOSE_TARGET:-}" && "$DL26_CACHED_BASE_COMPOSE_TARGET" != "${dl26_lock_target:-}" ]]; then
      dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件在预览后发生变化：${dl26_cached_path}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" "Base Compose file changed after preview: ${dl26_cached_path}. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
    fi
    if [[ -n "$dl26_lock_target" ]] && dl26_cur_base_id=$(dl26_file_identity "$dl26_lock_target" 2>/dev/null) && [[ -n "$dl26_cur_base_id" ]]; then
      :
    else
      dl26_cur_base_id="UNREADABLE"
    fi
    if [[ "$dl26_cur_base_id" != "$DL26_CACHED_BASE_COMPOSE_ID" ]]; then
      dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件在预览后发生变化：${dl26_cached_path}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" "Base Compose file changed after preview: ${dl26_cached_path}. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
    fi
    dl26_preview_sha="${DL26_CACHED_BASE_COMPOSE_SHA256:-${DL26_CACHED_BASE_COMPOSE_ID##*:}}"
    if [[ "${dl26_cur_base_id##*:}" != "$dl26_preview_sha" ]]; then
      dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件在预览后发生变化：${dl26_cached_path}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" "Base Compose file changed after preview: ${dl26_cached_path}. Run a fresh preview before applying. Services were not started and volumes were preserved.")"
    fi
  elif [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${dl26_lock_target:-}" ]]; then
    local dl26_cur_base_id=""
    if ! dl26_cur_base_id=$(dl26_file_identity "$dl26_lock_target" 2>/dev/null) || [[ -z "$dl26_cur_base_id" ]]; then
      dl26_release_compose_base_lock
      die "$(ui_text "无法读取 Compose 文件：${COMPOSE_FILE}。未启动，也未删除数据卷。" "Could not read Compose file: ${COMPOSE_FILE}. Services were not started and volumes were preserved.")"
    fi
    dl26_preview_sha="${dl26_cur_base_id##*:}"
  fi
  tui_keep_log
  tui_stepper 4
  EXTRA_COMPOSE_FILE=""
  EXTRA_BOOTSTRAP_COMPOSE=""
  DL06_LABELS_FILE=""
  DL10_FRESH_BINDS_FILE=""
  rm -f "$TMP_DIR/dl10-fresh-binds.json"
  DLWB_OVERRIDE_FILE=""
  DLWB_STATE_FILE=""
  DLWB_OVERRIDE_IMAGES_ONLY=1
  DL43_ORB_PROJECT=""
  USE_OVERRIDE=0
  DL26_BUILDER_ENV_RESET=0
  DL86_GATEWAY_RESERVATION_ID=""
  DL26_CALLER_DL_IMAGE_MEGA2=""
  DL26_CALLER_DL_IMAGE_WEB=""
  DL26_CALLER_DL_IMAGE_DBINIT=""
  DL26_CALLER_DL_IMAGE_COLLAB=""
  DL26_CALLER_DL_IMAGE_NGINX=""
  DL26_CALLER_DL_IMAGE_GATEWAY=""
  DL44_CALLER_DL_OCI_ENABLED=""
  DL44_CALLER_DL_ARTIFACTS_ENABLED=""
  DL44_CALLER_DL_OCI_MAX_UPLOAD=""
  DL28_CALLER_DL_SITE_NAME=""
  DL28_CALLER_DL_EMAIL_PROVIDER=""
  DL28_CALLER_DL_EMAIL_FROM=""
  DL28_CALLER_DL_ADMIN_EMAILS=""
  DL28_CALLER_DL_SMTP_HOST=""
  DL28_CALLER_DL_SMTP_PORT=""
  DL28_CALLER_DL_SMTP_USER=""
  DL28_CALLER_DL_SMTP_PASS=""
  DL28_CALLER_DL_RESEND_KEY=""
  DL28_CALLER_DL_GOOGLE_ID=""
  DL28_CALLER_DL_GOOGLE_SECRET=""
  DL28_CALLER_DL_GITHUB_ID=""
  DL28_CALLER_DL_GITHUB_SECRET=""
  DL28_CALLER_DL_AI_BASE=""
  DL28_CALLER_DL_AI_KEY=""
  DL28_CALLER_DL_AI_MODEL=""
  DL26_PUBLISH_PENDING=0
  DL26_PUBLISH_TRAPS_ARMED=0
  DL26_OVERRIDE_SNAP_READY=0
  DL26_REQUIRE_SNAP_DIGEST=0
  DL26_PUBLISH_STAGE_TMP=""
  DL26_PUBLISH_SAVED_UMASK=""
  DL26_PUBLISH_SAVED_INT_TRAP=""
  DL26_PUBLISH_SAVED_TERM_TRAP=""
  DL26_PUBLISH_SAVED_EXIT_TRAP=""
  export MEGA_SNOWFLAKE_REQUIRE_V2_CUTOVER=true
  reset_builder_env
  label=$(ui_text "生成部署配置" "Generating the deployment configuration")
  [[ "$ACCESS" != external ]] || label=$(ui_text "生成部署配置与 HTTPS 证书" "Generating the deployment configuration and HTTPS certificates")
  tui_task_start "$label"
  if ! result=$(dl28_run_stderr_to_log run_builder "$TMP_DIR/config.json" "$TMP_DIR/override.yml" 1); then
    die "$(ui_text "生成覆盖文件失败。未启动，也未删除数据卷。" "Could not generate the override. Services were not started and volumes were preserved.")"
  fi
  if [[ "$result" == changed ]]; then
    EXTRA_COMPOSE_FILE="$TMP_DIR/override.yml"
    if ! tui_run docker_compose config --quiet; then
      die "$(ui_text "覆盖文件没有通过 docker compose config。未启动，也未删除数据卷。" "Compose rejected the override. Services were not started and volumes were preserved.")"
    fi
  elif [[ "$result" != unchanged ]]; then
    die "$(ui_text "生成覆盖文件时返回了无法识别的结果。未启动，也未删除数据卷。" "Unexpected override result. Services were not started and volumes were preserved.")"
  fi
  local dl53_has_upgrade=0 dl53_services=""
  if [[ ",${SERVICES:-}," == *",mega2-data-migrate,"* && ",${SERVICES:-}," == *",mega2-snowflake-cutover,"* ]]; then
    dl53_has_upgrade=1
  elif [[ -f "${COMPOSE_FILE:-}" ]] && grep -q 'mega2-data-migrate' "${COMPOSE_FILE}" && grep -q 'mega2-snowflake-cutover' "${COMPOSE_FILE}"; then
    if dl53_services=$(docker_compose --profile upgrade config --services 2>>"${TUI_LOG:-/dev/stderr}"); then
      if grep -Fxq mega2-data-migrate <<<"$dl53_services" && grep -Fxq mega2-snowflake-cutover <<<"$dl53_services"; then
        dl53_has_upgrade=1
      fi
    fi
  fi
  local pg_address=postgres:5432 dl07_wiped_volumes=0 dl07_cw_err="" dl07_cw_code=""
  if [[ "$PLATFORM" == linux ]]; then pg_address="127.0.0.1:${PORT_POSTGRES:-15433}"; fi
  if [[ "${COMPOSE_FILE:-}" != "${OVERRIDE_FILE:-}" ]]; then dl_base_compose=${COMPOSE_FILE:-}; fi
  DL07_BACKUP_PARENT=""
  DL07_BACKUP_DIR=""
  DL07_BACKUP_FINAL_COMPOSE_FILE=""
  DL07_BACKUP_FINAL_COMPOSE_STATE=""
  DL07_BACKUP_FINAL_COMPOSE_SHA=""
  DL07_BACKUP_FINAL_COMPOSE_SZ=""
  DL07_BACKUP_FINAL_COMPOSE_MODE=""
  DL07_BACKUP_FC_SEQ="0"
  DL07_TX_TOKEN=""
  DL07_FINAL_COMPOSE_TOUCHED=0
  DL07_FINAL_COMPOSE_PENDING=0
  DL07_FINAL_COMPOSE_WRITTEN_SEQ=""
  DL07_FINAL_COMPOSE_WRITTEN_SHA=""
  DL07_FINAL_COMPOSE_WRITTEN_SZ=""
  DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
  DL07_BACKUP_INVENTORY_SHA=""
  DL07_RECOVERY_DIR=""
  DL07_RETAINED_BACKUP_DIR=""
  DL07_BACKUP_ARMED=0
  DL07_TRAPS_ARMED=0
  DL07_PUBLICATION_BACKED_UP=0
  DL07_PUBLICATION_COMMITTED=0
  DL86_TX_CA_OWNED=0
  DL86_TX_CA_DIR=""
  DL86_TX_CA_CERT_SHA=""
  DL86_TX_CA_KEY_SHA=""
  DL86_TX_TLS_OWNED=0
  DL86_TX_TLS_DIR=""
  DL86_TX_TLS_DIGESTS=""
  DL86_TX_GW_DIR=""
  DL07_IN_TRAP_RESTORE=0
  DL07_RESTORE_DEFERRED_SIG=""
  DL08_STATE_ROLLBACK_ARMED=0
  DL08_STATE_META_COMMITTED=0
  DL08_RECOVERY_DIR=""
  DL08_STATE_PATH=""
  DL08_STATE_PRE_EXISTS=0
  DL08_STATE_PRE_BACKUP=""
  DL08_STATE_RECOVERY_FILE=""
  DL08_STATE_COMMITTED_EXISTS=0
  DL08_STATE_COMMITTED_SHA=""
  DL08_STATE_COMMITTED_GEN=0
  DL08_STATE_PRE_SHA=""
  DL08_STATE_PRE_GEN_EXISTS=0
  DL08_STATE_PRE_GEN=0
  DL26_OVERRIDE_SNAP_READY=0
  DL26_REQUIRE_SNAP_DIGEST=0
  DL28_OTP_PREBAK_READY=0
  DL28_OTP_PREBAK_STATE=""
  DL28_OTP_PREBAK_DIR=""
  DL28_OTP_PREBAK_SHA=""
  DL28_OTP_PREBAK_SZ="0"
  DL28_OTP_EXPECT_PRE_ARMED=0
  DL28_OTP_EXPECT_PRE_SHA=""
  DL28_OTP_POST_ARMED=0
  DL28_OTP_POST_EXISTS=""
  DL28_OTP_POST_SHA=""
  DL28_OTP_POST_WRITER=""
  DL28_OTP_RETAINED_BACKUP_DIR=""
  if [[ "$ACCESS" == external ]]; then
    if [[ "$dl53_has_upgrade" == 1 ]]; then
      dl28_run_stderr_to_log docker_compose --profile upgrade config --format json >"$TMP_DIR/effective.json" \
        || die "$(ui_text "无法读取 Compose 配置。未启动，也未删除数据卷。" "Could not read the Compose configuration. Services were not started and volumes were preserved.")"
      if [[ ! -s "$TMP_DIR/effective.json" ]]; then
        dl28_run_stderr_to_log docker_compose config --format json >"$TMP_DIR/effective.json" \
          || die "$(ui_text "无法读取 Compose 配置。未启动，也未删除数据卷。" "Could not read the Compose configuration. Services were not started and volumes were preserved.")"
      fi
    else
      dl28_run_stderr_to_log docker_compose config --format json >"$TMP_DIR/effective.json" \
        || die "$(ui_text "无法读取 Compose 配置。未启动，也未删除数据卷。" "Could not read the Compose configuration. Services were not started and volumes were preserved.")"
    fi
    if ! DL_BASE_COMPOSE="$dl_base_compose" dl_engine_pinned dl_credentials preflight "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
        "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/effective.json" "$OVERRIDE_FILE"; then
      die "$(ui_text "凭据或数据卷预检失败。未启动，也未生成入口密钥。" "Credential or volume preflight failed. Services were not started and gateway secrets were not generated.")"
    fi
    dl07_backup_publication || die "$(ui_text "无法创建发布备份。未启动，也未删除数据卷。" "Could not create publication backup. Services were not started and volumes were preserved.")"
    dl07_arm_rollback_traps
    local dl29_tx_id=""
    if [[ "${DL29_TLS_MODE:-auto-ca}" == "custom" ]]; then
      local dl29_preflight_json="" dl29_exp_digests="" dl29_exp_cert="" dl29_exp_key="" dl29_exp_ca=""
      dl29_preflight_json=$(dl28_run_stderr_to_log dl29_tls_preflight "$GATEWAY_DIR" "$BIND_IP" "$DOMAIN") \
        || dl07_restore_and_die "自备 TLS 证书未通过校验或入口配置生成失败。未启动，也未删除数据卷。" "Custom TLS validation or gateway configuration failed. Services were not started and volumes were preserved."
      dl29_exp_digests=$(run_python_code 'import json, sys
d = json.loads(sys.argv[1]).get("staged_digests") or {}
print(d.get("server.crt") or "", d.get("key.pem") or "", d.get("ca.crt") or "-", sep="\x1f")' "$dl29_preflight_json" 2>/dev/null) \
        || dl07_restore_and_die "自备 TLS 证书未通过校验或入口配置生成失败。未启动，也未删除数据卷。" "Custom TLS validation or gateway configuration failed. Services were not started and volumes were preserved."
      IFS=$'\x1f' read -r dl29_exp_cert dl29_exp_key dl29_exp_ca <<< "$dl29_exp_digests"
      [[ -n "$dl29_exp_cert" && -n "$dl29_exp_key" ]] \
        || dl07_restore_and_die "自备 TLS 证书未通过校验或入口配置生成失败。未启动，也未删除数据卷。" "Custom TLS validation or gateway configuration failed. Services were not started and volumes were preserved."
      local -a gw_args=(
        custom-gateway
        --config "$TMP_DIR/effective.json"
        --dest "$TMP_DIR/gateway.json"
        --gateway-dir "$GATEWAY_DIR"
        --bind "$BIND_IP"
        --domain "$DOMAIN"
        --webport "$GW_WEB"
        --gitport "$GW_GIT"
        --objport "$GW_S3"
        --sshport "${GW_SSH:-}"
        --cert "$DL29_TLS_CERT_FILE"
        --key "$DL29_TLS_KEY_FILE"
        --expect-cert-sha256 "$dl29_exp_cert"
        --expect-key-sha256 "$dl29_exp_key"
        --defer-finalize
        --durable-dest "$OVERRIDE_FILE"
        --install-lock "$GATEWAY_DIR/install.lock"
        --in-install-lock
        --install-lock-fd 8
      )
      if [[ -n "${DL29_TLS_CA_FILE:-}" ]]; then
        gw_args+=(--ca "$DL29_TLS_CA_FILE")
      fi
      if [[ -n "$dl29_exp_ca" && "$dl29_exp_ca" != "-" ]]; then
        gw_args+=(--expect-ca-sha256 "$dl29_exp_ca")
      fi
      local dl29_gw_json=""
      dl29_gw_json=$(dl28_run_stderr_to_log dl29_run_tls_gateway "${gw_args[@]}") \
        || dl07_restore_and_die "自备 TLS 证书未通过校验或入口配置生成失败。未启动，也未删除数据卷。" "Custom TLS validation or gateway configuration failed. Services were not started and volumes were preserved."
      dl29_tx_id=$(run_python_code 'import json, sys
tx = json.loads(sys.argv[1]).get("tx_id")
if not isinstance(tx, str) or not tx.strip():
    raise SystemExit(1)
print(tx)' "$dl29_gw_json" 2>/dev/null) \
        && [[ -n "${dl29_tx_id:-}" ]] \
        || dl07_restore_and_die "自备 TLS 证书未通过校验或入口配置生成失败。未启动，也未删除数据卷。" "Custom TLS validation or gateway configuration failed. Services were not started and volumes were preserved."
      _dl86_record_tx_creation_evidence "$GATEWAY_DIR" "$dl29_gw_json"
      DL86_TX_GW_DIR=$(run_python_code 'import json, os, sys
raw = json.loads(sys.argv[1]).get("gateway_release_dir") or ""
name = os.path.basename(raw.rstrip("/")) if raw else ""
if name.startswith("gateway-"):
    print(name)' "$dl29_gw_json" 2>/dev/null || true)
      dl29_log_tls_summary "$dl29_gw_json"
    else
      # _dl86_run_auto_ca_gate terminates via die (triggering dl07_on_exit_trap) or returns non-zero under set -e.
      _dl86_run_auto_ca_gate "$GATEWAY_DIR" "$BIND_IP" "$DOMAIN" ""
      DL86_GATEWAY_RESERVATION_ID=$(run_python_code 'import secrets; print(secrets.token_hex(16))') \
        || dl07_restore_and_die "无法生成 Nginx HTTPS 入口配置。未启动，也未删除数据卷。" "Could not generate the Nginx HTTPS gateway. Services were not started and volumes were preserved."
      DL86_GATEWAY_PREISSUED=1 DL86_GATEWAY_RESERVATION_ID="$DL86_GATEWAY_RESERVATION_ID" DL86_GATEWAY_OWNER_PID="$$" _dl86_run_gateway_overlay "$TMP_DIR/effective.json" "$TMP_DIR/gateway.json" "$GATEWAY_DIR" \
        "$BIND_IP" "$DOMAIN" "$GW_WEB" "$GW_GIT" "$GW_S3" "${GW_SSH:-}" \
        || dl07_restore_and_die "无法生成 Nginx HTTPS 入口配置。未启动，也未删除数据卷。" "Could not generate the Nginx HTTPS gateway. Services were not started and volumes were preserved."
      DL86_TX_GW_DIR=$(run_python_code 'import json, os, sys
gw_dir = os.path.realpath(sys.argv[2])
doc = json.loads(open(sys.argv[1], encoding="utf-8").read())
for vol in ((doc.get("services") or {}).get("nginx") or {}).get("volumes") or []:
    src = vol.get("source") if isinstance(vol, dict) else None
    if not src:
        continue
    parent = os.path.realpath(os.path.dirname(src))
    if os.path.dirname(parent) == gw_dir and os.path.basename(parent).startswith("gateway-"):
        print(os.path.basename(parent))
        break' "$TMP_DIR/gateway.json" "$GATEWAY_DIR" 2>/dev/null || true)
    fi
    ACTIVE_GATEWAY="$TMP_DIR/gateway.json"
    local gw_leg
    for gw_leg in rustfs-secret rustfs-access postgres-password admin-token auth-secret collab-token mail-token push-token; do
      if [[ -e "$GATEWAY_DIR/$gw_leg" || -L "$GATEWAY_DIR/$gw_leg" ]] \
          && awk -v n="$gw_leg" '$1=="absent" && $2==n {found=1; exit} END{exit !found}' "${DL07_BACKUP_DIR:-}/manifest" 2>/dev/null; then
        dl_ignore_legacy="${dl_ignore_legacy:+$dl_ignore_legacy,}$gw_leg"
      fi
    done
  else
    dl28_snapshot_otp_pre_bak || die "$(ui_text "无法暂存 OTP 密钥备份。未启动，也未删除数据卷。" "Could not snapshot OTP key backup. Services were not started and volumes were preserved.")"
    dl07_arm_rollback_traps
  fi
  local -a dlwb_args=(--from-apply-stack --images-only --no-probe)
  if [[ -f "$TMP_DIR/config.json" ]]; then
    dlwb_args+=(--base-json "$TMP_DIR/config.json")
  fi
  if dlwb_prepare_override "${dlwb_args[@]}" 2>"$TMP_DIR/dlwb.err"; then :; else
    dl06_rc=$?
    cat "$TMP_DIR/dlwb.err" >&2
    dl07_restore_and_die_code "$dl06_rc" \
      "无法生成端口与镜像覆写。未启动，也未改动容器。" \
      "Could not render the ports and images override. Services were not started and containers were left unchanged."
  fi
  if [[ -z "${DLWB_OVERRIDE_FILE:-}" || -L "$DLWB_OVERRIDE_FILE" || ! -f "$DLWB_OVERRIDE_FILE" ]]; then
    dl07_restore_and_die "未生成镜像与端口覆写文件。未启动，也未删除数据卷。" "Images and ports override file was not generated. Services were not started and volumes were preserved."
  fi
  local dl08_prepared_state="${DLWB_STATE_FILE:-}"
  if [[ -z "$dl08_prepared_state" && -f "$TMP_DIR/dlwb-state.json" ]]; then
    dl08_prepared_state="$TMP_DIR/dlwb-state.json"
  fi
  if [[ -n "${COMPOSE_FILE:-}" && -f "${COMPOSE_FILE:-}" ]]; then
    if ! ( DL_ACCESS="${ACCESS:-${DL_ACCESS:-}}" dl08_cedar_install_guard "$COMPOSE_FILE" "$dl08_prepared_state" ${EXTRA_COMPOSE_FILE:+"$EXTRA_COMPOSE_FILE"} ${ACTIVE_GATEWAY:+"$ACTIVE_GATEWAY"} "$DLWB_OVERRIDE_FILE" ); then
      dl07_restore_publication || true
      exit 1
    fi
  else
    if ! ( DL_ACCESS="${ACCESS:-${DL_ACCESS:-}}" dl08_cedar_install_guard "$DLWB_OVERRIDE_FILE" "$dl08_prepared_state" ); then
      dl07_restore_publication || true
      exit 1
    fi
  fi
  if dl06_stamp_scope_labels 2>"$TMP_DIR/dl06-label.err"; then :; else
    dl06_rc=$?
    cat "$TMP_DIR/dl06-label.err" >&2
    dl07_restore_and_die_code "$dl06_rc" \
      "无法写入作用域标签。未启动，也未删除数据卷。" \
      "Could not write the project scope labels. Services were not started and volumes were preserved."
  fi
  dl28_run_stderr_to_log docker_compose config --format json >"$TMP_DIR/final.json" \
    || dl07_restore_and_die "无法读取 Compose 配置。未启动，也未删除数据卷。" "Could not read the Compose configuration. Services were not started and volumes were preserved."
  if ! ( DL_ACCESS="${ACCESS:-${DL_ACCESS:-}}" dl08_cedar_install_guard "$TMP_DIR/final.json" "$dl08_prepared_state" ); then
    dl07_restore_and_die "最终安装守卫校验失败。未启动，也未删除数据卷。" "Final install guard verification failed. Services were not started and volumes were preserved."
  fi
  if dl06_verify_final_labels "$TMP_DIR/final.json" 2>"$TMP_DIR/dl06-final.err"; then :; else
    dl06_rc=$?
    cat "$TMP_DIR/dl06-final.err" >&2
    dl07_restore_and_die_code "$dl06_rc" \
      "最终 Compose 作用域标签校验失败。未启动，也未删除数据卷。" \
      "Final Compose scope label verification failed. Services were not started and volumes were preserved."
  fi
  dl28_run_stderr_to_log run_py audit-bindings "$TMP_DIR/final.json" || dl07_restore_and_die "服务有旁路监听，已停止。" "A service has an unintended listener. Installation stopped."
  _dl15_preflight_refs "$TMP_DIR/final.json" \
    || dl07_restore_and_die "镜像引用校验失败。" "Image reference preflight failed."
  _dl_pin_rendered_digests || dl59_rc=$?
  if [[ "${dl59_rc:-0}" != 0 ]]; then
    dl07_restore_publication || true
    if [[ "$dl59_rc" == 2 ]]; then
      die "$(ui_text "宿主资源或在线镜像摘要预检失败，已在任何变更前停止。" "Host resource or online digest preflight failed and stopped before any change.") ($(dl_json_error_summary "${DL59_RESOURCE_ERROR:-}"))"
    fi
    die "$(ui_text "无法准备宿主资源与镜像预算输入。未启动，也未删除数据卷。" "Could not prepare host resource and image budget inputs. Services were not started and volumes were preserved.")"
  fi
  if _dl_probe_volume_binds; then
    :
  else
    dl10_rc=$?
    dl07_restore_publication || true
    if [[ "$dl10_rc" == 2 ]]; then
      die "$(ui_text "可写卷探测失败，已停止。未发布 Compose，也未启动服务。" "Writable volume probe failed. Compose was not published and services were not started.") ($(dl_json_error_summary "${DL10_VOLUME_ERROR:-}"))"
    fi
    die "$(ui_text "无法合并卷挂载标签。未发布 Compose，也未启动服务。" "Could not merge volume mount labels. Compose was not published and services were preserved.")"
  fi
  if [[ "$probe_ports" == 1 ]]; then
    if dl83_probe_ports 2>"$TMP_DIR/dl83-ports.err"; then :; else
      dl06_rc=$?
      cat "$TMP_DIR/dl83-ports.err" >&2
      dl07_restore_and_die_code "$dl06_rc" \
        "宿主机激活端口 TCP bind 探测发现冲突或不可绑定；未启动，也未删除数据卷。" \
        "Active host TCP port probe failed due to a conflict or unbindable address. Services were not started and volumes were preserved."
    fi
  fi
  if dl06_orb_dns_probe 2>"$TMP_DIR/dl06-orb.err"; then :; else
    dl06_rc=$?
    cat "$TMP_DIR/dl06-orb.err" >&2
    dl07_restore_and_die_code "$dl06_rc" \
      "macOS .orb.local 探测失败。未启动，也未删除数据卷。" \
      "The macOS .orb.local probe failed. Services were not started and volumes were preserved."
  fi
  if [[ "$ACCESS" != external ]]; then
    if ! DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" DL_BASE_COMPOSE="$dl_base_compose" dl_engine_pinned dl_credentials preflight "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
        "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/final.json" "$OVERRIDE_FILE"; then
      dl07_restore_and_die "凭据或数据卷预检失败。未启动，也未生成入口密钥。" "Credential or volume preflight failed. Services were not started and volumes were preserved."
    fi
    dl07_backup_publication || dl07_restore_and_die "无法创建发布备份。未启动，也未删除数据卷。" "Could not create publication backup. Services were not started and volumes were preserved."
    dl07_arm_rollback_traps
  fi
  if [[ -n "$dl08_prepared_state" ]]; then
    if [[ -L "$TMP_DIR/dlwb-state.json" || ! -f "$TMP_DIR/dlwb-state.json" ]]; then
      dl07_restore_publication || true
      die "$(ui_text "缺少 Traces/Cedar 准备状态文件，已中止提交。未启动，也未删除数据卷。" "Prepared Traces/Cedar state file is missing; aborted commit. Services were not started and volumes were preserved.")"
    fi
    local dl08_prev_tuple="" dl08_committed_tuple="" dl08_meta_file="$TMP_DIR/dl08-commit-meta.json"
    local dl08_meta_tsv="" dl08_commit_changed=0 dl08_post_exists=0 dl08_post_sha=""
    if ! dl08_prev_tuple=$(dl28_run_stderr_to_log run_python_code 'import json,sys; v=json.load(open(sys.argv[1], encoding="utf-8")).get("values",{}); print(json.dumps([bool(v.get("traces.enabled")), str(v.get("traces.server_id") or ""), v.get("traces.scope")], ensure_ascii=False))' "$TMP_DIR/dlwb-state.json") \
        || [[ -z "$dl08_prev_tuple" ]]; then
      dl07_restore_publication || true
      die "$(ui_text "无法读取准备好的 Traces 状态元组，已中止提交。未启动，也未删除数据卷。" "Could not read prepared Traces state tuple; aborted commit. Services were not started and volumes were preserved.")"
    fi
    DL08_STATE_PATH=$(dl28_run_stderr_to_log run_python_code 'import json,os,pathlib,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); v=d.get("values",{}); dd=v.get("deployment.deploy_dir") or os.environ.get("MEGA2_DEPLOY_DIR") or sys.argv[2]; print(str(pathlib.Path(str(dd)) / "deploy-state.json") if dd else "")' "$TMP_DIR/dlwb-state.json" "${DEPLOY_DIR:-}") || DL08_STATE_PATH=""
    DL08_STATE_PRE_BACKUP="$TMP_DIR/dl08-pre-state.bak"
    DL08_STATE_RECOVERY_FILE="$TMP_DIR/dl08-state-recovery.json"
    DL08_STATE_META_COMMITTED=0
    DL08_STATE_RECOVERY_PHASE="gen_only"
    rm -f "$DL08_STATE_PRE_BACKUP" "$DL08_STATE_RECOVERY_FILE" "$dl08_meta_file"
    DL08_STATE_ROLLBACK_ARMED=1
    if ! dl28_run_stderr_to_log dl06_run_compose_gen commit-traces-identity "$TMP_DIR/dlwb-state.json" --backup-out "$DL08_STATE_PRE_BACKUP" --meta-out "$dl08_meta_file" --recovery-out "$DL08_STATE_RECOVERY_FILE"; then
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法持久化 Traces 服务标识，已回滚发布文件。未启动，也未删除数据卷。" \
        "Could not commit Traces server identity; rolled back published files. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法持久化 Traces 服务标识；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not commit Traces server identity after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    dl08_meta_tsv=$(dl28_run_stderr_to_log run_python_code 'import json,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); print(d.get("path",""), 1 if d.get("changed") else 0, 1 if d.get("pre_exists") else 0, 1 if d.get("post_exists") else 0, int(d.get("post_gen", 0)), d.get("post_sha256",""), d.get("pre_sha256",""), 1 if d.get("pre_gen_exists") else 0, int(d.get("pre_gen", 0)), sep="\x1f")' "$dl08_meta_file") \
      || dl07_die_pub "$dl07_wiped_volumes" \
        "无法校验 Traces 状态提交结果，已回滚发布文件。未启动，也未删除数据卷。" \
        "Could not verify committed deployment state; rolled back published files. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法校验 Traces 状态提交结果；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not verify committed deployment state after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    IFS=$'\x1f' read -r DL08_STATE_PATH dl08_commit_changed DL08_STATE_PRE_EXISTS dl08_post_exists DL08_STATE_COMMITTED_GEN dl08_post_sha DL08_STATE_PRE_SHA DL08_STATE_PRE_GEN_EXISTS DL08_STATE_PRE_GEN <<< "$dl08_meta_tsv"
    DL08_STATE_COMMITTED_EXISTS="$dl08_post_exists"
    DL08_STATE_COMMITTED_SHA="$dl08_post_sha"
    DL08_STATE_RECOVERY_PHASE="commit"
    DL08_STATE_META_COMMITTED=1
    if [[ "$dl08_commit_changed" == 1 ]]; then
      DL08_STATE_ROLLBACK_ARMED=1
    else
      DL08_STATE_ROLLBACK_ARMED=0
    fi
    if ! dl08_committed_tuple=$(dl28_run_stderr_to_log run_python_code 'import json,sys; v=json.load(open(sys.argv[1], encoding="utf-8")).get("values",{}); print(json.dumps([bool(v.get("traces.enabled")), str(v.get("traces.server_id") or ""), v.get("traces.scope")], ensure_ascii=False))' "$TMP_DIR/dlwb-state.json") \
        || [[ -z "$dl08_committed_tuple" ]]; then
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法读取提交后的 Traces 状态元组，已回滚发布文件。未启动，也未删除数据卷。" \
        "Could not read committed Traces state tuple; rolled back published files. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法读取提交后的 Traces 状态元组；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not read committed Traces state tuple after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    if [[ "$dl08_committed_tuple" != "$dl08_prev_tuple" ]]; then
      local -a dl08_rerender_args=(--no-probe --ephemeral-dest) dl08_verify_args=()
      local dl28_rerender_meta="" dl08_rerender_ok=0
      if [[ "${DLWB_OVERRIDE_IMAGES_ONLY:-1}" == 1 ]]; then
        dl08_rerender_args+=(--images-only)
        dl08_verify_args+=(--images-only)
      elif [[ -f "$TMP_DIR/effective.json" ]]; then
        dl08_rerender_args+=(--base-json "$TMP_DIR/effective.json")
        dl08_verify_args+=(--base-json "$TMP_DIR/effective.json")
      fi
      if [[ "${DL28_OTP_PREBAK_READY:-0}" == 1 || "${DL07_BACKUP_ARMED:-0}" == 1 ]]; then
        dl28_rerender_meta="$TMP_DIR/dl28-otp-meta.json"
        rm -f "$dl28_rerender_meta"
        dl08_rerender_args+=(--otp-meta-out "$dl28_rerender_meta")
        if [[ "${DL28_OTP_EXPECT_PRE_ARMED:-0}" == 1 ]]; then
          dl08_rerender_args+=(--expect-pre-sha "${DL28_OTP_EXPECT_PRE_SHA:-}")
        fi
      fi
      if dl28_run_stderr_to_log dl06_run_compose_gen prepare-state "$TMP_DIR/dlwb-state.json" "$DLWB_OVERRIDE_FILE" "${dl08_rerender_args[@]}"; then
        if [[ -n "$dl28_rerender_meta" ]]; then
          dl28_record_otp_meta "$dl28_rerender_meta" && dl08_rerender_ok=1
        else
          dl08_rerender_ok=1
        fi
      fi
      if [[ "$dl08_rerender_ok" != 1 ]] \
          || ! dl28_run_stderr_to_log dl06_run_compose_gen verify-override "$TMP_DIR/dlwb-state.json" "$DLWB_OVERRIDE_FILE" ${dl08_verify_args[@]+"${dl08_verify_args[@]}"} \
          || ! dl28_run_stderr_to_log docker_compose config --format json >"$TMP_DIR/final.json" \
          || ! dl28_run_stderr_to_log dl06_verify_final_labels "$TMP_DIR/final.json" \
          || ! dl28_run_stderr_to_log run_py audit-bindings "$TMP_DIR/final.json"; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "无法同步 Traces 服务标识到覆写文件，已回滚发布文件。未启动，也未删除数据卷。" \
          "Could not re-render override with committed Traces server identity; rolled back published files. Services were not started and volumes were preserved." \
          "在清空数据卷之后，无法同步 Traces 服务标识到覆写文件；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Could not re-render override with committed Traces server identity after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      fi
      if [[ -n "${COMPOSE_FILE:-}" && -f "${COMPOSE_FILE:-}" ]]; then
        if ! ( DL_ACCESS="${ACCESS:-${DL_ACCESS:-}}" dl08_cedar_install_guard "$COMPOSE_FILE" "$TMP_DIR/dlwb-state.json" ${EXTRA_COMPOSE_FILE:+"$EXTRA_COMPOSE_FILE"} ${ACTIVE_GATEWAY:+"$ACTIVE_GATEWAY"} "$DLWB_OVERRIDE_FILE" ); then
          dl07_restore_publication || true
          exit 1
        fi
      else
        if ! ( DL_ACCESS="${ACCESS:-${DL_ACCESS:-}}" dl08_cedar_install_guard "$DLWB_OVERRIDE_FILE" "$TMP_DIR/dlwb-state.json" ); then
          dl07_restore_publication || true
          exit 1
        fi
      fi
      if ! ( DL_ACCESS="${ACCESS:-${DL_ACCESS:-}}" dl08_cedar_install_guard "$TMP_DIR/final.json" "$TMP_DIR/dlwb-state.json" ); then
        dl07_restore_publication || true
        exit 1
      fi
      if ! _dl_reapply_approved_images "$TMP_DIR/final.json"; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "Traces 重渲染后镜像集合与已批准摘要不一致，已回滚发布文件。未启动，也未删除数据卷。" \
          "Image set after the Traces re-render did not match the approved digests; rolled back published files. Services were not started and volumes were preserved." \
          "在清空数据卷之后，Traces 重渲染后的镜像集合与已批准摘要不一致；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Image set after the Traces re-render did not match the approved digests after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      fi
      if _dl_probe_volume_binds; then
        :
      else
        dl10_rc=$?
        dl07_die_pub "$dl07_wiped_volumes" \
          "Traces 重渲染后无法重新校验卷挂载标签，已回滚发布文件。未启动，也未删除数据卷。$(dl_json_error_summary "${DL10_VOLUME_ERROR:-}")" \
          "Could not re-validate volume mount labels after the Traces re-render; rolled back published files. Services were not started and volumes were preserved. $(dl_json_error_summary "${DL10_VOLUME_ERROR:-}")" \
          "在清空数据卷之后，Traces 重渲染后无法重新校验卷挂载标签；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。$(dl_json_error_summary "${DL10_VOLUME_ERROR:-}")" \
          "Could not re-validate volume mount labels after the Traces re-render and wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback. $(dl_json_error_summary "${DL10_VOLUME_ERROR:-}")"
      fi
    fi
  fi
  if ! _dl_reapply_approved_images "$TMP_DIR/final.json"; then
    dl07_restore_publication || true
    die "$(ui_text "发布前镜像集合与已批准摘要不一致。未启动，也未删除数据卷。" "Image set before publication did not match the approved digests. Services were not started and volumes were preserved.")"
  fi
  staged_compose="$TMP_DIR/deploy-local.compose.yml.candidate"
  local dl07_stage_dir="$TMP_DIR/dl07-stage"
  (umask 077; rm -rf "$dl07_stage_dir" && mkdir -p "$dl07_stage_dir")
  if ! DL28_OTP_EXPECT_PRE_ARMED="${DL28_OTP_EXPECT_PRE_ARMED:-0}" DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_EXPECT_PRE_SHA:-}" \
      DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" DL_BASE_COMPOSE="$dl_base_compose" DL_IGNORE_LEGACY_FILES="$dl_ignore_legacy" \
      dl_engine_pinned dl_credentials stage-candidate "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
      "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/final.json" "$staged_compose" "$dl07_stage_dir"; then
    dl07_restore_publication || true
    die "$(ui_text "凭据预检或候选配置校验失败。未启动，也未删除数据卷。" "Credential preflight or candidate validation failed. Services were not started and volumes were preserved.")"
  fi
  # Verify staged candidate and stage-meta digests before Docker runs on the candidate,
  # and re-verify afterwards so pre-wipe checks catch any mutation during Compose validation.
  if ! DL28_OTP_EXPECT_PRE_ARMED="${DL28_OTP_EXPECT_PRE_ARMED:-0}" DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_EXPECT_PRE_SHA:-}" \
      DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" DL_BASE_COMPOSE="$dl_base_compose" DL_IGNORE_LEGACY_FILES="$dl_ignore_legacy" \
      dl_engine_pinned dl_credentials verify-staged "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
      "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/final.json" "$staged_compose" "$dl07_stage_dir"; then
    dl07_restore_publication || true
    die "$(ui_text "暂存的候选凭据生成校验失败。未启动，也未删除数据卷。" "Staged candidate generation verification failed. Services were not started and volumes were preserved.")"
  fi
  dl_assert_engine_pin
  if ! dl28_run_stderr_to_log dl_docker compose -p "$PROJECT" -f "$staged_compose" config --quiet; then
    dl07_restore_publication || true
    die "$(ui_text "私密 Compose 候选配置无效。未启动，也未删除数据卷。" "Invalid private Compose file. Services were not started and volumes were preserved.")"
  fi
  if ! DL28_OTP_EXPECT_PRE_ARMED="${DL28_OTP_EXPECT_PRE_ARMED:-0}" DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_EXPECT_PRE_SHA:-}" \
      DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" DL_BASE_COMPOSE="$dl_base_compose" DL_IGNORE_LEGACY_FILES="$dl_ignore_legacy" \
      dl_engine_pinned dl_credentials verify-staged "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
      "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/final.json" "$staged_compose" "$dl07_stage_dir"; then
    dl07_restore_publication || true
    die "$(ui_text "暂存的候选凭据生成校验失败。未启动，也未删除数据卷。" "Staged candidate generation verification failed. Services were not started and volumes were preserved.")"
  fi
  if [[ -n "${DL08_STATE_PATH:-}" ]]; then
    local dl08_chk1_err="$TMP_DIR/dl08-chk1.err"
    local -a dl08_chk1_args=(dl08-state-check "$DL08_STATE_PATH" "${DL08_STATE_COMMITTED_EXISTS:-0}" "${DL08_STATE_COMMITTED_SHA:-}" "${DLWB_OVERRIDE_FILE:-}")
    rm -f "$dl08_chk1_err"
    if ! dl06_run_compose_gen "${dl08_chk1_args[@]}" 2>"$dl08_chk1_err"; then
      [[ -s "$dl08_chk1_err" && -n "${TUI_LOG:-}" && "${TUI_LOG:-}" != "/dev/null" ]] && dl28_redact_stream <"$dl08_chk1_err" >>"$TUI_LOG" 2>/dev/null || true
      dl07_restore_publication || true
      if [[ -s "$dl08_chk1_err" ]] && grep -qE "TRACES_OVERRIDE_MISMATCH|TRACES_SERVER_ID_REQUIRED|DLWB_OVERRIDE_MISSING" "$dl08_chk1_err" 2>/dev/null; then
        die "$(ui_text "暂存覆写文件中的 Traces 配置与已保存配置不一致，已停止发布。未启动，也未删除数据卷。" "Staged override Traces configuration does not match committed deployment state. Services were not started and volumes were preserved.")"
      fi
      die "$(ui_text "已保存配置在发布前已被并发修改，已停止发布。未启动，也未删除数据卷。" "Saved deployment state changed concurrently before publication. Services were not started and volumes were preserved.")"
    fi
  fi
  if [[ "$VOLUME_ACTION" == wipe ]]; then
    if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${FINAL_COMPOSE_FILE:-}" ]]; then
      if ! python3 -I -B -c '
import fcntl, hashlib, json, os, stat, sys
fc, exp_state, exp_sha, exp_sz_s, bak_seq_s = sys.argv[1:6]
fc_abs = os.path.abspath(fc)
canon_dir = os.path.realpath(os.path.dirname(fc_abs)) or "."
canon_dst = os.path.join(canon_dir, os.path.basename(fc_abs))
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        sys.exit(1)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size, st

def matches_backup():
    if exp_state == "present":
        if not os.path.lexists(fc):
            return False
        s, z, _ = digest_regular(fc)
        return s == exp_sha and z == int(exp_sz_s or "0")
    return not os.path.lexists(fc)

if not os.path.isdir(canon_dir):
    if exp_state == "present" or int(bak_seq_s) != 0 or os.path.lexists(fc):
        sys.exit(1)
    sys.exit(0)

lock_path = os.path.join(canon_dir, ".dl07-final-compose.lock")
lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lfd, fcntl.LOCK_EX)
    owner_path = os.path.join(canon_dir, ".dl07-final-compose.owner")
    cur_seq = 0
    if os.path.lexists(owner_path):
        st_o = os.lstat(owner_path)
        if not stat.S_ISREG(st_o.st_mode) or st_o.st_uid != os.getuid():
            sys.exit(1)
        with open(owner_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if not isinstance(raw, dict):
            sys.exit(1)
        if raw.get("version") == 2 and isinstance(raw.get("entries"), dict):
            entry = raw["entries"].get(canon_dst)
            cur_seq = int(entry.get("seq", 0)) if isinstance(entry, dict) else 0
        elif os.path.lexists(fc):
            f_sha, f_sz, st_f = digest_regular(fc)
            l_dev, l_ino = raw.get("dev"), raw.get("ino")
            l_sha, l_sz = raw.get("sha256"), raw.get("size")
            if l_dev is not None and l_ino is not None:
                if st_f.st_dev == l_dev and st_f.st_ino == l_ino:
                    cur_seq = int(raw.get("seq", 0))
            elif l_sha is not None and l_sz is not None:
                if f_sha == l_sha and f_sz == int(l_sz):
                    cur_seq = int(raw.get("seq", 0))
    if cur_seq != int(bak_seq_s) or not matches_backup():
        sys.exit(1)
finally:
    os.close(lfd)
' "$FINAL_COMPOSE_FILE" "${DL07_BACKUP_FINAL_COMPOSE_STATE:-}" "${DL07_BACKUP_FINAL_COMPOSE_SHA:-}" "${DL07_BACKUP_FINAL_COMPOSE_SZ:-0}" "${DL07_BACKUP_FC_SEQ:-0}"; then
        dl07_restore_publication || true
        die "$(ui_text "目标 Compose 文件在清空数据卷前已被并发修改。未启动，也未删除数据卷。" "Target Compose file changed concurrently before wiping volumes. Services were not started and volumes were preserved.")"
      fi
    fi
  fi
  dl_assert_engine_pin
  # Keep the current gateway serving until publication commits on non-wipe installs.
  if [[ "$VOLUME_ACTION" == wipe ]] && ! dl28_run_stderr_to_log remove_our_gateway; then
    dl07_restore_publication || true
    dl_assert_engine_pin
    die "$(ui_text "无法关闭本项目的旧外部入口。" "Could not shut down the previous gateway for this project.")"
  fi
  if [[ "$VOLUME_ACTION" == wipe ]]; then
    if ! DL28_OTP_EXPECT_PRE_ARMED="${DL28_OTP_EXPECT_PRE_ARMED:-0}" DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_EXPECT_PRE_SHA:-}" \
        DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" DL_BASE_COMPOSE="$dl_base_compose" DL_IGNORE_LEGACY_FILES="$dl_ignore_legacy" \
        dl_engine_pinned dl_credentials verify-staged "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
        "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/final.json" "$staged_compose" "$dl07_stage_dir"; then
      dl07_restore_publication || true
      die "$(ui_text "暂存的候选凭据生成在清空数据卷前已失效。未启动，也未删除数据卷。" "Staged candidate credential generation changed before wiping volumes. Services were not started and volumes were preserved.")"
    fi
    dl_assert_engine_pin
    tui_task_start "$(ui_text "清空数据卷" "Wiping volumes")"
    if ! tui_run docker_compose down -v; then
      dl07_restore_publication || true
      die "$(ui_text "清空数据卷失败，没有执行启动。" "Could not wipe volumes. Startup canceled.")"
    fi
    dl07_wiped_volumes=1
    dl07_cw_err="$TMP_DIR/dl07-check-wiped.err"
    rm -f "$dl07_cw_err"
    if ! dl_engine_pinned dl_credentials check-wiped "$PROJECT" "$TMP_DIR/final.json" 2>"$dl07_cw_err"; then
      if [[ -s "$dl07_cw_err" ]]; then
        dl28_redact_stream <"$dl07_cw_err" >>"$TUI_LOG" 2>/dev/null || true
        dl07_cw_code=$(python3 -I -B -c '
import json, pathlib, sys
for line in reversed(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines()):
    line = line.strip()
    if not line:
        continue
    try:
        doc = json.loads(line)
        code = ((doc.get("error") or {}).get("code") or "") if isinstance(doc, dict) else ""
        if code:
            print(code)
            break
    except Exception:
        pass
' "$dl07_cw_err" 2>/dev/null || true)
      fi
      if [[ "$dl07_cw_code" == PROBE_FAILED ]]; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "清空数据卷后无法完成 Docker 数据卷检查，没有执行启动。" \
          "Docker volume inspection failed after wipe, so volume absence could not be verified. Startup canceled." \
          "在清空数据卷之后，Docker 数据卷检查失败（无法确认数据卷是否已清空），已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Docker volume inspection failed after wiping volumes, so volume absence could not be verified and startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      elif [[ "$dl07_cw_code" == UNMANAGED_VOLUME ]]; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "清空数据卷后仍检测到残留卷，没有执行启动。" \
          "Managed or unmanaged volumes still remain after wipe. Startup canceled." \
          "在清空数据卷之后，仍检测到残留卷，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Managed or unmanaged volumes still remain after wipe, so startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      else
        dl07_die_pub "$dl07_wiped_volumes" \
          "清空数据卷后无法验证 Docker 数据卷是否已清空，没有执行启动。" \
          "Could not verify Docker volume state after wipe. Startup canceled." \
          "在清空数据卷之后，无法验证 Docker 数据卷是否已清空，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Could not verify Docker volume state after wiping volumes, so startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      fi
    fi
    tui_task_end ok
  fi
  # Host file publication starts here; refuse before writing if the daemon moved.
  dl_assert_engine_pin
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 ]]; then
    mkdir -p "$STATE_DIR" \
      || dl07_die_pub "$dl07_wiped_volumes" \
        "无法创建状态目录 ${STATE_DIR}。未启动，也未删除数据卷。" \
        "Could not create state directory ${STATE_DIR}. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法创建状态目录 ${STATE_DIR}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not create state directory ${STATE_DIR} after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  (umask 077; mkdir -p "$GATEWAY_DIR")
  chmod 700 "$STATE_DIR/secrets" "$GATEWAY_DIR"
  if [[ -n "${DL08_STATE_PATH:-}" ]]; then
    local dl08_chk2_err="$TMP_DIR/dl08-chk2.err"
    local -a dl08_chk2_args=(dl08-state-check "$DL08_STATE_PATH" "${DL08_STATE_COMMITTED_EXISTS:-0}" "${DL08_STATE_COMMITTED_SHA:-}" "${DLWB_OVERRIDE_FILE:-}")
    rm -f "$dl08_chk2_err"
    if ! dl06_run_compose_gen "${dl08_chk2_args[@]}" 2>"$dl08_chk2_err"; then
      [[ -s "$dl08_chk2_err" && -n "${TUI_LOG:-}" && "${TUI_LOG:-}" != "/dev/null" ]] && dl28_redact_stream <"$dl08_chk2_err" >>"$TUI_LOG" 2>/dev/null || true
      if [[ -s "$dl08_chk2_err" ]] && grep -qE "TRACES_OVERRIDE_MISMATCH|TRACES_SERVER_ID_REQUIRED|DLWB_OVERRIDE_MISSING" "$dl08_chk2_err" 2>/dev/null; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "暂存覆写文件中的 Traces 配置与已保存配置不一致，已停止发布。未启动，也未删除数据卷。" \
          "Staged override Traces configuration does not match committed deployment state. Services were not started and volumes were preserved." \
          "在清空数据卷之后，暂存覆写文件中的 Traces 配置与已保存配置不一致，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Staged override Traces configuration does not match committed deployment state after wiping volumes, so startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      fi
      dl07_die_pub "$dl07_wiped_volumes" \
        "已保存配置在发布前已被并发修改，已停止发布。未启动，也未删除数据卷。" \
        "Saved deployment state changed concurrently before publication. Services were not started and volumes were preserved." \
        "在清空数据卷之后，已保存配置已被并发修改，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Saved deployment state changed concurrently after wiping volumes, so startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
  fi
  dl_assert_engine_pin
  if ! DL28_OTP_EXPECT_PRE_ARMED="${DL28_OTP_EXPECT_PRE_ARMED:-0}" DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_EXPECT_PRE_SHA:-}" \
      DL_FRESH_EMPTY_BINDS="${DL10_FRESH_BINDS_FILE:-}" DL_BASE_COMPOSE="$dl_base_compose" DL_IGNORE_LEGACY_FILES="$dl_ignore_legacy" \
      dl_engine_pinned dl_credentials commit-staged "$GATEWAY_DIR" "$MODE" "$pg_address" "$VOLUME_ACTION" \
      "${VOL_DIR_POSTGRES:-}" "${VOL_DIR_RUSTFS:-}" "$TMP_DIR/final.json" "$staged_compose" "$dl07_stage_dir" --pending; then
    dl07_die_pub "$dl07_wiped_volumes" \
      "凭据原子发布失败。未启动，也未删除数据卷。" \
      "Credential publication failed. Services were not started and volumes were preserved." \
      "在清空数据卷之后，凭据原子发布失败；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
      "Credential publication failed after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  if ! dl26_snapshot_published_overrides; then
    dl07_die_pub "$dl07_wiped_volumes" \
      "无法快照既有覆盖文件。未启动，也未删除数据卷。" \
      "Could not snapshot existing override files. Services were not started and volumes were preserved." \
      "在清空数据卷之后，无法快照既有覆盖文件；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
      "Could not snapshot existing override files after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 ]]; then
    local dl26_pub_marker="${TMP_DIR}/dl26-override-snap/final-compose.published"
    local dl26_prior_id="" dl26_staged_id="" dl26_staged_sha="" dl26_pre_mv_id=""
    dl_assert_engine_pin
    mkdir -p "$STATE_DIR"
    local fc_pub_out="" fc_pub_status="" fc_pub_seq="" fc_pub_sha="" fc_pub_sz=""
    DL07_FINAL_COMPOSE_PENDING=1
    DL26_PUBLISH_STAGE_TMP="${STATE_DIR}/.m2w.$$"
    rm -f "${STATE_DIR}/.m2w.$$"
    if ! cp "${DL26_VERIFIED_COMPOSE_FILE:-$COMPOSE_FILE}" "${STATE_DIR}/.m2w.$$" || ! chmod 644 "${STATE_DIR}/.m2w.$$"; then
      rm -f "${STATE_DIR}/.m2w.$$"
      DL26_PUBLISH_STAGE_TMP=""
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}。未启动，也未删除数据卷。" \
        "Could not write Compose file to ${FINAL_COMPOSE_FILE}. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not write Compose file to ${FINAL_COMPOSE_FILE} after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    if [[ ! -e "$FINAL_COMPOSE_FILE" && ! -L "$FINAL_COMPOSE_FILE" ]]; then
      dl26_prior_id="ABSENT"
    elif ! dl26_prior_id=$(dl26_file_identity "$FINAL_COMPOSE_FILE"); then
      dl26_prior_id=""
    fi
    if ! dl26_staged_id=$(dl26_file_identity "${STATE_DIR}/.m2w.$$"); then
      dl26_staged_id=""
    fi
    dl26_staged_sha="${dl26_staged_id##*:}"
    if [[ -z "$dl26_prior_id" || -z "$dl26_staged_id" || -n "${dl26_preview_sha:-}" && ( ! "$dl26_preview_sha" =~ ^[0-9a-f]{64}$ || "$dl26_staged_sha" != "$dl26_preview_sha" ) ]]; then
      rm -f "${STATE_DIR}/.m2w.$$" "$dl26_pub_marker"
      DL26_PUBLISH_STAGE_TMP=""
      dl07_die_pub "$dl07_wiped_volumes" \
        "暂存 Compose 文件摘要与预览摘要不一致：${FINAL_COMPOSE_FILE}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" \
        "Staged Compose digest mismatch against preview: ${FINAL_COMPOSE_FILE}. Run a fresh preview before applying. Services were not started and volumes were preserved." \
        "在清空数据卷之后，暂存 Compose 文件摘要与预览摘要不一致：${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Staged Compose digest mismatch against preview after wiping volumes: ${FINAL_COMPOSE_FILE}; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    if fc_pub_out=$(python3 -I -B -c '
# .m2w.
import fcntl, hashlib, json, os, stat, sys
stf, dst, es, esha, esz, tok, bseq = sys.argv[1:8]
da = os.path.abspath(dst)
cd = os.path.realpath(os.path.dirname(da)) or "."
cdst = os.path.join(cd, os.path.basename(da))
def dig(p):
 s = os.lstat(p)
 if not stat.S_ISREG(s.st_mode): raise RuntimeError("not regular: " + p)
 h = hashlib.sha256()
 with open(p, "rb") as f:
  for c in iter(lambda: f.read(65536), b""): h.update(c)
 return h.hexdigest(), s.st_size, s
def lown(op):
 if not os.path.lexists(op): return {}, None
 so = os.lstat(op)
 if not stat.S_ISREG(so.st_mode) or so.st_uid != os.getuid(): sys.exit(1)
 with open(op, "r", encoding="utf-8") as f: raw = json.load(f)
 if not isinstance(raw, dict): sys.exit(1)
 if raw.get("version") == 2 and isinstance(raw.get("entries"), dict):
  e = dict(raw["entries"])
  return e, e.get(cdst)
 e = {}
 ld, li, ls, lz = raw.get("dev"), raw.get("ino"), raw.get("sha256"), raw.get("size")
 cands = [cdst] + [os.path.join(cd, fn) for fn in (sorted(os.listdir(cd)) if os.path.isdir(cd) else []) if not fn.startswith(".") and os.path.join(cd, fn) != cdst]
 for c in cands:
  if not os.path.lexists(c): continue
  try: sc = os.lstat(c)
  except OSError: continue
  if not stat.S_ISREG(sc.st_mode): continue
  if ld is not None and li is not None:
   if sc.st_dev == ld and sc.st_ino == li: e[c] = raw; break
  elif ls is not None and lz is not None and sc.st_size == int(lz):
   cs, cz, _ = dig(c)
   if cs == ls and cz == int(lz): e[c] = raw; break
 return e, e.get(cdst)
def wown(op, e, ent):
 ne = dict(e); ne[cdst] = ent
 to = os.path.join(os.path.dirname(op) or ".", f".dl07o.{os.getpid()}")
 try:
  fd = os.open(to, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
  with os.fdopen(fd, "w", encoding="utf-8") as f:
   os.fchmod(fd, 0o600); f.write(json.dumps({"version": 2, "entries": ne}, sort_keys=True) + "\n"); f.flush(); os.fsync(fd)
  os.replace(to, op)
 finally:
  if os.path.lexists(to): os.unlink(to)
nsha, nsz, _ = dig(stf)
os.makedirs(cd, exist_ok=True)
lfd = os.open(os.path.join(cd, ".dl07-final-compose.lock"), os.O_CREAT | os.O_RDWR, 0o600)
try:
 fcntl.flock(lfd, fcntl.LOCK_EX)
 op = os.path.join(cd, ".dl07-final-compose.owner")
 e, od = lown(op)
 if not isinstance(od, dict): od = {"seq": 0, "owner": None, "pending": False}
 cseq = int(od.get("seq", 0))
 if os.path.lexists(dst):
  cs, cz, _ = dig(dst)
  if not (es == "present" and cs == esha and cz == int(esz or "0") and cseq == int(bseq)):
   if cs == nsha and cz == nsz:
    if cseq != int(bseq) or od.get("owner") != tok:
     sd = os.lstat(dst)
     wown(op, e, {"seq": cseq + 1, "owner": tok, "pending": False, "adopted": True, "sha256": cs, "size": cz, "dev": sd.st_dev, "ino": sd.st_ino})
    print(f"UNCHANGED {cseq} {cs} {cz}"); sys.exit(0)
   sys.exit(1)
 elif es == "present" or cseq != int(bseq): sys.exit(1)
 nseq = cseq + 1
 wown(op, e, {"seq": nseq, "owner": tok, "pending": True, "adopted": False, "sha256": nsha, "size": nsz})
 print(f"PROCEED {nseq} {nsha} {nsz}")
finally: os.close(lfd)
' "${STATE_DIR}/.m2w.$$" "$FINAL_COMPOSE_FILE" "${DL07_BACKUP_FINAL_COMPOSE_STATE:-}" "${DL07_BACKUP_FINAL_COMPOSE_SHA:-}" "${DL07_BACKUP_FINAL_COMPOSE_SZ:-0}" "${DL07_TX_TOKEN:-}" "${DL07_BACKUP_FC_SEQ:-0}"); then
      read -r fc_pub_status fc_pub_seq fc_pub_sha fc_pub_sz <<< "$fc_pub_out"
      if [[ "$fc_pub_status" == UNCHANGED ]]; then
        rm -f "${STATE_DIR}/.m2w.$$"
        DL26_PUBLISH_STAGE_TMP=""
        DL07_FINAL_COMPOSE_PENDING=0
        COMPOSE_FILE=$FINAL_COMPOSE_FILE
        COMPOSE_DIR=$STATE_DIR
        DL26_VERIFIED_COMPOSE_FILE=$FINAL_COMPOSE_FILE
      else
        if ! dl26_write_publish_marker "$dl26_pub_marker" "$dl26_prior_id" "$dl26_staged_id"; then
          rm -f "${STATE_DIR}/.m2w.$$" "$dl26_pub_marker"
          DL26_PUBLISH_STAGE_TMP=""
          dl07_die_pub "$dl07_wiped_volumes" \
            "无法记录 Compose 发布指纹：${FINAL_COMPOSE_FILE}。未启动，也未删除数据卷。" \
            "Could not record Compose publication identity: ${FINAL_COMPOSE_FILE}. Services were not started and volumes were preserved." \
            "在清空数据卷之后，无法记录 Compose 发布指纹：${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
            "Could not record Compose publication identity after wiping volumes: ${FINAL_COMPOSE_FILE}; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
        fi
        if ! dl26_pre_mv_id=$(dl26_file_identity "${STATE_DIR}/.m2w.$$" 2>/dev/null) || [[ "$dl26_pre_mv_id" != "$dl26_staged_id" || ( -n "${dl26_preview_sha:-}" && "${dl26_pre_mv_id##*:}" != "$dl26_preview_sha" ) ]]; then
          rm -f "${STATE_DIR}/.m2w.$$" "$dl26_pub_marker"
          DL26_PUBLISH_STAGE_TMP=""
          dl07_die_pub "$dl07_wiped_volumes" \
            "暂存 Compose 文件摘要与预览摘要不一致：${FINAL_COMPOSE_FILE}，请重新运行以刷新预览后再应用。未启动，也未删除数据卷。" \
            "Staged Compose digest mismatch against preview: ${FINAL_COMPOSE_FILE}. Run a fresh preview before applying. Services were not started and volumes were preserved." \
            "在清空数据卷之后，暂存 Compose 文件摘要与预览摘要不一致：${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
            "Staged Compose digest mismatch against preview after wiping volumes: ${FINAL_COMPOSE_FILE}; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
        fi
        DL26_FINAL_COMPOSE_PUBLISHED=1
        if ! mv -f "${STATE_DIR}/.m2w.$$" "$FINAL_COMPOSE_FILE"; then
          rm -f "${STATE_DIR}/.m2w.$$"
          DL26_PUBLISH_STAGE_TMP=""
          dl07_die_pub "$dl07_wiped_volumes" \
            "无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}。未启动，也未删除数据卷。" \
            "Could not write Compose file to ${FINAL_COMPOSE_FILE}. Services were not started and volumes were preserved." \
            "在清空数据卷之后，无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
            "Could not write Compose file to ${FINAL_COMPOSE_FILE} after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
        fi
        DL26_PUBLISH_STAGE_TMP=""
        if ! python3 -I -B -c '
import fcntl, json, os, stat, sys
dst, tx_token, seq_s, new_sha, new_sz_s = sys.argv[1:6]
dst_abs = os.path.abspath(dst)
canon_dir = os.path.realpath(os.path.dirname(dst_abs)) or "."
canon_dst = os.path.join(canon_dir, os.path.basename(dst_abs))
lock_path = os.path.join(canon_dir, ".dl07-final-compose.lock")
lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
try:
    fcntl.flock(lfd, fcntl.LOCK_EX)
    owner_path = os.path.join(canon_dir, ".dl07-final-compose.owner")
    entries = {}
    if os.path.lexists(owner_path):
        st_o = os.lstat(owner_path)
        if not stat.S_ISREG(st_o.st_mode) or st_o.st_uid != os.getuid():
            sys.exit(1)
        with open(owner_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        if isinstance(raw, dict) and raw.get("version") == 2 and isinstance(raw.get("entries"), dict):
            entries = dict(raw["entries"])
    st_dst = os.lstat(dst)
    entries[canon_dst] = {
        "seq": int(seq_s), "owner": tx_token, "pending": False, "adopted": False,
        "sha256": new_sha, "size": int(new_sz_s), "dev": st_dst.st_dev, "ino": st_dst.st_ino,
    }
    tmp_o = os.path.join(canon_dir, f".dl07o.{os.getpid()}")
    try:
        fd = os.open(tmp_o, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            os.fchmod(fd, 0o600)
            fh.write(json.dumps({"version": 2, "entries": entries}, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fd)
        os.replace(tmp_o, owner_path)
    finally:
        if os.path.lexists(tmp_o):
            os.unlink(tmp_o)
finally:
    os.close(lfd)
' "$FINAL_COMPOSE_FILE" "${DL07_TX_TOKEN:-}" "$fc_pub_seq" "$fc_pub_sha" "$fc_pub_sz"; then
          dl07_die_pub "$dl07_wiped_volumes" \
            "无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}。未启动，也未删除数据卷。" \
            "Could not write Compose file to ${FINAL_COMPOSE_FILE}. Services were not started and volumes were preserved." \
            "在清空数据卷之后，无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
            "Could not write Compose file to ${FINAL_COMPOSE_FILE} after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
        fi
        DL07_FINAL_COMPOSE_TOUCHED=1
        DL07_FINAL_COMPOSE_WRITTEN_SEQ="$fc_pub_seq"
        DL07_FINAL_COMPOSE_WRITTEN_SHA="$fc_pub_sha"
        DL07_FINAL_COMPOSE_WRITTEN_SZ="$fc_pub_sz"
        DL07_FINAL_COMPOSE_PENDING=0
        COMPOSE_FILE=$FINAL_COMPOSE_FILE
        COMPOSE_DIR=$STATE_DIR
        DL26_VERIFIED_COMPOSE_FILE=$FINAL_COMPOSE_FILE
      fi
    else
      rm -f "${STATE_DIR}/.m2w.$$"
      DL26_PUBLISH_STAGE_TMP=""
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}。未启动，也未删除数据卷。" \
        "Could not write Compose file to ${FINAL_COMPOSE_FILE}. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法保存 Compose 文件到 ${FINAL_COMPOSE_FILE}；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not write Compose file to ${FINAL_COMPOSE_FILE} after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
  fi
  old_umask=$(umask)
  umask 077
  if [[ -f "$TMP_DIR/dl06-labels.yml" ]]; then
    if ! cp "$TMP_DIR/dl06-labels.yml" "${GATEWAY_DIR}/.m2w.$$" \
        || ! chmod 600 "${GATEWAY_DIR}/.m2w.$$" \
        || ! dl07_verify_copied_private "${GATEWAY_DIR}/.m2w.$$" "$TMP_DIR/dl06-labels.yml" \
        || ! mv -f "${GATEWAY_DIR}/.m2w.$$" "${GATEWAY_DIR}/scope-labels.yml" \
        || ! dl07_verify_copied_private "${GATEWAY_DIR}/scope-labels.yml" "$TMP_DIR/dl06-labels.yml"; then
      rm -f "${GATEWAY_DIR}/.m2w.$$"
      umask "$old_umask"
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法写入作用域标签文件。未启动，也未删除数据卷。" \
        "Could not write scope labels file. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法写入作用域标签文件；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not write scope labels file after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    DL06_LABELS_FILE="${GATEWAY_DIR}/scope-labels.yml"
  fi
  local ovr_tmp
  ovr_tmp="$(dirname "$OVERRIDE_FILE")/.m2w.$$"
  if ! cp "$staged_compose" "$ovr_tmp" || ! chmod 600 "$ovr_tmp" \
      || ! dl07_verify_compose_stage "$ovr_tmp" "$staged_compose" "$dl07_stage_dir" \
      || ! mv -f "$ovr_tmp" "$OVERRIDE_FILE" \
      || ! dl07_verify_compose_stage "$OVERRIDE_FILE" "$staged_compose" "$dl07_stage_dir"; then
    rm -f "$ovr_tmp"
    umask "$old_umask"
    dl07_die_pub "$dl07_wiped_volumes" \
      "无法写入 Compose 覆盖文件。未启动，也未删除数据卷。" \
      "Could not write Compose override file. Services were not started and volumes were preserved." \
      "在清空数据卷之后，无法写入 Compose 覆盖文件；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
      "Could not write Compose override file after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  umask "$old_umask"
  if [[ "$ACCESS" == external ]]; then
    if ! run_python_code 'import json,sys
data=json.load(open(sys.argv[1]))
nginx=data.get("services",{}).get("nginx",{})
labels=nginx.get("labels",{})
nginx_out={"labels":labels}
vols=[
    v for v in (nginx.get("volumes") or [])
    if (isinstance(v, dict) and (v.get("target") or v.get("dst") or v.get("destination")) == "/etc/nginx/conf.d/default.conf")
    or (isinstance(v, str) and ":/etc/nginx/conf.d/default.conf" in v)
]
if vols:
    nginx_out["volumes"]=vols
out={"services":{"nginx":nginx_out}}
if isinstance(data.get("volumes"), dict) and data["volumes"]:
    out["volumes"] = data["volumes"]
open(sys.argv[2],"w").write(json.dumps(out,indent=2)+"\n")' "$ACTIVE_GATEWAY" "$TMP_DIR/gateway-meta.json" \
        || ! (umask 077; cp "$TMP_DIR/gateway-meta.json" "$GATEWAY_DIR/gateway.json.tmp.$$" && chmod 600 "$GATEWAY_DIR/gateway.json.tmp.$$") \
        || ! dl07_verify_copied_private "$GATEWAY_DIR/gateway.json.tmp.$$" "$TMP_DIR/gateway-meta.json" \
        || ! mv -f "$GATEWAY_DIR/gateway.json.tmp.$$" "$GATEWAY_DIR/gateway.json" \
        || ! dl07_verify_copied_private "$GATEWAY_DIR/gateway.json" "$TMP_DIR/gateway-meta.json"; then
      rm -f "$GATEWAY_DIR/gateway.json.tmp.$$"
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法写入 Nginx 网关配置。未启动，也未删除数据卷。" \
        "Could not write Nginx gateway config. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法写入 Nginx 网关配置；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not write Nginx gateway config after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
  elif [[ -e "$GATEWAY_DIR/gateway.json" || -L "$GATEWAY_DIR/gateway.json" ]]; then
    dl_assert_engine_pin
    rm -f "$GATEWAY_DIR/gateway.json" \
      || dl07_die_pub "$dl07_wiped_volumes" \
        "无法删除旧的 Nginx 网关配置。未启动，也未删除数据卷。" \
        "Could not remove old Nginx gateway config. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法删除旧的 Nginx 网关配置；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not remove old Nginx gateway config after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  if [[ -z "${DLWB_OVERRIDE_FILE:-}" || -L "$DLWB_OVERRIDE_FILE" || ! -f "$DLWB_OVERRIDE_FILE" ]]; then
    dl07_die_pub "$dl07_wiped_volumes" \
      "暂存的镜像与端口覆写文件已丢失，已回滚发布文件。未启动，也未删除数据卷。" \
      "Staged images and ports override file is missing; rolled back published files. Services were not started and volumes were preserved." \
      "在清空数据卷之后，暂存的镜像与端口覆写文件已丢失；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
      "Staged images and ports override file is missing after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  local dlwb_pub_clean="$TMP_DIR/dlwb-override.published.yml"
  rm -f "$dlwb_pub_clean"
  if ! dl28_run_stderr_to_log dl06_run_compose_gen dl28-strip-web-secrets "$DLWB_OVERRIDE_FILE" "$dlwb_pub_clean" \
      || [[ -L "$dlwb_pub_clean" || ! -f "$dlwb_pub_clean" ]]; then
    dl07_die_pub "$dl07_wiped_volumes" \
      "无法清理覆写文件中的内联密钥。未启动，也未删除数据卷。" \
      "Could not strip inline secrets from the override file. Services were not started and volumes were preserved." \
      "在清空数据卷之后，无法清理覆写文件中的内联密钥；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
      "Could not strip inline secrets from the override file after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  local dlwb_pub_src="$dlwb_pub_clean"
  local dl08_pub_status=""
  if [[ -n "${DL08_STATE_PATH:-}" ]]; then
    local dl08_pub_err="$TMP_DIR/dl08-pub.err"
    local -a dl08_pub_args=(
      dl08-publish-override
      "$DL08_STATE_PATH"
      "${DL08_STATE_COMMITTED_EXISTS:-0}"
      "${DL08_STATE_COMMITTED_SHA:-}"
      "$dlwb_pub_src"
      "${GATEWAY_DIR}/dlwb-override.yml"
    )
    rm -f "$dl08_pub_err"
    if ! dl08_pub_status=$(dl06_run_compose_gen "${dl08_pub_args[@]}" 2>"$dl08_pub_err"); then
      [[ -s "$dl08_pub_err" ]] && dl28_redact_stream <"$dl08_pub_err" >>"$TUI_LOG" 2>/dev/null || true
      if [[ -s "$dl08_pub_err" ]] && grep -q "CONCURRENT_STATE_MODIFICATION" "$dl08_pub_err" 2>/dev/null; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "已保存配置在发布前已被并发修改，已停止发布。未启动，也未删除数据卷。" \
          "Saved deployment state changed concurrently before publication. Services were not started and volumes were preserved." \
          "在清空数据卷之后，已保存配置已被并发修改，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Saved deployment state changed concurrently after wiping volumes, so startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      fi
      if [[ -s "$dl08_pub_err" ]] && grep -qE "TRACES_OVERRIDE_MISMATCH|TRACES_SERVER_ID_REQUIRED|DLWB_OVERRIDE_MISSING" "$dl08_pub_err" 2>/dev/null; then
        dl07_die_pub "$dl07_wiped_volumes" \
          "暂存覆写文件中的 Traces 配置与已保存配置不一致，已停止发布。未启动，也未删除数据卷。" \
          "Staged override Traces configuration does not match committed deployment state. Services were not started and volumes were preserved." \
          "在清空数据卷之后，暂存覆写文件中的 Traces 配置与已保存配置不一致，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
          "Staged override Traces configuration does not match committed deployment state after wiping volumes, so startup was canceled; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
      fi
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法写入镜像与端口覆写文件。未启动，也未删除数据卷。" \
        "Could not write images and ports override file. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法写入镜像与端口覆写文件；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not write images and ports override file after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    if [[ "$dl08_pub_status" != "PUBLISHED" ]]; then
      dl07_die_pub "$dl07_wiped_volumes" \
        "镜像与端口覆写文件锁内发布确认异常，已回滚发布文件。未启动，也未删除数据卷。" \
        "Locked images and ports override publication returned an unexpected confirmation; rolled back published files. Services were not started and volumes were preserved." \
        "在清空数据卷之后，镜像与端口覆写文件锁内发布确认异常，已取消启动；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Locked images and ports override publication returned an unexpected confirmation after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
  else
    if ! (umask 077; cp "$dlwb_pub_src" "${GATEWAY_DIR}/.m2w.$$" && chmod 600 "${GATEWAY_DIR}/.m2w.$$") \
        || ! dl07_verify_copied_private "${GATEWAY_DIR}/.m2w.$$" "$dlwb_pub_src" \
        || ! mv -f "${GATEWAY_DIR}/.m2w.$$" "${GATEWAY_DIR}/dlwb-override.yml" \
        || ! dl07_verify_copied_private "${GATEWAY_DIR}/dlwb-override.yml" "$dlwb_pub_src"; then
      rm -f "${GATEWAY_DIR}/.m2w.$$"
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法写入镜像与端口覆写文件。未启动，也未删除数据卷。" \
        "Could not write images and ports override file. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法写入镜像与端口覆写文件；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not write images and ports override file after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
  fi
  DLWB_OVERRIDE_FILE="${GATEWAY_DIR}/dlwb-override.yml"
  if [[ "$dl53_has_upgrade" == 1 ]]; then
    if ! dl28_run_stderr_to_log docker_compose --profile upgrade config --format json >"$TMP_DIR/prepare-upgrade.json" \
        || { [[ ! -s "$TMP_DIR/prepare-upgrade.json" ]] && ! dl28_run_stderr_to_log docker_compose config --format json >"$TMP_DIR/prepare-upgrade.json"; } \
        || ! run_python_code 'import copy, json, sys
doc = json.loads(open(sys.argv[1], encoding="utf-8").read())
upg = json.loads(open(sys.argv[2], encoding="utf-8").read())
svcs = doc.setdefault("services", {})
mega2 = svcs["mega2"]
cut = (upg.get("services") or {}).get("mega2-snowflake-cutover")
if isinstance(cut, dict):
    copy_cut = copy.deepcopy(cut)
    copy_cut["image"] = mega2["image"]
    if "env_file" in mega2:
        copy_cut["env_file"] = copy.deepcopy(mega2["env_file"])
    env = copy_cut.get("environment")
    if isinstance(env, dict):
        for k in (
            "MEGA_DATABASE__DB_URL",
            "MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID",
            "MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY",
            "MEGA_OAUTH__INTERNAL_ADMIN_TOKEN",
        ):
            env.pop(k, None)
    svcs["mega2-snowflake-cutover"] = copy_cut
with open(sys.argv[3], "w", encoding="utf-8") as fh:
    json.dump(doc, fh, indent=2)
' "$OVERRIDE_FILE" "$TMP_DIR/prepare-upgrade.json" "$TMP_DIR/prepare-stack.json" \
        || ! chmod 600 "$TMP_DIR/prepare-stack.json"; then
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法准备升级任务配置。未启动，也未删除数据卷。" \
        "Could not prepare upgrade job configuration. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法准备升级任务配置；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not prepare upgrade job configuration after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
    tui_task_start "$(ui_text "核对数据卷、Redis 和割接状态" "Checking volumes, Redis and cutover state")"
    CLEAN_PRIVATE=1
    if ! tui_run docker_compose _prepare_stack "$TMP_DIR/prepare-stack.json"; then
      dl07_restore_publication || true
      fail_with_logs "安装中止。请使用带升级任务的新模板。检查私有文件属主与 0600 权限，确认数据目录无链接并授予 10001 写权限。旧库或 Redis 变化须停写、备份、转换 AOF 并按部署指南手动恢复（MEGA2_DEPLOY_RECOVER_THROUGH_MS）。" \
        "Installation stopped. Use a template with upgrade jobs. Check private file ownership and mode 0600. Grant UID 10001 write access to a non-symlink data directory. For existing data or Redis changes, stop writers, verify backups, convert AOF and follow the deployment guide for manual recovery (MEGA2_DEPLOY_RECOVER_THROUGH_MS)." postgres redis mega2
    fi
    tui_task_end ok
  fi
  dl_assert_engine_pin
  rm -f "$GATEWAY_DIR/rustfs-secret" "$GATEWAY_DIR/admin-token" "$GATEWAY_DIR/auth-secret" "$GATEWAY_DIR/collab-token" "$GATEWAY_DIR/mail-token"
  if ! DL28_OTP_EXPECT_PRE_ARMED="${DL28_OTP_EXPECT_PRE_ARMED:-0}" DL28_OTP_EXPECT_PRE_SHA="${DL28_OTP_EXPECT_PRE_SHA:-}" \
      dl_engine_pinned dl_credentials finalize-staged "$GATEWAY_DIR" "$MODE" "$OVERRIDE_FILE" "$pg_address"; then
    dl07_die_pub "$dl07_wiped_volumes" \
      "无法完成凭据代际提交。未启动，也未删除数据卷。" \
      "Could not finalize credential generation commit. Services were not started and volumes were preserved." \
      "在清空数据卷之后，无法完成凭据代际提交；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
      "Could not finalize credential generation commit after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
  fi
  if [[ "$ACCESS" == external && "${DL29_TLS_MODE:-auto-ca}" == "custom" ]]; then
    local -a dl29_fin_args=(
      finalize-gateway
      --gateway-dir "$GATEWAY_DIR"
      --overlay "$OVERRIDE_FILE"
      --tx-id "${dl29_tx_id:-}"
      --install-lock "$GATEWAY_DIR/install.lock"
      --in-install-lock
      --install-lock-fd 8
    )
    local dl29_fin_out="" dl29_fin_ok=0
    if dl29_fin_out=$(dl28_run_stderr_to_log dl29_run_tls_gateway "${dl29_fin_args[@]}") \
        && run_python_code 'import json, sys; doc = json.loads(sys.argv[1]); sys.exit(0 if doc.get("finalized") is True else 1)' "$dl29_fin_out"; then
      dl29_fin_ok=1
    fi
    if [[ "$dl29_fin_ok" != 1 ]]; then
      dl07_die_pub "$dl07_wiped_volumes" \
        "无法确认 TLS 网关持久化提交，已回滚发布文件。未启动，也未删除数据卷。" \
        "Could not finalize TLS gateway activation; rolled back published files. Services were not started and volumes were preserved." \
        "在清空数据卷之后，无法确认 TLS 网关持久化提交；已回滚本地配置文件，但已删除的数据卷无法通过文件回滚恢复。" \
        "Could not finalize TLS gateway activation after wiping volumes; local config files were rolled back, but removed Docker volumes cannot be restored by file rollback."
    fi
  fi
  DL07_PUBLICATION_COMMITTED=1
  DL08_STATE_ROLLBACK_ARMED=0
  DL08_STATE_META_COMMITTED=0
  DL08_RECOVERY_DIR=""
  DL07_BACKUP_ARMED=0
  DL07_TRAPS_ARMED=0
  DL07_PUBLICATION_BACKED_UP=0
  if [[ -n "${DL28_OTP_PREBAK_DIR:-}" && -d "${DL28_OTP_PREBAK_DIR:-}" ]]; then
    rm -rf -- "$DL28_OTP_PREBAK_DIR" || true
  fi
  DL28_OTP_PREBAK_READY=0
  DL28_OTP_PREBAK_STATE=""
  DL28_OTP_PREBAK_DIR=""
  DL28_OTP_PREBAK_SHA=""
  DL28_OTP_PREBAK_SZ="0"
  DL28_OTP_EXPECT_PRE_ARMED=0
  DL28_OTP_EXPECT_PRE_SHA=""
  DL28_OTP_POST_ARMED=0
  DL28_OTP_POST_EXISTS=""
  DL28_OTP_POST_SHA=""
  DL28_OTP_POST_WRITER=""
  DL28_OTP_RETAINED_BACKUP_DIR=""
  DL26_OVERRIDE_SNAP_READY=0
  DL26_REQUIRE_SNAP_DIGEST=0
  dl07_disarm_rollback_traps
  if [[ -n "${DL07_BACKUP_PARENT:-}" && -d "$DL07_BACKUP_PARENT" ]]; then
    rm -rf -- "$DL07_BACKUP_PARENT" || true
  fi
  DL07_BACKUP_PARENT=""
  DL07_BACKUP_DIR=""
  DL07_BACKUP_FINAL_COMPOSE_FILE=""
  DL07_BACKUP_FINAL_COMPOSE_STATE=""
  DL07_BACKUP_FINAL_COMPOSE_SHA=""
  DL07_BACKUP_FINAL_COMPOSE_SZ=""
  DL07_BACKUP_FINAL_COMPOSE_MODE=""
  DL07_BACKUP_FC_SEQ="0"
  DL07_TX_TOKEN=""
  DL07_FINAL_COMPOSE_TOUCHED=0
  DL07_FINAL_COMPOSE_PENDING=0
  DL07_FINAL_COMPOSE_WRITTEN_SEQ=""
  DL07_FINAL_COMPOSE_WRITTEN_SHA=""
  DL07_FINAL_COMPOSE_WRITTEN_SZ=""
  DL07_FINAL_COMPOSE_RESTORE_ALLOWED=0
  DL07_BACKUP_INVENTORY_SHA=""
  DL86_TX_CA_OWNED=0
  DL86_TX_CA_DIR=""
  DL86_TX_CA_CERT_SHA=""
  DL86_TX_CA_KEY_SHA=""
  DL86_TX_TLS_OWNED=0
  DL86_TX_TLS_DIR=""
  DL86_TX_TLS_DIGESTS=""
  DL86_TX_GW_DIR=""
  if [[ "$VOLUME_ACTION" != wipe ]]; then
    if ! dl28_run_stderr_to_log remove_our_gateway; then
      dl_assert_engine_pin
      die "$(ui_text "无法关闭本项目的旧外部入口。" "Could not shut down the previous gateway for this project.")"
    fi
  fi
  COMPOSE_FILE="$OVERRIDE_FILE"
  DL26_VERIFIED_COMPOSE_FILE=""
  USE_OVERRIDE=0
  EXTRA_COMPOSE_FILE=""
  DLWB_OVERRIDE_FILE=""
  DL06_LABELS_FILE=""
  ACTIVE_GATEWAY=""
  local need_test_account=0 need_cedar_grant=0 need_cedar_bootstrap=0
  if [[ "$MODE" == megaui && "${FEISHU_ENABLED:-0}" == 0 && "${TEST_ACCOUNT_ENABLED:-false}" == true ]]; then
    need_test_account=1
    local prev_test_user=""
    if [[ -f "$GATEWAY_DIR/test-account.json" ]]; then
      prev_test_user=$(run_python_code 'import json,sys
try:
    print(json.load(open(sys.argv[1])).get("username", ""))
except Exception:
    pass' "$GATEWAY_DIR/test-account.json")
    fi
    if [[ "$VOLUME_ACTION" != keep || ! -f "$GATEWAY_DIR/test-account.json" || "$prev_test_user" != "$TEST_USER" ]]; then
      need_cedar_grant=1
      if [[ "$ACCESS" == external ]] || run_python_code 'import json,sys
env=json.load(open(sys.argv[1])).get("services",{}).get("mega2",{}).get("environment",{})
sys.exit(0 if str(env.get("MEGA_CEDAR__ENFORCEMENT","")).lower() == "enforce" else 1)' "$TMP_DIR/final.json"; then
        need_cedar_bootstrap=1
      fi
    fi
  fi
  tui_task_end ok
  prepare_host_volume_dirs
  if dl06_write_scope_evidence 2>"$TMP_DIR/dl06-scope.err"; then
    if [[ -s "$TMP_DIR/dl06-scope.err" ]]; then
      local dl06_warn=""
      while IFS= read -r dl06_warn; do
        [[ -n "$dl06_warn" ]] || continue
        dl28_append_log "$dl06_warn"
        ui_warn "$dl06_warn" "$dl06_warn"
      done <"$TMP_DIR/dl06-scope.err"
    fi
  else
    dl06_rc=$?
    cat "$TMP_DIR/dl06-scope.err" >&2
    if [[ "$VOLUME_ACTION" == wipe ]]; then
      dl06_die_code "$dl06_rc" \
        "无法写入作用域归属标记；此前已清空命名卷，服务未启动。" \
        "Could not write the bind ownership markers after wiping volumes; services were not started."
    else
      dl06_die_code "$dl06_rc" \
        "无法写入作用域归属标记。未启动，也未删除数据卷。" \
        "Could not write the bind ownership markers. Services were not started and volumes were preserved."
    fi
  fi
  # The web service was renamed from website-next; its old container still holds the web port.
  local legacy_ids legacy_id
  dl_assert_engine_pin
  legacy_ids=$(dl_docker ps -aq --filter "label=com.docker.compose.project=$PROJECT" \
    --filter "label=com.docker.compose.service=website-next")
  for legacy_id in $legacy_ids; do
    # Re-verify before every individual removal, not just once before the loop.
    dl_assert_engine_pin
    tui_run dl_docker rm -f "$legacy_id" \
      || die "$(ui_text "无法删除旧的 website-next 容器。未启动，也未删除数据卷。" "Could not remove the old website-next container. Services were not started and volumes were preserved.")"
  done
  if [[ "$need_cedar_bootstrap" == 1 ]]; then
    (
      umask 077
      cat >"$TMP_DIR/bootstrap-cedar.yml" <<'YAML'
services:
  mega2:
    environment:
      MEGA_CEDAR__ENFORCEMENT: "off"
YAML
    )
    EXTRA_BOOTSTRAP_COMPOSE="$TMP_DIR/bootstrap-cedar.yml"
  fi
  up_args=(up -d --wait)
  # The configured hold replaces this requested policy only after readiness.
  while IFS= read -r _pull_flag; do
    [[ -n "$_pull_flag" ]] && up_args+=("$_pull_flag")
  done < <(_dl_compose_pull_flags up "${DEPLOY_PULL_POLICY:-always}")
  if [[ "$RECREATE" == 1 && "$VOLUME_ACTION" != wipe ]]; then
    if [[ "$ADMIN_LIST" != "${SAVED_ADMIN_LIST:-}" || "$ADMIN_EMAILS" != "${SAVED_ADMIN_EMAILS:-}" ]]; then
      ui_info "已有系统管理员邮箱或根仓库初始化完成后，修改配置不会更新权限；请在应用内或 ACL 中更新。" "If the system-admin email seal or root repository initialization is complete, changing configuration does not update permissions; update them in the app or ACL."
    fi
    up_args+=(--force-recreate)
  fi
  # Keep TLS ingress closed until the private services and capabilities pass.
  # apply_stack aborts on saved database.mode=external above before reaching this block.
  if [[ "$ACCESS" == external ]]; then
    up_args+=(postgres redis rustfs rustfs-init mega2)
    if [[ "$MODE" == megaui ]]; then up_args+=(website-db-init megaui-collab megaui-next); fi
  fi
  dl_assert_engine_pin
  if [[ "$dl53_has_upgrade" == 1 ]]; then
    tui_task_start "$(ui_text "启动应用" "Starting the application")"
    local -a up_mega2=(up -d --no-deps --wait)
    local saved_never_m2="${DL59_PULL_NEVER_FILE:-}"
    if [[ "${COMPOSE_UP_PULL:-1}" != 1 ]]; then
      _dl_activate_pull_never mega2 \
        || die "$(ui_text "无法强制使用 pull_policy: never 启动 Mega2。" "Cannot enforce pull_policy: never for Mega2 startup.")"
    fi
    while IFS= read -r _pull_flag; do
      [[ -n "$_pull_flag" ]] && up_mega2+=("$_pull_flag")
    done < <(_dl_compose_pull_flags up never)
    if [[ "$RECREATE" == 1 ]]; then up_mega2+=(--force-recreate); fi
    if ! tui_run docker_compose "${up_mega2[@]}" mega2 || ! tui_run run_py verify-app "$GATEWAY_DIR" "$PROJECT"; then
      DL59_PULL_NEVER_FILE="$saved_never_m2"
      docker_compose stop mega2 >>"$TUI_LOG" 2>&1 || true
      fail_with_logs "启动失败。" "Startup failed." redis mega2
    fi
    DL59_PULL_NEVER_FILE="$saved_never_m2"
    if [[ "$MODE" == megaui ]]; then
      local -a run_dbinit=(run --rm --no-deps -T)
      local -a up_web=(up -d --no-deps --wait)
      while IFS= read -r _pull_flag; do
        [[ -n "$_pull_flag" ]] && run_dbinit+=("$_pull_flag")
      done < <(_dl_compose_pull_flags run "${DEPLOY_PULL_POLICY:-always}")
      while IFS= read -r _pull_flag; do
        [[ -n "$_pull_flag" ]] && up_web+=("$_pull_flag")
      done < <(_dl_compose_pull_flags up "${DEPLOY_PULL_POLICY:-always}")
      if [[ "$RECREATE" == 1 && "$VOLUME_ACTION" != wipe ]]; then up_web+=(--force-recreate); fi
      if ! tui_run docker_compose "${run_dbinit[@]}" website-db-init ||
         ! tui_run docker_compose "${up_web[@]}" megaui-collab megaui-next; then
        fail_with_logs "启动失败。" "Startup failed." website-db-init postgres redis mega2 megaui-next megaui-collab
      fi
    fi
    run_py retire-private "$PROJECT" "$GATEWAY_DIR/gateway.json"
    CLEAN_PRIVATE=0
    tui_task_end ok
    tui_task_start "$(ui_text "健康检查" "Health checks")"
    check_health "http://127.0.0.1:${PORT_MEGA2}/readyz" mega2
  else
    tui_task_start "$(ui_text "拉取镜像并启动服务（策略 ${DEPLOY_PULL_POLICY}）" "Pulling images and starting services (policy ${DEPLOY_PULL_POLICY})")"
    if ! tui_run docker_compose "${up_args[@]}"; then
      EXTRA_BOOTSTRAP_COMPOSE=""
      if [[ "$MODE" == megaui ]]; then
        fail_with_logs "启动失败。" "Startup failed." website-db-init postgres mega2 megaui-next megaui-collab
      fi
      fail_with_logs "启动失败。" "Startup failed." mega2
    fi
    tui_task_end ok
    tui_task_start "$(ui_text "健康检查" "Health checks")"
  fi
  if ! dl28_run_stderr_to_log curl --noproxy '*' -fsS --max-time 15 "http://127.0.0.1:${PORT_MEGA2}/api/openapi.json" |
    dl28_run_stderr_to_log run_python_code 'import json, sys
paths = json.load(sys.stdin)["paths"]
enabled = any(p.startswith("/api/v1/repos/{repo}/artifacts/") for p in paths)
sys.exit(enabled != (sys.argv[1] == "true"))' "$ARTIFACTS_ENABLED"; then
    EXTRA_BOOTSTRAP_COMPOSE=""
    tui_task_end fail
    tui_logs_hint mega2
    if [[ "$ARTIFACTS_ENABLED" == false ]]; then
      dl_assert_engine_pin
      tui_run docker_compose stop mega2 || die "$(ui_text "无法验证制品 API 已关闭，且停止 Mega2 失败。" "Could not verify the artifact API was disabled or stop Mega2.")"
      die "$(ui_text "无法验证制品 API 已关闭，已停止 Mega2 并保留数据卷。请选用支持 Artifact 开关的镜像。" "Could not verify the artifact API was disabled. Mega2 was stopped and volumes were preserved. Select an image that supports the Artifact setting.")"
    fi
    die "$(ui_text "无法验证 Artifact 存储已启用。请检查 Mega2 服务与镜像。" "Could not verify artifact storage is enabled. Check the Mega2 service and image.")"
  fi
  if [[ "$MODE" == megaui ]]; then
    local health_roles="mega2"
    if dl83_role_endpoint_active "ports.web" "${PORT_WEB:-}"; then
      check_health "http://127.0.0.1:${PORT_WEB}/api/health" megaui-next
      health_roles="${health_roles} · website"
    fi
    if dl83_role_endpoint_active "ports.collab" "${PORT_COLLAB:-}"; then
      check_health "http://127.0.0.1:${PORT_COLLAB}/health" megaui-collab
      health_roles="${health_roles} · collab"
    fi
    tui_task_end ok "$health_roles"
  else
    tui_task_end ok "mega2"
  fi

  local provisioned_json="" provision_status=0
  if [[ "$need_test_account" == 1 ]]; then
    if [[ -z "${TEST_PASSWORD:-}" ]]; then
      TEST_PASSWORD=$(run_py generate-password)
    fi
    local auth_origin="http://127.0.0.1:${PORT_WEB}" fresh_flag=0
    if [[ "$ACCESS" == external ]]; then
      auth_origin="https://${DOMAIN:-$BIND_IP}:${GW_WEB}"
    fi
    if [[ "$VOLUME_ACTION" != keep ]]; then
      fresh_flag=1
    fi
    tui_task_start "$(ui_text "配置测试账号 ${TEST_USER}（/project push）" "Provisioning test account ${TEST_USER} (/project push)")"
    if provisioned_json=$(
      DL_WEB_URL="http://127.0.0.1:${PORT_WEB}" \
      DL_MEGA2_URL="http://127.0.0.1:${PORT_MEGA2}" \
      DL_AUTH_ORIGIN="$auth_origin" \
      DL_TEST_USER="$TEST_USER" \
      DL_TEST_EMAIL="$TEST_EMAIL" \
      DL_TEST_PASSWORD="$TEST_PASSWORD" \
      DL_TEST_SSH_PUBKEY="${TEST_SSH_PUBKEY:-}" \
      DL_CRED_FILE="$GATEWAY_DIR/test-account.json" \
      DL_GRANT_CEDAR="$need_cedar_grant" \
      DL_FRESH_VOLUME="$fresh_flag" \
      dl28_run_stderr_to_log run_py provision-test-account
    ); then
      provision_status=0
      tui_task_end ok
    else
      provision_status=$?
      if [[ "$provision_status" == 2 ]]; then
        tui_task_end warn
        ui_note "已跳过更新现有测试账号（保留卷模式下密码不匹配）。" "Skipped the test account update (password mismatch on kept volumes)."
      else
        if [[ -n "${EXTRA_BOOTSTRAP_COMPOSE:-}" ]]; then
          EXTRA_BOOTSTRAP_COMPOSE=""
          dl_assert_engine_pin
          docker_compose stop mega2 >/dev/null 2>&1 || true
        fi
        die "$(ui_text "创建测试账号失败，请查看以上错误输出。" "Failed to provision test account; see error output above.")"
      fi
    fi
  fi

  if [[ -n "${EXTRA_BOOTSTRAP_COMPOSE:-}" ]]; then
    dl_assert_engine_pin
    _dl_restart_mega2_with_cedar
  fi

  if [[ "${SSH_ENABLED:-false}" == true ]]; then
    tui_task_start "$(ui_text "检查 Git SSH 端口" "Checking the Git SSH port")"
    dl28_run_all_to_log run_py check-tcp-ssh 127.0.0.1 "$PORT_SSH" || die "$(ui_text "Mega2 SSH 服务未就绪（127.0.0.1:${PORT_SSH}）。" "Mega2 SSH server is not ready (127.0.0.1:${PORT_SSH}).")"
    tui_task_end ok "127.0.0.1:${PORT_SSH}"
  fi

  if [[ "$ACCESS" == external ]]; then start_gateway; fi
  if [[ "$ACCESS" == external ]]; then
    local -a dl86_prune_args=(
      prune-releases
      --gateway-dir "$GATEWAY_DIR"
      --overlay "${OVERRIDE_FILE:-$GATEWAY_DIR/deploy-local.compose.yml}"
      --install-lock "$GATEWAY_DIR/install.lock"
      --in-install-lock
      --install-lock-fd 8
    )
    if [[ -n "${DL86_GATEWAY_RESERVATION_ID:-}" ]]; then
      dl86_prune_args+=(--reservation-id "$DL86_GATEWAY_RESERVATION_ID")
    fi
    dl28_run_stderr_to_log --fallback-stderr dl29_run_tls_gateway "${dl86_prune_args[@]}" >/dev/null \
      || die "$(ui_text "无法清理旧的 TLS 版本。服务已启动，请检查 tls-releases。" "Could not prune old TLS releases. Services are running; inspect tls-releases.")"
    DL86_GATEWAY_RESERVATION_ID=""
  fi
  print_install_summary "$need_test_account" "$provision_status" "$provisioned_json" "$((SECONDS - install_start))"
  DL26_VERIFIED_COMPOSE_FILE=""
  dl26_release_compose_base_lock
}

# Final result on stdout: addresses, files and the test account.
print_install_summary() {
  local need_test_account="$1" provision_status="$2" provisioned_json="$3" elapsed="$4"
  local host="${DOMAIN:-$BIND_IP}" mode=plain color=0 fields user email password token cred git_http_base
  local -a cells
  if [[ "$TUI_RICH" == 1 && -t 1 ]]; then mode=rich; color=$TUI_COLOR; fi
  cells=("#$(ui_text "本机访问" "On this device")" "")
  if [[ "$MODE" == megaui ]] && dl83_role_endpoint_active "ports.web" "${PORT_WEB:-}"; then
    cells+=("$(ui_text "网页" "Web")" "url:http://127.0.0.1:${PORT_WEB}")
  fi
  cells+=("mega2" "url:http://127.0.0.1:${PORT_MEGA2}")
  if [[ "$MODE" == megaui ]] && dl83_role_endpoint_active "ports.collab" "${PORT_COLLAB:-}"; then
    cells+=("$(ui_text "协作" "Collaboration")" "url:ws://127.0.0.1:${PORT_COLLAB}")
  fi
  if [[ "${SSH_ENABLED:-false}" == true && "$ACCESS" != external ]]; then
    cells+=("SSH" "url:ssh://git@127.0.0.1:${PORT_SSH}/project")
  fi
  if [[ "$ACCESS" == external ]]; then
    cells+=("#$(ui_text "其他设备 · HTTPS" "Other devices · HTTPS")" "")
    [[ -z "$GW_WEB" ]] || cells+=("$(ui_text "网页" "Web")" "url:https://${host}:${GW_WEB}/en/signin")
    cells+=("Git/API" "url:https://${host}:${GW_GIT}" "$(ui_text "对象" "Objects")" "url:https://${host}:${GW_S3}")
    [[ -z "${GW_SSH:-}" ]] || cells+=("Git SSH" "url:ssh://git@${host}:${GW_SSH}/project")
    if [[ -n "$DOMAIN" ]]; then
      cells+=("DNS / hosts" "$(ui_text "${DOMAIN} → ${BIND_IP}（需自行配置）" "${DOMAIN} → ${BIND_IP} (configure on clients)")")
    fi
    if [[ "${DL29_TLS_MODE:-auto-ca}" == "custom" ]]; then
      cells+=("$(ui_text "TLS 证书" "TLS certificate")" "$(tui_path "$GATEWAY_DIR/tls/server.crt")")
      if [[ -n "${GW_FINGERPRINT:-}" ]]; then
        cells+=("$(ui_text "叶证书 SHA-256" "Leaf SHA-256")" "dim:${GW_FINGERPRINT:0:48}")
        [[ ${#GW_FINGERPRINT} -le 48 ]] || cells+=("" "dim:${GW_FINGERPRINT:48}")
      fi
      if [[ -n "${DL29_TLS_CA_FILE:-}" ]]; then
        cells+=("$(ui_text "CA 证书" "CA certificate")" "$(tui_path "$GATEWAY_DIR/tls/ca.crt")")
        if [[ -n "${GW_CA_FINGERPRINT:-}" ]]; then
          cells+=("$(ui_text "CA SHA-256" "CA SHA-256")" "dim:${GW_CA_FINGERPRINT:0:48}")
          [[ ${#GW_CA_FINGERPRINT} -le 48 ]] || cells+=("" "dim:${GW_CA_FINGERPRINT:48}")
        fi
      fi
    else
      cells+=("$(ui_text "CA 证书" "CA certificate")" "$(tui_path "$GATEWAY_DIR/ca/ca.crt")")
      if [[ -n "${GW_FINGERPRINT:-}" ]]; then
        cells+=("SHA-256" "dim:${GW_FINGERPRINT:0:48}")
        [[ ${#GW_FINGERPRINT} -le 48 ]] || cells+=("" "dim:${GW_FINGERPRINT:48}")
      fi
    fi
    [[ "$MODE" != storage ]] || cells+=("$(ui_text "Git 写入令牌" "Git write token")" "$(tui_path "$GATEWAY_DIR/push-token")")
  fi
  cells+=("#$(ui_text "文件" "Files")" "" "Compose" "$(tui_path "$COMPOSE_FILE")")
  [[ "$USE_OVERRIDE" != 1 ]] || cells+=("$(ui_text "覆盖文件" "Override")" "$(tui_path "$OVERRIDE_FILE")")
  cells+=("$(ui_text "安装日志" "Install log")" "$(tui_path "$TUI_LOG")")
  MEGA2_TUI_MODE=$mode MEGA2_TUI_COLOR=$color run_py panel ok \
    "$(ui_text "已启动 · 用时 $(tui_elapsed "$elapsed")" "Services started · $(tui_elapsed "$elapsed")")" "${cells[@]}"
  if [[ "$need_test_account" == 1 && "$provision_status" == 0 && -n "$provisioned_json" ]]; then
    git_http_base="http://127.0.0.1:${PORT_MEGA2}"
    [[ "$ACCESS" != external ]] || git_http_base="https://${host}:${GW_GIT}"
    fields=$(printf '%s' "$provisioned_json" | run_python_code 'import json, sys
info = json.load(sys.stdin)
for key in ("username", "email", "cred_file"):
    print(info.get(key, ""))')
    { IFS= read -r user; IFS= read -r email; IFS= read -r cred || true; } <<< "$fields"
    MEGA2_TUI_MODE=$mode MEGA2_TUI_COLOR=$color run_py panel info \
      "$(ui_text "测试账号（含 /project push 权限）" "Test account (/project push)")" \
      "$(ui_text "用户名" "Username")" "$user" "$(ui_text "邮箱" "Email")" "$email" \
      "$(ui_text "密码" "Password")" "<redacted>" "$(ui_text "令牌" "Token")" "<redacted>" \
      "$(ui_text "凭据文件" "File")" "$(tui_path "$cred")" \
      "#$(ui_text "HTTP 测试" "HTTP test")" "" \
      "" "git clone ${git_http_base}/project.git && cd project" \
      "" "dim:$(ui_text "推送时使用 ${user}:<令牌>" "push with ${user}:<token>")"
  fi
  if [[ "$mode" == rich && "$color" == 1 ]]; then
    printf '%s└%s  %s\n' "$T_GRAY" "$T_RESET" "$(ui_text "安装完成。" "Installation complete.")"
  else
    printf '└  %s\n' "$(ui_text "安装完成。" "Installation complete.")"
  fi
}

if declare -F dl_install_post_deploy_summary_hook >/dev/null 2>&1; then
  dl_install_post_deploy_summary_hook
fi

check_host() {
  local docker_error compose_version detail platform_snap
  case "$(uname -s)" in
    Darwin) HOST_OS=macos ;;
    Linux) HOST_OS=linux ;;
    *) die "$(ui_text "只支持在 macOS 或 Linux 上安装。" "The installer supports macOS and Linux.")" ;;
  esac
  tui_task_start "$(ui_text "检查运行环境" "Checking the environment")"
  if [[ "$HOST_OS" == macos ]]; then
    if [[ ! -d /Applications/OrbStack.app ]] && ! command -v orb >/dev/null 2>&1; then
      die "$(ui_text "未安装 OrbStack。macOS 本机安装需要 OrbStack（/Applications/OrbStack.app，或 PATH 里的 orb）。" "Install OrbStack on macOS (/Applications/OrbStack.app or orb on PATH).")"
    fi
  fi
  if ! command -v docker >/dev/null 2>&1; then
    die "$(ui_text "未找到 docker。" "Docker was not found.")"
  fi
  if ! docker compose version >/dev/null 2>&1; then
    die "$(ui_text "未找到 Docker Compose v2。需要能运行 docker compose version；旧的 docker-compose 命令不算。" "Docker Compose v2 is required. Check that docker compose version works.")"
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    die "$(ui_text "需要 python3 来读取 Compose 配置并生成覆盖文件。" "Python 3 is required to read Compose configuration and generate overrides.")"
  fi
  if ! command -v curl >/dev/null 2>&1; then
    die "$(ui_text "需要 curl 来下载 Compose 文件和做启动后的健康检查。" "curl is required to download Compose files and run health checks.")"
  fi
  _dl_surface_listener_warnings
  if ! command -v lsof >/dev/null 2>&1 && ! command -v ss >/dev/null 2>&1; then
    die "$(ui_text "无法检查端口占用：需要 lsof 或 ss。" "Checking port availability requires lsof or ss.")"
  fi
  if ! _dl_read_compose_caps; then
    dl28_append_log "$platform_compose"
    die "$(ui_text "Compose 能力预检失败，已在任何变更前停止。" "Compose capability preflight failed and stopped before any change.") ($(dl_json_error_summary "$platform_compose"))"
  fi
  dl28_append_log "$platform_compose"
  _dl_load_compose_pull_caps "$platform_compose" || die "$(ui_text "Compose 能力快照解析失败，已在任何变更前停止。" "Failed to parse Compose capability snapshot; stopped before any change.")"
  if ! platform_snap=$(dl_engine_snapshot 2>&1); then
    dl28_append_log "$platform_snap"
    die "$(ui_text "Docker 引擎预检失败，已在任何变更前停止。" "Docker engine preflight failed and stopped before any change.") ($(dl_json_error_summary "$platform_snap"))"
  fi
  dl28_append_log "$platform_snap"
  ENGINE_SNAPSHOT=$platform_snap
  ENGINE_ENDPOINT=$(run_python_code 'import json,sys; print(json.loads(sys.argv[1])["endpoint"])' "$ENGINE_SNAPSHOT" 2>/dev/null || true)
  if [[ -z "$ENGINE_ENDPOINT" ]]; then
    die "$(ui_text "Docker 引擎快照缺少 endpoint，已在任何变更前停止。" "Docker engine snapshot is missing endpoint; stopped before any change.")"
  fi
  if ! docker_error=$(dl_docker version --format '{{.Server.Version}}' 2>&1); then
    dl28_append_log "$docker_error"
    case "$docker_error" in
      *"permission denied"*|*"operation not permitted"*)
        die "$(ui_text "当前进程没有访问 Docker API 的权限。请检查当前 Docker context 和 socket 访问权限。" "Access to the Docker API was denied. Check your Docker context and socket permissions.")" ;;
      *) die "$(ui_text "无法连接当前 Docker context 的引擎。请检查 context、socket 和引擎状态。" "Cannot connect to the Docker engine. Check the context, socket and engine status.")" ;;
    esac
  fi
  compose_version=$(dl_docker compose version --short 2>/dev/null || true)
  detail="Linux"
  [[ "$HOST_OS" != macos ]] || detail="macOS · OrbStack"
  detail="${detail} · Docker ${docker_error}"
  [[ -z "$compose_version" ]] || detail="${detail} · Compose ${compose_version#v}"
  tui_task_end ok "$detail"
}

resolve_state_dir() {
  local dl06_rc=0
  STATE_DIR=""
  if dl06_resolve_scope; then :; else
    dl06_rc=$?
    dl06_die_code "$dl06_rc" \
      "无法解析部署目录或逻辑项目名。可设置 MEGA2_DEPLOY_DIR 指定保存目录。" \
      "Could not resolve the deployment directory or logical project name. Set MEGA2_DEPLOY_DIR to choose a deployment directory."
  fi
}

compose_base_url() {
  local ref="${MEGA2_COMPOSE_REF:-main}"
  local base="${MEGA2_COMPOSE_BASE_URL:-https://raw.githubusercontent.com/gitmono-dev/mega2/${ref}}"
  while [[ "$base" == */ ]]; do
    base="${base%/}"
  done
  if ! valid_http_url "$base"; then
    die "$(ui_text "MEGA2_COMPOSE_BASE_URL 无效：${base}（必须以 http:// 或 https:// 开头且不能包含空白）。" "Invalid MEGA2_COMPOSE_BASE_URL: ${base}. Use http:// or https:// without whitespace.")"
  fi
  COMPOSE_BASE_URL=$base
}

official_compose_filename() {
  case "${1}:${2}" in
    macos:megaui) OFFICIAL_COMPOSE_NAME="macos-orbstack-megaui-compose.yml" ;;
    macos:storage) OFFICIAL_COMPOSE_NAME="macos-orbstack-storage-only-compose.yml" ;;
    linux:megaui) OFFICIAL_COMPOSE_NAME="linux-megaui-compose.yml" ;;
    linux:storage) OFFICIAL_COMPOSE_NAME="linux-storage-only-compose.yml" ;;
    *)
      OFFICIAL_COMPOSE_NAME=""
      return 1
      ;;
  esac
}

is_official_compose_name() {
  case "$1" in
    macos-orbstack-megaui-compose.yml|\
    macos-orbstack-storage-only-compose.yml|\
    linux-megaui-compose.yml|\
    linux-storage-only-compose.yml)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

classify_mode_name() {
  case "$(trim "$1")" in
    megaui|MegaUI|MEGAUI)
      CHOSEN_MODE=megaui
      return 0
      ;;
    storage|storage-only|STORAGE|STORAGE-ONLY)
      CHOSEN_MODE=storage
      return 0
      ;;
    *)
      CHOSEN_MODE=""
      return 1
      ;;
  esac
}

setup_menu() {
  local status=0
  tui_flush
  MENU_CHOICE=$(run_py menu "$@" <&3 2>&4) || status=$?
  if [[ "$status" == 0 ]]; then return; fi
  if [[ "$status" == 130 ]]; then quit_clean "$(ui_text "已退出安装。" "Installer exited.")"; fi
  die "$(ui_text "无法读取终端菜单。" "Cannot read the terminal menu.")"
}

ask_access() {
  local addresses primary ip error selected=0 default_choice=0
  local -a ips
  [[ "${ACCESS:-local}" != external ]] || default_choice=1
  setup_menu "$(ui_text "哪些设备可以连接？" "Which devices can connect?")" "$default_choice" \
    "$(ui_text "仅此设备 · 回环地址" "This device only · loopback")" \
    "$(ui_text "其他设备 · Nginx HTTPS" "Other devices · Nginx HTTPS")" \
    "$(ui_text "返回部署内容" "Back to deployment settings")"
  if [[ "$MENU_CHOICE" == 3 ]]; then WIZARD_STEP=1; return; fi
  if [[ "$MENU_CHOICE" == 1 ]]; then ACCESS=local; DL44_ACCESS_SELECTED=1; WIZARD_STEP=3; return; fi
  ACCESS=external
  command -v openssl >/dev/null || die "$(ui_text "启用 HTTPS 需要 OpenSSL。" "HTTPS requires OpenSSL.")"
  addresses=$(run_py interface-ips) || die "$(ui_text "无法读取网卡地址。Linux 需要 iproute2。" "Cannot read interface addresses. Linux requires iproute2.")"
  if [[ -z "$addresses" ]]; then ui_warn "没有可用网卡，可选择仅此设备。" "No usable interface was found. Choose this device only."; return; fi
  primary=${addresses%%$'\n'*}
  if ! grep -Fxq -- "${BIND_IP:-}" <<< "$addresses"; then BIND_IP=$primary; fi
  ips=()
  while IFS= read -r ip; do
    [[ -n "$ip" ]] || continue
    [[ "$ip" != "$BIND_IP" ]] || selected=${#ips[@]}
    ips+=("$ip")
  done <<< "$addresses"
  setup_menu "$(ui_text "Nginx 监听哪一个本机 IPv4 地址" "Local IPv4 address for Nginx")" "$selected" "${ips[@]}"
  BIND_IP=${ips[$((MENU_CHOICE - 1))]}
  while true; do
    prompt_default "$(ui_text "访问域名（- 使用 IP；如填写，请解析到 ${BIND_IP}）" "Domain name (- to use the IP; otherwise point the name to ${BIND_IP})")" "${DOMAIN:--}"
    [[ "$PROMPT_REPLY" != "-" ]] || PROMPT_REPLY=""
    if error=$(run_py validate-address "$BIND_IP" "$PROMPT_REPLY" 2>&1); then DOMAIN=$PROMPT_REPLY; break; fi
    prompt_invalid "$error" "$error"
  done
  if [[ -n "$DOMAIN" ]]; then
    ui_note "请在每台访问设备的 DNS 或 hosts 中将 ${DOMAIN} 解析到 ${BIND_IP}；安装程序不会自动配置解析。" \
      "Configure DNS or hosts on each client to resolve ${DOMAIN} to ${BIND_IP}; the installer does not configure name resolution."
  fi
  if ask_yes "$(ui_text "自定义 Nginx 对外端口？" "Customize external Nginx ports?")"; then
    if [[ "$MODE" == megaui ]]; then ask_tls_port PREFERRED_WEB "$(ui_text "网页 HTTPS" "Web HTTPS")" 8443; fi
    ask_tls_port PREFERRED_GIT "Git/API HTTPS" 9443
    ask_tls_port PREFERRED_S3 "$(ui_text "对象 HTTPS" "Object HTTPS")" 10443
    if [[ "${SSH_ENABLED:-false}" == true ]]; then ask_tls_port PREFERRED_SSH "Git SSH" "${PREFERRED_SSH:-$SSH_PORT}"; fi
  fi
  if [[ "$(dl29_preview_tls_mode)" == "custom" ]]; then
    ui_note "安装时使用自备 TLS 证书，不会生成本地 CA。省略 tls.ca_file 时客户端使用系统信任库。" \
      "The installer uses the supplied TLS certificate and does not create a local CA. When tls.ca_file is omitted, clients use the system trust store."
  else
    ui_note "安装时自动签发本地 CA 证书。其他设备首次使用时需信任该 CA。" "The installer issues a local CA certificate. Other devices must trust it before connecting."
  fi
  DL44_ACCESS_SELECTED=1
  WIZARD_STEP=3
}

ask_tls_port() {
  local name="$1" label="$2" fallback="$3"
  while true; do
    prompt_default "$label" "${!name:-$fallback}"
    if valid_port "$PROMPT_REPLY"; then printf -v "$name" '%s' "$PROMPT_REPLY"; return; fi
    prompt_invalid "请输入 1024–65535 范围内的端口。" "Enter a port from 1024 to 65535."
  done
}

choose_gateway_ports() {
  local gw_bind="${BIND_IP:-127.0.0.1}"
  GW_WEB=""
  GW_SSH=""
  if [[ "$MODE" == megaui ]]; then
    choose_port GW_WEB "$PREFERRED_WEB" "$(ui_text "Nginx 网页 HTTPS" "Nginx web HTTPS")" "$gw_bind" "0" "ports.gateway_web"
    PREFERRED_WEB=$GW_WEB
  fi
  choose_port GW_GIT "$PREFERRED_GIT" "Nginx Git HTTPS" "$gw_bind" "0" "ports.gateway_git"
  choose_port GW_S3 "$PREFERRED_S3" "$(ui_text "Nginx 对象 API HTTPS" "Nginx object API HTTPS")" "$gw_bind" "0" "ports.gateway_object"
  PREFERRED_GIT=$GW_GIT
  PREFERRED_S3=$GW_S3
  if [[ "${SSH_ENABLED:-false}" == true ]]; then
    choose_port GW_SSH "${PREFERRED_SSH:-$SSH_PORT}" "Nginx Git SSH" "$gw_bind" "0" "ports.gateway_ssh"
    PREFERRED_SSH=$GW_SSH
    SSH_PORT=$GW_SSH
  fi
}

remove_our_gateway() {
  local ids id
  ids=$(dl_docker ps -aq --filter "label=com.docker.compose.project=$PROJECT" \
    --filter 'label=com.docker.compose.service=nginx' --filter 'label=ai.gitmega.deploy-local.gateway=1') || return 1
  for id in $ids; do
    # The daemon can be swapped between two removals; re-verify each iteration.
    dl_assert_engine_pin
    dl_docker rm -f "$id" >/dev/null || return 1
  done
}

start_gateway() {
  local host="${DOMAIN:-$BIND_IP}" port path capability
  if [[ "$MODE" == megaui ]]; then
    tui_task_start "$(ui_text "检查网页与协作镜像能力" "Checking web and collaboration image capabilities")"
    capability=$(dl28_run_stderr_to_log curl --noproxy '*' -fsS --max-time 10 "http://127.0.0.1:$PORT_COLLAB/health") \
      || die "$(ui_text "无法读取协作服务的健康检查。" "Could not read the collaboration health check.")"
    if ! run_python_code 'import json,sys;sys.exit(json.load(sys.stdin).get("documentAccess") != "website")' <<< "$capability"; then
      die "$(ui_text "协作镜像缺少文档权限回调。请使用包含该功能的 MegaUI 镜像版本。" "The collaboration image lacks the document authorization callback. Select a MegaUI image that supports it.")"
    fi
    capability=$(dl28_run_stderr_to_log curl --noproxy '*' -fsS --max-time 15 "http://127.0.0.1:$PORT_WEB/en/signin") \
      || die "$(ui_text "无法读取网页登录页。" "Could not read the web sign-in page.")"
    if [[ "$capability" != *'data-collab-url="/collab"'* ]]; then
      die "$(ui_text "网页镜像缺少同源 WebSocket 配置，请更新网页镜像。" "The web image lacks same-origin WebSocket configuration. Update the web image.")"
    fi
    tui_task_end ok
  fi
  tui_task_start "$(ui_text "启动 Nginx HTTPS 入口" "Starting the Nginx HTTPS gateway")"
  dl_assert_engine_pin
  local -a nginx_run=(run --rm --no-deps)
  local flag saved_never="${DL59_PULL_NEVER_FILE:-}"
  local pinned_pull="${DEPLOY_PULL_POLICY:-always}" pinned_override=""
  if declare -F dl_pinned_pull_flag >/dev/null 2>&1; then
    pinned_pull=$(dl_pinned_pull_flag "${PROJECT:-mega2}" "${DEPLOY_PULL_POLICY:-always}") || die "$(ui_text "已钉版本状态不完整，已停止 Nginx 配置检查。" "Pinned image state is incomplete; Nginx configuration check stopped.")"
    if [[ "$pinned_pull" == never ]] && declare -F dl_pinned_override_for_up >/dev/null 2>&1; then
      pinned_override=$(dl_pinned_override_for_up "${PROJECT:-mega2}") || die "$(ui_text "已钉版本覆盖文件不可用，已停止 Nginx 配置检查。" "Pinned image override file is unavailable; Nginx configuration check stopped.")"
      DL59_PULL_NEVER_FILE="$pinned_override"
    fi
  fi
  if [[ "${COMPOSE_RUN_PULL:-1}" != 1 && "$pinned_pull" == never && -z "${DL59_PULL_NEVER_FILE:-}" ]]; then
    _dl_activate_pull_never nginx \
      || die "$(ui_text "无法强制 Nginx 配置检查使用 pull_policy: never，已停止。" "Cannot enforce pull_policy: never for the local Nginx config check.")"
  fi
  while IFS= read -r flag; do
    [[ -n "$flag" ]] && nginx_run+=("$flag")
  done < <(_dl_compose_pull_flags run "$pinned_pull")
  nginx_run+=(-T nginx nginx -t)
  dl_assert_engine_pin
  local dl15_runner=tui_run
  if declare -F dl15_orig_tui_run >/dev/null 2>&1; then dl15_runner=dl15_orig_tui_run; fi
  dl15_run_guarded deploy "$dl15_runner" docker_compose "${nginx_run[@]}" \
    || die "$(ui_text "Nginx 配置未通过校验，入口仍然关闭。" "Nginx configuration validation failed. The gateway remains closed.")"
  DL59_PULL_NEVER_FILE="$saved_never"
  dl_assert_engine_pin
  local -a nginx_up=(up -d --no-deps --wait)
  if [[ "${COMPOSE_UP_PULL:-1}" != 1 ]]; then
    _dl_activate_pull_never nginx \
      || die "$(ui_text "无法强制 Nginx 启动使用 pull_policy: never，已停止。" "Cannot enforce pull_policy: never for the local Nginx start.")"
  fi
  while IFS= read -r flag; do
    [[ -n "$flag" ]] && nginx_up+=("$flag")
  done < <(_dl_compose_pull_flags up never)
  nginx_up+=(nginx)
  dl_assert_engine_pin
  if ! tui_run docker_compose "${nginx_up[@]}"; then
    DL59_PULL_NEVER_FILE="$saved_never"
    dl28_run_all_to_log remove_our_gateway || true
    die "$(ui_text "Nginx 启动失败。" "Nginx failed to start.")"
  fi
  DL59_PULL_NEVER_FILE="$saved_never"
  local tls_mode="${DL29_TLS_MODE:-}" tls_ca_file="${DL29_TLS_CA_FILE:-}"
  if [[ -z "$tls_mode" ]]; then
    dl29_resolve_tls || return 1
    tls_mode="${DL29_TLS_MODE:-auto-ca}"
    tls_ca_file="${DL29_TLS_CA_FILE:-}"
  fi
  local -a curl_tls_args=()
  local fp_cert="$GATEWAY_DIR/ca/ca.crt"
  local ca_fp_cert=""
  GW_CA_FINGERPRINT=""
  if [[ "$tls_mode" == "custom" ]]; then
    fp_cert="$GATEWAY_DIR/tls/server.crt"
    if [[ -n "$tls_ca_file" ]]; then
      local probe_ca="$GATEWAY_DIR/tls/ca.crt"
      [[ -f "$probe_ca" ]] || probe_ca="$tls_ca_file"
      curl_tls_args=(--cacert "$probe_ca")
      ca_fp_cert="$probe_ca"
    fi
  else
    curl_tls_args=(--cacert "$GATEWAY_DIR/ca/ca.crt")
  fi
  for port in $GW_WEB "$GW_GIT" "$GW_S3"; do
    if [[ "$port" == "$GW_WEB" ]]; then path=/api/health
    elif [[ "$port" == "$GW_GIT" ]]; then path=/api/openapi.json
    else path=/_mega_gateway_health
    fi
    if ! dl28_run_stderr_to_log curl --noproxy '*' -fsS --max-time 15 ${curl_tls_args[@]+"${curl_tls_args[@]}"} \
        --resolve "$host:$port:$BIND_IP" "https://$host:$port$path" >/dev/null; then
      dl28_run_all_to_log remove_our_gateway || true
      die "$(ui_text "HTTPS 检查失败，已关闭本项目入口。" "HTTPS verification failed. The gateway for this project was closed.")"
    fi
  done
  if [[ "${SSH_ENABLED:-false}" == true && -n "${GW_SSH:-}" ]]; then
    if ! dl28_run_all_to_log run_py check-tcp-ssh "$BIND_IP" "$GW_SSH"; then
      dl28_run_all_to_log remove_our_gateway || true
      die "$(ui_text "外部 SSH 入口检查失败，已关闭本项目入口。" "External SSH gateway verification failed. The gateway for this project was closed.")"
    fi
  fi
  GW_FINGERPRINT=$(dl28_run_stderr_to_log openssl x509 -in "$fp_cert" -noout -sha256 -fingerprint || true)
  GW_FINGERPRINT=${GW_FINGERPRINT#*=}
  if [[ -n "$ca_fp_cert" ]]; then
    GW_CA_FINGERPRINT=$(dl28_run_stderr_to_log openssl x509 -in "$ca_fp_cert" -noout -sha256 -fingerprint || true)
    GW_CA_FINGERPRINT=${GW_CA_FINGERPRINT#*=}
  fi
  tui_task_end ok "$host · $BIND_IP"
}

ask_deploy_mode() {
  local selected=0
  [[ "${MODE:-}" != storage ]] || selected=1
  setup_menu "$(ui_text "选择部署内容" "Choose what to deploy")" "$selected" \
    "$(ui_text "包含 MegaUI Web 工作区 · Mega2 存储服务 + Web 工作区" "Include MegaUI Web workspace · Mega2 storage + Web UI")" \
    "$(ui_text "仅部署 Mega2 存储服务 · 代码、镜像、LFS 与制品" "Mega2 storage services only · Git, OCI images, LFS and artifacts")"
  if [[ "$MENU_CHOICE" == 1 ]]; then CHOSEN_MODE=megaui; else CHOSEN_MODE=storage; fi
}

url_compose_basename() {
  local url="$1" no_frag no_query after_scheme path base
  URL_BASENAME=""
  valid_http_url "$url" || return 1
  no_frag=${url%%#*}
  no_query=${no_frag%%\?*}
  after_scheme=${no_query#*://}
  case "$after_scheme" in
    */*) path=${after_scheme#*/} ;;
    *) return 1 ;;
  esac
  base=${path##*/}
  case "$base" in
    ""|.*|*[!A-Za-z0-9._-]*) return 1 ;;
    *.[Yy][Mm][Ll]|*.[Yy][Aa][Mm][Ll]) ;;
    *) return 1 ;;
  esac
  URL_BASENAME=$base
}

download_compose_file() {
  local url="$1" dest="$2"
  tui_task_start "$(ui_text "下载 Compose 文件" "Downloading the Compose file")"
  if ! tui_run curl -fsSL --connect-timeout 15 --max-time 60 -o "$dest" "$url"; then
    rm -f "$dest"
    die "$(ui_text "下载 Compose 文件失败：${url}。请检查网络，或设置 MEGA2_COMPOSE_BASE_URL 切换下载源，或直接传入本地 .yml 文件路径。" "Could not download ${url}. Check the network, change MEGA2_COMPOSE_BASE_URL or supply a local .yml file.")"
  fi
  if [[ ! -s "$dest" ]]; then
    rm -f "$dest"
    die "$(ui_text "下载的 Compose 文件为空：${url}" "The downloaded Compose file is empty: ${url}")"
  fi
  tui_task_end ok "${url#*://}"
}

resolve_compose_file() {
  local arg="${1:-}" dir url="" filename="" dest dl_dir=""
  DOWNLOADED_COMPOSE=0
  COMPOSE_SOURCE_URL=""
  FINAL_COMPOSE_FILE=""
  DISPLAY_COMPOSE_FILE=""

  if classify_mode_name "$arg"; then
    official_compose_filename "$HOST_OS" "$CHOSEN_MODE" || die "$(ui_text "无法为 ${HOST_OS}/${CHOSEN_MODE} 匹配官方 Compose 文件。" "No official Compose file matches ${HOST_OS}/${CHOSEN_MODE}.")"
    compose_base_url
    filename=$OFFICIAL_COMPOSE_NAME
    url="${COMPOSE_BASE_URL}/${filename}"
  elif [[ "$arg" == http://* || "$arg" == https://* ]]; then
    if ! url_compose_basename "$arg"; then
      die "$(ui_text "URL 无效，必须是以 .yml 或 .yaml 结尾的合法 http(s) 地址：$arg" "Invalid URL: $arg. Use an HTTP(S) URL ending in .yml or .yaml.")"
    fi
    filename=$URL_BASENAME
    url=$arg
  elif [[ -f "$arg" ]]; then
    case "$arg" in
      *.[Yy][Mm][Ll]|*.[Yy][Aa][Mm][Ll]) ;;
      *) die "$(ui_text "参数必须是以 .yml 或 .yaml 结尾的 Compose 文件。" "Supply a Compose file ending in .yml or .yaml.")" ;;
    esac
    dir=$(CDPATH='' cd "$(dirname "$arg")" && pwd)
    COMPOSE_FILE="${dir}/$(basename "$arg")"
    COMPOSE_DIR=$dir
    FINAL_COMPOSE_FILE=$COMPOSE_FILE
    DISPLAY_COMPOSE_FILE=$COMPOSE_FILE
    return 0
  elif is_official_compose_name "$arg"; then
    compose_base_url
    filename=$arg
    url="${COMPOSE_BASE_URL}/${filename}"
  else
    die "$(ui_text "找不到文件：${arg}（也可不传参数交互下载，或传入 megaui / storage-only / http(s)://...yml）" "File not found: ${arg}. Omit the argument for interactive download, or supply megaui, storage-only or an HTTP(S) Compose URL.")"
  fi

  [[ -n "${TMP_DIR:-}" ]] || die "$(ui_text "临时目录未初始化。" "Temporary directory is not initialized.")"
  dl_dir="${TMP_DIR}/downloaded-compose"
  if [[ -L "$dl_dir" ]]; then
    die "$(ui_text "临时下载目录为符号链接，已拒绝：${dl_dir}" "Refusing symlinked download directory: ${dl_dir}")"
  fi
  (umask 077; mkdir -p "$dl_dir")
  chmod 700 "$dl_dir"
  dest="${dl_dir}/${filename}"
  rm -f "$dest"
  download_compose_file "$url" "$dest"
  DOWNLOADED_COMPOSE=1
  COMPOSE_SOURCE_URL=$url
  COMPOSE_FILE=$dest
  COMPOSE_DIR=$TMP_DIR
  FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
  DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
  return 0
}

# Drop obsolete upgrade jobs from files written by emit(), keeping user settings.
previous_override() {
  awk -v services=",$SERVICES," '
    /^services:$/ { pending = 1; next }
    /^  [A-Za-z0-9_-]+:[[:space:]]*$/ {
      sub(/^  website-next:[[:space:]]*$/, "  megaui-next:")
      name = $1
      sub(/:$/, "", name)
      drop = (name == "mega2-data-migrate" || name == "mega2-snowflake-cutover") &&
             !index(services, "," name ",")
    }
    !drop {
      if (pending && $0 !~ /^[[:space:]]*(#|$)/) { print "services:"; pending = 0 }
      print
    }
    END { if (pending) print "services: {}" }
  ' "$1"
}

load_rendered_config() {
  local parsed dl26_held_read_lock=0 dl26_lock_target="" dl26_rebound="" dl26_lpath="" dl26_pre_base_id="" dl26_post_base_id="" dl26_base_id="" dl26_src_name_rc=0
  PROJECT=""
  EXTRA_COMPOSE_FILE=""
  DL26_CACHED_BASE_COMPOSE_PATH=""
  DL26_CACHED_BASE_COMPOSE_TARGET=""
  DL26_CACHED_BASE_COMPOSE_ID=""
  DL26_CACHED_BASE_COMPOSE_SHA256=""
  DL26_VERIFIED_COMPOSE_FILE=""
  if [[ -n "${COMPOSE_FILE:-}" ]]; then
    if ! dl26_lock_target=$(dl26_resolve_base_compose_target "$COMPOSE_FILE" 2>/dev/null) || [[ -z "$dl26_lock_target" ]]; then
      die "$(ui_text "无法读取 Compose 文件指纹：${COMPOSE_FILE}。未写入文件，也未启动。" "Could not read Compose file identity: ${COMPOSE_FILE}. No files were written.")"
    fi
  fi
  if [[ "${DOWNLOADED_COMPOSE:-0}" != 1 && -n "${COMPOSE_FILE:-}" ]]; then
    if dl26_lpath=$(dl26_compose_base_lock_path "$dl26_lock_target" 2>/dev/null) && [[ -n "$dl26_lpath" ]]; then
      if [[ -L "$dl26_lpath" ]]; then
        die "$(ui_text "Compose 文件锁路径为符号链接，已拒绝：${dl26_lpath}" "Refusing symlinked Compose base lock: ${dl26_lpath}")"
      fi
      if [[ -z "${DL26_COMPOSE_BASE_LOCK_PATH:-}" ]]; then
        if dl26_compose_base_in_state_dir "$dl26_lock_target" \
          && [[ "${DL45_DRY_RUN:-0}" != 1 && "${DRY_RUN:-0}" != 1 && "${PRINT_CONFIG:-0}" != 1 && -d "${STATE_DIR:-}" && -w "${STATE_DIR:-}" ]]; then
          dl26_acquire_compose_base_lock "$dl26_lock_target" shared 1 \
            || die "$(ui_text "共享基础 Compose 文件正被另一个写入进程更新：${COMPOSE_FILE}。未写入文件，也未启动。" "Shared base Compose file is locked by another writer: ${COMPOSE_FILE}. No files were written.")"
          dl26_held_read_lock=1
        elif [[ -f "$dl26_lpath" ]]; then
          dl26_acquire_compose_base_lock "$dl26_lock_target" shared 0 \
            || die "$(ui_text "共享基础 Compose 文件正被另一个写入进程更新：${COMPOSE_FILE}。未写入文件，也未启动。" "Shared base Compose file is locked by another writer: ${COMPOSE_FILE}. No files were written.")"
          dl26_held_read_lock=1
        fi
      fi
    fi
    if ! dl26_rebound=$(dl26_resolve_base_compose_target "$COMPOSE_FILE" 2>/dev/null) || [[ "$dl26_rebound" != "$dl26_lock_target" ]]; then
      [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件在预览读取期间发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未写入文件，也未启动。" "Base Compose file changed during preview: ${COMPOSE_FILE}. Run a fresh preview before applying. No files were written.")"
    fi
  fi
  if [[ -n "${COMPOSE_FILE:-}" ]]; then
    if ! dl26_pre_base_id=$(dl26_file_identity "$dl26_lock_target" 2>/dev/null) || [[ -z "$dl26_pre_base_id" ]]; then
      [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
      die "$(ui_text "无法读取 Compose 文件指纹：${COMPOSE_FILE}。未写入文件，也未启动。" "Could not read Compose file identity: ${COMPOSE_FILE}. No files were written.")"
    fi
    DL26_VERIFIED_COMPOSE_FILE="$dl26_lock_target"
  fi
  if ! dl28_run_stderr_to_log --fallback-stderr docker_compose config --quiet; then
    DL26_VERIFIED_COMPOSE_FILE=""
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    die "$(ui_text "docker compose config 没有通过。未写入文件，也未启动。" "docker compose config failed before startup. No files were written.")"
  fi
  if ! dl28_run_stderr_to_log --fallback-stderr docker_compose --profile upgrade config --format json >"$TMP_DIR/config.json"; then
    DL26_VERIFIED_COMPOSE_FILE=""
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    die "$(ui_text "无法读取 Compose 配置。未写入文件，也未启动。" "Could not read Compose configuration before startup. No files were written.")"
  fi
  if [[ ! -s "$TMP_DIR/config.json" ]]; then
    if ! dl28_run_stderr_to_log --fallback-stderr docker_compose config --format json >"$TMP_DIR/config.json"; then
      DL26_VERIFIED_COMPOSE_FILE=""
      [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
      die "$(ui_text "无法读取 Compose 配置。未写入文件，也未启动。" "Could not read Compose configuration before startup. No files were written.")"
    fi
  fi
  if ! parsed=$(run_py parse-config "$TMP_DIR/config.json"); then
    DL26_VERIFIED_COMPOSE_FILE=""
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    die "$(ui_text "无法解析 Compose 配置。未写入文件，也未启动。" "Could not parse Compose configuration before startup. No files were written.")"
  fi
  {
    IFS= read -r RENDERED_NAME
    IFS= read -r SERVICES
  } <<< "$parsed"
  if [[ -z "$RENDERED_NAME" ]]; then
    DL26_VERIFIED_COMPOSE_FILE=""
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    die "$(ui_text "Compose 配置里没有项目名。未写入文件，也未启动。" "Compose project name is missing. No files were written or services started.")"
  fi
  local all_services=""
  if ! all_services=$(docker_compose --profile '*' config --services 2>>"${TUI_LOG:-/dev/stderr}" | LC_ALL=C sort | paste -sd, -); then
    DL26_VERIFIED_COMPOSE_FILE=""
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    die "$(ui_text "无法读取所有配置的服务清单。" "Could not read the service list for all profiles.")"
  fi
  if [[ "$all_services" =~ ^[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*$ && "$SERVICES" != "$all_services" ]]; then
    DL26_VERIFIED_COMPOSE_FILE=""
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    die "$(ui_text "模板与 upgrade 配置的服务清单不一致。" "Template and upgrade service lists differ.")"
  fi
  source_name_of_file "${dl26_lock_target:-$COMPOSE_FILE}" || dl26_src_name_rc=$?
  DL26_VERIFIED_COMPOSE_FILE=""
  if [[ -n "${COMPOSE_FILE:-}" ]]; then
    if ! dl26_rebound=$(dl26_resolve_base_compose_target "$COMPOSE_FILE" 2>/dev/null) || [[ "$dl26_rebound" != "$dl26_lock_target" ]]; then
      [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
      die "$(ui_text "基础 Compose 文件在预览读取期间发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未写入文件，也未启动。" "Base Compose file changed during preview: ${COMPOSE_FILE}. Run a fresh preview before applying. No files were written.")"
    fi
    if ! dl26_post_base_id=$(dl26_file_identity "$dl26_lock_target" 2>/dev/null) || [[ -z "$dl26_post_base_id" ]]; then
      dl26_post_base_id="UNREADABLE"
    fi
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
    if [[ "$dl26_pre_base_id" != "$dl26_post_base_id" ]]; then
      die "$(ui_text "基础 Compose 文件在预览读取期间发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未写入文件，也未启动。" "Base Compose file changed during preview: ${COMPOSE_FILE}. Run a fresh preview before applying. No files were written.")"
    fi
    dl26_base_id="$dl26_post_base_id"
  else
    [[ "$dl26_held_read_lock" != 1 ]] || dl26_release_compose_base_lock
  fi
  if [[ "$dl26_src_name_rc" != 0 ]]; then
    die "$(ui_text "Compose 文件缺少顶层 name。未写入文件，也未启动。" "The Compose file needs a top-level name. No files were written or services started.")"
  fi
  if [[ "$SOURCE_NAME" != "$RENDERED_NAME" ]]; then
    die "$(ui_text "文件里的 name 是 ${SOURCE_NAME}，Compose 解析出来的项目名是 ${RENDERED_NAME}。" "The file declares ${SOURCE_NAME} but Compose resolved ${RENDERED_NAME}.")"
  fi
  PROJECT=$RENDERED_NAME
  mode_of_csv "$SERVICES"
  if [[ "$MODE" == invalid ]]; then
    die "$(ui_text "服务组合不是 MegaUI，也不是 storage-only：${SERVICES}" "Unrecognized service set for MegaUI or storage-only: ${SERVICES}")"
  fi
  if [[ -n "${COMPOSE_FILE:-}" && -n "$dl26_base_id" ]]; then
    DL26_CACHED_BASE_COMPOSE_PATH="$COMPOSE_FILE"
    DL26_CACHED_BASE_COMPOSE_TARGET="$dl26_lock_target"
    DL26_CACHED_BASE_COMPOSE_ID="$dl26_base_id"
    DL26_CACHED_BASE_COMPOSE_SHA256="${dl26_base_id##*:}"
  fi
}

require_python() {
  if ! command -v python3 >/dev/null 2>&1; then
    fail "$(ui_text "self-test 需要 python3" "The self-test requires Python 3")"
  fi
}

assert_eq() {
  local got="$1" expect="$2" label="$3"
  if [[ "$got" != "$expect" ]]; then
    fail "${label}: got [${got}] expected [${expect}]"
  fi
}

reset_test_builder() {
  DL_PLATFORM=linux
  DL_MODE=storage
  DL_IMAGE_MEGA2=genedna/mega2:latest
  DL_IMAGE_WEB=""
  DL_IMAGE_DBINIT=""
  DL_IMAGE_COLLAB=""
  DL_ADMIN=mega2
  DL_SITE_NAME=""
  DL_GOOGLE_ID=""
  DL_GOOGLE_SECRET=""
  DL_GITHUB_ID=""
  DL_GITHUB_SECRET=""
  DL_EMAIL_PROVIDER="test"
  DL_EMAIL_FROM=""
  DL_SMTP_HOST=""
  DL_SMTP_PORT=""
  DL_SMTP_USER=""
  DL_SMTP_PASS=""
  DL_RESEND_KEY=""
  DL_ADMIN_EMAILS=""
  DL_AI_BASE=""
  DL_AI_KEY=""
  DL_AI_MODEL=""
  DL_PORT_MEGA2=9000
  DL_PORT_WEB=""
  DL_PORT_COLLAB=""
  DL_PORT_POSTGRES=15433
  DL_PORT_REDIS=16380
  DL_PORT_RUSTFS=29000
  DL_VOL_RUSTFS=""
  DL_VOL_POSTGRES=""
  DL_VOL_REDIS=""
  DL_VOL_MEGA2=""
  DL_SSH_ENABLED=false
  DL_PORT_SSH=""
}

gateway_self_test() {
  local root="$1" platform mode file settings json out state cert first_ca second_ca
  local sample_ip=192.0.2.24
  reset_runtime_state
  require_python
  trap cleanup_tmp EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  make_tmp
  for platform in macos-orbstack linux; do
    for mode in storage-only megaui; do
      file="$root/$platform-$mode-compose.yml"
      state="$TMP_DIR/$platform-$mode"
      settings="$TMP_DIR/base.json"; json="$TMP_DIR/nginx.json"; out="$TMP_DIR/merged.json"
      docker compose -f "$file" config --format json >"$settings"
      run_py audit-bindings "$settings"
      docker compose -f "$file" --profile upgrade config --format json >"$settings"
      run_py gateway "$settings" "$json" "$state" "$sample_ip" workspace.mega2.internal 8443 9443 10443 2>"$TMP_DIR/ssl.err" || {
        cat "$TMP_DIR/ssl.err" >&2; fail "TLS gateway: $platform $mode";
      }
      docker compose -f "$file" -f "$json" config --format json >"$out"
      run_py audit-bindings "$out"
      docker compose -f "$file" -f "$json" --profile upgrade config --format json >"$out"
      run_python_stdin "$out" "$mode" "$platform" "$sample_ip" "$state" "$json" <<'PY_GATE'
import json, sys
from pathlib import Path
services = json.load(open(sys.argv[1]))["services"]
private = json.load(open(sys.argv[6]))
keys = {"admin-token"} if sys.argv[2] == "megaui" else {"config.gateway.toml", "mega2-push-token"}
assert set(private["x-mega2-private"]) == keys | {"rustfs-secret"}
for name in ("mega2", "mega2-snowflake-cutover"):
    if name not in services and name == "mega2-snowflake-cutover" and sys.argv[3] != "linux":
        continue
    assert services[name]["user"] == "10001:10001"
    mounts = {v["target"]: v for v in services[name]["volumes"]}
    for target, key in (("/etc/mega2", "mega2-config"), ("/run/secrets", "mega2-secrets")):
        mount = mounts[target]
        assert mount["type"] == "volume" and mount["source"] == key and mount["read_only"]
        assert private["volumes"][key]["external"] and mount["volume"]["nocopy"]
nginx = services["nginx"]
config = Path(nginx["volumes"][0]["source"]).read_text()
assert "ssl_certificate_key" in config and "location = /_mega_gateway_health" in config
assert all("/ca/" not in mount["source"] for mount in nginx["volumes"])
assert services["mega2"]["environment"]["MEGA_HTTP__PUBLIC_BASE_URL"] == "https://workspace.mega2.internal:9443"
if sys.argv[3] == "linux":
    assert "listen " + sys.argv[4] + ":9443 ssl" in config
else:
    assert all(p["host_ip"] == sys.argv[4] for p in nginx["ports"])
if sys.argv[2] == "megaui":
    admin_token = (Path(sys.argv[5]) / "admin-token").read_text().strip()
    assert services["mega2"]["environment"]["MEGA_OAUTH__INTERNAL_ADMIN_TOKEN"].replace("$$", "$") == "${file:/run/secrets/admin-token}"
    assert len(admin_token) >= 32
    assert services["megaui-next"]["environment"]["MEGA2_INTERNAL_ADMIN_BEARER"] == admin_token
    assert services["megaui-next"]["environment"]["MEGA_COLLAB_BROWSER_URL"] == "/collab"
    assert services["megaui-next"]["environment"]["MEGA2_OCI_PUBLIC_URL"] == "https://workspace.mega2.internal:9443"
    assert services["megaui-collab"]["environment"]["MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED"] == "0"
    assert "proxy_set_header Upgrade" in config
else:
    assert services["mega2"]["environment"]["MEGA_GIT__PUSH_AUTH"] == "token"
PY_GATE
      cert="$state/tls/server.crt"
      openssl verify -CAfile "$state/ca/ca.crt" "$cert" >/dev/null
      openssl x509 -in "$cert" -noout -text >"$TMP_DIR/cert.txt"
      grep -F "DNS:workspace.mega2.internal" "$TMP_DIR/cert.txt" >/dev/null
      grep -F "IP Address:$sample_ip" "$TMP_DIR/cert.txt" >/dev/null
      ok "loopback + nginx TLS: $platform $mode"

      reset_test_builder
      DL_PLATFORM=$([ "$platform" = linux ] && echo linux || echo macos)
      DL_MODE=$([ "$mode" = megaui ] && echo megaui || echo storage)
      DL_SSH_ENABLED=true
      DL_PORT_SSH=12222
      local ssh_ov="$TMP_DIR/ssh-ov.yml" eff_ssh="$TMP_DIR/eff-ssh.json" gw_ssh="$TMP_DIR/gw-ssh.json" out_ssh="$TMP_DIR/merged-ssh.json"
      assert_eq "$(run_builder "$settings" "$ssh_ov")" changed "ssh builder: $platform $mode"
      docker compose -f "$file" -f "$ssh_ov" config --format json >"$eff_ssh"
      run_py gateway "$eff_ssh" "$gw_ssh" "$state" "$sample_ip" mega.example.test 8443 9443 10443 2222 2>"$TMP_DIR/ssl.err" || {
        cat "$TMP_DIR/ssl.err" >&2; fail "TLS+SSH gateway: $platform $mode";
      }
      docker compose -f "$file" -f "$ssh_ov" -f "$gw_ssh" config --format json >"$out_ssh"
      run_py audit-bindings "$out_ssh"
      run_python_stdin "$out_ssh" "$mode" "$platform" "$sample_ip" <<'PY_GATE_SSH'
import json, sys
from pathlib import Path
services = json.load(open(sys.argv[1]))["services"]
nginx = services["nginx"]
targets = {m["target"]: m["source"] for m in nginx["volumes"]}
assert "/etc/nginx/conf.d/default.conf" in targets
assert "/etc/nginx/nginx.conf" in targets
nconf = Path(targets["/etc/nginx/nginx.conf"]).read_text()
assert "stream {" in nconf
assert nginx["labels"]["ai.gitmega.ssh-port"] == "2222"
mega_env = services["mega2"]["environment"]
if sys.argv[2] == "megaui":
    assert mega_env["MEGA_GIT__SSH_RECEIVE_PACK"] == "true"
else:
    assert mega_env["MEGA_GIT__SSH_RECEIVE_PACK"] == "false"
if sys.argv[3] == "linux":
    assert f"listen {sys.argv[4]}:2222;" in nconf
    assert "proxy_pass 127.0.0.1:12222;" in nconf
else:
    assert "listen 2222;" in nconf
    assert "proxy_pass mega2:2222;" in nconf
    assert any(p["host_ip"] == sys.argv[4] and str(p["published"]) == "2222" for p in nginx["ports"])
PY_GATE_SSH
      ok "loopback + nginx TLS + SSH stream: $platform $mode"
    done
  done
  first_ca=$(openssl x509 -in "$state/ca/ca.crt" -noout -fingerprint -sha256)
  run_py gateway "$settings" "$json" "$state" "$sample_ip" "" 8443 9443 10443 2>"$TMP_DIR/ssl.err"
  second_ca=$(openssl x509 -in "$state/ca/ca.crt" -noout -fingerprint -sha256)
  assert_eq "$first_ca" "$second_ca" "reuse deployment CA"
  if run_py validate-address "$sample_ip" 'bad.example/path' >/dev/null 2>&1; then fail "invalid DNS"; fi
  # Simulate the Docker CLI to ensure switching modes only deletes our labelled ingress.
  docker() {
    case "$*" in
      "ps -aq --filter label=com.docker.compose.project=gate --filter label=com.docker.compose.service=nginx --filter label=ai.gitmega.deploy-local.gateway=1") echo test-container ;;
      "rm -f test-container") echo removed >>"$TMP_DIR/removed" ;;
      *) return 1 ;;
    esac
  }
  PROJECT=gate remove_our_gateway
  test -s "$TMP_DIR/removed" || fail "old gateway still present"
  ok "IP-only certificate, stable CA, invalid DNS and scoped ingress shutdown"
}

self_test() {
  local root csv has_official=1 strict_engine="${1:-0}"
  reset_runtime_state
  trap cleanup_tmp EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  make_tmp
  require_python
  if [[ "$strict_engine" == 1 ]] && { ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; }; then
    fail "Docker Compose is required by --strict-engine"
  fi
  if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
    root=$(CDPATH='' cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
  else
    root=$PWD
  fi
  if [[ -n "${BASH_SOURCE[0]:-}" && "${BASH_SOURCE[0]}" -ef "$root/deploy-local.sh" ]]; then
    dl_check_build_sync "$root"
  fi
  for file in \
    linux-megaui-compose.yml \
    linux-storage-only-compose.yml \
    macos-orbstack-megaui-compose.yml \
    macos-orbstack-storage-only-compose.yml
  do
    if [[ ! -f "$root/$file" ]]; then
      has_official=0
      break
    fi
  done

  if [[ "$has_official" -eq 1 ]]; then
    platform_of_file "$root/linux-megaui-compose.yml"
    assert_eq "$PLATFORM" linux "linux-megaui platform"
    csv=$(service_csv_of_file "$root/linux-megaui-compose.yml")
    mode_of_csv "$csv"
    assert_eq "$MODE" megaui "linux-megaui mode"
    source_name_of_file "$root/linux-megaui-compose.yml"
    assert_eq "$SOURCE_NAME" mega2-megaui-linux "linux-megaui name"
    cedar_is_off "$root/linux-megaui-compose.yml" || fail "linux-megaui cedar"

    platform_of_file "$root/linux-storage-only-compose.yml"
    assert_eq "$PLATFORM" linux "linux-storage platform"
    assert_eq "$PLATFORM_REASON" host "linux-storage reason"
    csv=$(service_csv_of_file "$root/linux-storage-only-compose.yml")
    mode_of_csv "$csv"
    assert_eq "$MODE" storage "linux-storage mode"
    source_name_of_file "$root/linux-storage-only-compose.yml"
    assert_eq "$SOURCE_NAME" mega2-linux "linux-storage name"
    cedar_is_off "$root/linux-storage-only-compose.yml" || fail "linux-storage cedar"

    platform_of_file "$root/macos-orbstack-megaui-compose.yml"
    assert_eq "$PLATFORM" macos "macos-megaui platform"
    csv=$(service_csv_of_file "$root/macos-orbstack-megaui-compose.yml")
    mode_of_csv "$csv"
    assert_eq "$MODE" megaui "macos-megaui mode"
    source_name_of_file "$root/macos-orbstack-megaui-compose.yml"
    assert_eq "$SOURCE_NAME" mega2-megaui-macos "macos-megaui name"

    platform_of_file "$root/macos-orbstack-storage-only-compose.yml"
    assert_eq "$PLATFORM" macos "macos-storage platform"
    assert_eq "$PLATFORM_REASON" orb "macos-storage reason"
    csv=$(service_csv_of_file "$root/macos-orbstack-storage-only-compose.yml")
    mode_of_csv "$csv"
    assert_eq "$MODE" storage "macos-storage mode"
    source_name_of_file "$root/macos-orbstack-storage-only-compose.yml"
    assert_eq "$SOURCE_NAME" mega2-macos "macos-storage name"
    ok "official compose files"
  elif [[ "$strict_engine" == 1 ]]; then
    fail "four official compose files are required by --strict-engine in ${root}"
  else
    ui_line "skip official compose files (未在 ${root} 找到 4 个官方 Compose 文件)" "skip official compose files (four official files were not found in ${root})"
  fi

  cat >"$TMP_DIR/both.yml" <<'EOF'
name: both
services:
  mega2:
    network_mode: host
    environment:
      A: http://mega2-rustfs.orb.local:9000
EOF
  platform_of_file "$TMP_DIR/both.yml"
  assert_eq "$PLATFORM_REASON" both "both markers"

  cat >"$TMP_DIR/comment.yml" <<'EOF'
# .orb.local and network_mode: host appear only in this comment.
name: comment-linux
services:
  mega2:
    network_mode: host
EOF
  platform_of_file "$TMP_DIR/comment.yml"
  assert_eq "$PLATFORM" linux "comment markers"

  cat >"$TMP_DIR/inline.yml" <<'EOF'
name: inline-mac
services:
  mega2:
    environment:
      A: "http://mega2-rustfs.orb.local:9000" # network_mode: host
EOF
  platform_of_file "$TMP_DIR/inline.yml"
  assert_eq "$PLATFORM" macos "inline comment"

  cat >"$TMP_DIR/neither.yml" <<'EOF'
name: neither
services:
  mega2:
    image: example
EOF
  platform_of_file "$TMP_DIR/neither.yml"
  assert_eq "$PLATFORM_REASON" neither "no markers"
  ok "marker fixtures"

  cat >"$TMP_DIR/cedar-on.yml" <<'EOF'
# MEGA_CEDAR__ENFORCEMENT: "on"
services:
  mega2:
    environment:
      MEGA_CEDAR__ENFORCEMENT: "on"
EOF
  if cedar_is_off "$TMP_DIR/cedar-on.yml"; then
    fail "cedar on should be rejected"
  fi
  assert_eq "$CEDAR_BAD" on "cedar bad value"

  cat >"$TMP_DIR/cedar-comment.yml" <<'EOF'
# MEGA_CEDAR__ENFORCEMENT: "on"
services:
  mega2:
    image: example
EOF
  cedar_is_off "$TMP_DIR/cedar-comment.yml" || fail "commented cedar on should pass"

  cat >"$TMP_DIR/cedar-off.yml" <<'EOF'
services:
  mega2:
    environment:
      MEGA_CEDAR__ENFORCEMENT: "off"
EOF
  cedar_is_off "$TMP_DIR/cedar-off.yml" || fail "cedar off should pass"
  ok "cedar scan"

  valid_port 1024 || fail "1024"
  valid_port 65535 || fail "65535"
  if valid_port 1023; then fail "1023 should fail"; fi
  if valid_port 65536; then fail "65536 should fail"; fi
  if valid_port 080; then fail "leading zero should fail"; fi
  if valid_port ""; then fail "empty port should fail"; fi
  valid_port 25 1 65535 || fail "smtp 25"
  if valid_port 0 1 65535; then fail "smtp 0"; fi
  ok "ports"

  normalize_image mega2 "" || fail "empty image"
  assert_eq "$NORMALIZED_IMAGE" genedna/mega2:latest "default image"
  normalize_image mega2 latest || fail "latest image"
  assert_eq "$NORMALIZED_IMAGE" genedna/mega2:latest "latest tag"
  normalize_image mega2 v1.2.3 || fail "tag image"
  assert_eq "$NORMALIZED_IMAGE" genedna/mega2:v1.2.3 "version tag"
  normalize_image mega2 "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" || fail "digest"
  assert_eq "$NORMALIZED_IMAGE" "genedna/mega2@sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" "digest image"
  normalize_image megaui ghcr.io/example/megaui:1 || fail "full ref"
  assert_eq "$NORMALIZED_IMAGE" ghcr.io/example/megaui:1 "full image"
  if normalize_image mega2 "not a tag"; then fail "space tag should fail"; fi
  classify_shared_choice "" || fail "shared empty"
  assert_eq "$SHARED_KIND" default "shared default"
  classify_shared_choice v1 || fail "shared tag"
  assert_eq "$SHARED_TAG" v1 "shared tag value"
  classify_shared_choice 分别 || fail "shared separate"
  assert_eq "$SHARED_KIND" separate "shared separate kind"
  if classify_shared_choice "a/b"; then fail "shared slash"; fi
  if classify_shared_choice "a@b"; then fail "shared at"; fi
  if classify_shared_choice "sha256:abc"; then fail "shared digest"; fi
  ok "images"

  normalize_admins "mega2" || fail "admin default"
  assert_eq "$ADMIN_LIST" mega2 "admin mega2"
  normalize_admins "alice, bob" || fail "admin spaces"
  assert_eq "$ADMIN_LIST" "alice,bob" "admin normalized"
  if normalize_admins "alice,,bob"; then fail "empty admin item"; fi
  if normalize_admins 'User::"__anonymous__"'; then fail "reserved admin"; fi
  if normalize_admins "__anonymous__"; then fail "bare anonymous"; fi
  if normalize_admins 'a"b'; then fail "quote admin"; fi
  normalize_emails "" || fail "empty emails"
  assert_eq "$EMAIL_LIST" "" "no emails"
  normalize_emails "Admin@Example.com, admin@example.com" && fail "duplicate email"
  normalize_emails "Admin@Example.com" || fail "one email"
  assert_eq "$EMAIL_LIST" "admin@example.com" "lower email"
  if normalize_emails "not-an-email"; then fail "bad email"; fi
  assert_eq "$(run_py normalize-test-user " tester_1 ")" "tester_1" "test user trim"
  if run_py normalize-test-user "fs_123" >/dev/null 2>&1; then fail "fs_ prefix rejected"; fi
  if run_py normalize-test-user "__anonymous__" >/dev/null 2>&1; then fail "anon test user rejected"; fi
  if run_py normalize-test-user "bad user" >/dev/null 2>&1; then fail "space test user rejected"; fi
  assert_eq "$(run_py normalize-test-email "Tester@Mega2.LOCAL")" "tester@mega2.local" "test email lower"
  if run_py normalize-test-email "a@b.com,c@d.com" >/dev/null 2>&1; then fail "multi test email rejected"; fi
  assert_eq "$(run_py normalize-test-password "")" "" "empty password allowed"
  assert_eq "$(run_py normalize-test-password "pass12345")" "pass12345" "valid password"
  if run_py normalize-test-password "short" >/dev/null 2>&1; then fail "short password rejected"; fi
  assert_eq "$(run_py normalize-size "1G")" 1073741824 "oci size 1G"
  assert_eq "$(run_py normalize-size "1 GiB")" 1073741824 "oci size label round-trips"
  assert_eq "$(run_py normalize-size "512m")" 536870912 "oci size 512m"
  assert_eq "$(run_py normalize-size "1.5G")" 1610612736 "oci size 1.5G"
  assert_eq "$(run_py normalize-size "2147483648")" 2147483648 "oci size bytes"
  assert_eq "$(size_label 1610612736)" "1536 MiB" "oci size label"
  for bad in "" "0" "512K" "65G" "1X" "-1G"; do
    if run_py normalize-size "$bad" >/dev/null 2>&1; then fail "oci size $bad rejected"; fi
  done
  local sample_key="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl tester@host"
  assert_eq "$(run_py normalize-ssh-pubkey "$sample_key" "$TMP_DIR")" "$sample_key" "inline ssh pubkey"
  printf '# comment\n%s\n' "$sample_key" >"$TMP_DIR/test_key.pub"
  assert_eq "$(run_py normalize-ssh-pubkey "test_key.pub" "$TMP_DIR")" "$sample_key" "file ssh pubkey"
  if run_py normalize-ssh-pubkey "ssh-unknown AAAA" "$TMP_DIR" >/dev/null 2>&1; then fail "bad ssh key rejected"; fi
  local gen_pw
  gen_pw=$(run_py generate-password)
  [[ ${#gen_pw} -eq 16 ]] || fail "generated password length"
  ok "admins, emails, test account and ssh key parsers"

  cat >"$TMP_DIR/cedar-base.json" <<'EOF'
{
  "users": {
    "User::\"mega2\"": {
      "euid": "User::\"mega2\"",
      "parents": ["UserGroup::\"admin\""]
    }
  },
  "repos": {
    "Repository::\"/\"": {
      "euid": "Repository::\"/\"",
      "is_private": true,
      "admins": "UserGroup::\"admin\"",
      "maintainers": "UserGroup::\"matainer\"",
      "readers": "UserGroup::\"reader\"",
      "parents": []
    }
  },
  "user_groups": {
    "UserGroup::\"admin\"": {
      "euid": "UserGroup::\"admin\"",
      "parents": ["UserGroup::\"matainer\""]
    },
    "UserGroup::\"matainer\"": {
      "euid": "UserGroup::\"matainer\"",
      "parents": ["UserGroup::\"reader\""]
    },
    "UserGroup::\"reader\"": {
      "euid": "UserGroup::\"reader\"",
      "parents": []
    }
  },
  "changelists": {},
  "issues": {}
}
EOF
  assert_eq "$(run_py patch-cedar-project-push "$TMP_DIR/cedar-base.json" "$TMP_DIR/cedar-patched.json" tester)" changed "cedar patch first run"
  run_python_stdin "$TMP_DIR/cedar-patched.json" <<'PY_CEDAR'
import json, sys
doc = json.load(open(sys.argv[1], encoding="utf-8"))
assert 'User::"mega2"' in doc["users"]
assert doc["users"]['User::"tester"']["parents"] == ['UserGroup::"project-maintainers"']
assert 'UserGroup::"admin"' not in doc["users"]['User::"tester"']["parents"]
assert doc["repos"]['Repository::"/project"']["maintainers"] == 'UserGroup::"project-maintainers"'
assert 'UserGroup::"project-maintainers"' in doc["user_groups"]
assert 'UserGroup::"project-readers"' in doc["user_groups"]
PY_CEDAR
  assert_eq "$(run_py patch-cedar-project-push "$TMP_DIR/cedar-patched.json" "$TMP_DIR/cedar-patched2.json" tester)" unchanged "cedar patch idempotent"
  assert_eq "$(run_py patch-cedar-project-push "$TMP_DIR/cedar-patched.json" "$TMP_DIR/cedar-patched2.json" mega2)" unchanged "cedar patch admin already covered"
  ok "cedar /project push patcher"

  start_python_stdin "$TMP_DIR/cedar-base.json" "$TMP_DIR/mock.port" <<'PY_MOCK_SRV'
import http.server, json, os, sys, urllib.parse
cedar_path, port_file = sys.argv[1], sys.argv[2]
state = {
    "users": {},
    "cedar": open(cedar_path, encoding="utf-8").read(),
    "cl_pending": None,
    "tokens": [],
    "ssh_keys": [],
}
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def _read_json(self):
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length > 0 else b""
        return json.loads(raw.decode()) if raw else {}
    def _send(self, status, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or []):
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
    def _check_cookie(self):
        return "__Secure-better-auth.session_token=mock-tok-1" in (self.headers.get("Cookie") or "")
    def do_GET(self):
        if not self._check_cookie():
            return self._send(401, {"req_result": False})
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/v1/blob":
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("path") == ["/.mega_cedar.json"]:
                return self._send(200, {"req_result": True, "data": state["cedar"]})
            return self._send(404, {"req_result": False})
        if parsed.path == "/api/v1/user/token/list":
            return self._send(200, {"req_result": True, "data": state["tokens"]})
        if parsed.path == "/api/v1/user/ssh/list":
            return self._send(200, {"req_result": True, "data": state["ssh_keys"]})
        self._send(404, {"req_result": False})
    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/auth/sign-up/email":
            body = self._read_json()
            if body["email"] in state["users"]:
                return self._send(422, {"code": "USER_ALREADY_EXISTS"})
            state["users"][body["email"]] = body
            return self._send(200, {"user": {"email": body["email"]}}, [("Set-Cookie", "__Secure-better-auth.session_token=mock-tok-1; Path=/; HttpOnly; Secure")])
        if parsed.path == "/api/auth/sign-in/email":
            body = self._read_json()
            u = state["users"].get(body["email"])
            if not u or u["password"] != body["password"]:
                return self._send(401, {"code": "INVALID_EMAIL_OR_PASSWORD"})
            return self._send(200, {"user": {"email": body["email"]}}, [("Set-Cookie", "__Secure-better-auth.session_token=mock-tok-1; Path=/; HttpOnly; Secure")])
        if not self._check_cookie():
            return self._send(401, {"req_result": False})
        if parsed.path == "/api/v1/edit/save":
            body = self._read_json()
            state["cl_pending"] = body["content"]
            return self._send(200, {"req_result": True, "data": {"commit_id": "abc", "new_oid": "def", "path": "/", "cl_link": "CLTEST01"}})
        if parsed.path == "/api/v1/cl/CLTEST01/merge":
            state["cedar"] = state["cl_pending"]
            return self._send(200, {"req_result": True, "data": "ok"})
        if parsed.path == "/api/v1/user/token/generate":
            tok = f"tok-{len(state['tokens']) + 1}"
            state["tokens"].append({"id": len(state["tokens"]) + 1, "token": tok})
            return self._send(200, {"req_result": True, "data": tok})
        if parsed.path == "/api/v1/user/ssh":
            body = self._read_json()
            state["ssh_keys"].append({"id": len(state["ssh_keys"]) + 1, "title": body["title"], "ssh_key": body["ssh_key"], "finger": "SHA256:x", "created_at": 1})
            return self._send(200, {"req_result": True, "data": None})
        self._send(404, {"req_result": False})
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open(port_file + ".tmp", "w") as h:
    h.write(str(srv.server_address[1]))
os.replace(port_file + ".tmp", port_file)
srv.serve_forever()
PY_MOCK_SRV
  TEST_SRV_PID=$LAST_PY_BG_PID
  local mock_wait=0 mock_port=""
  while [[ "$mock_wait" -lt 50 && ! -f "$TMP_DIR/mock.port" ]]; do
    run_python_code 'import time; time.sleep(0.05)'
    mock_wait=$((mock_wait + 1))
  done
  [[ -f "$TMP_DIR/mock.port" ]] || fail "mock provision server failed to start"
  mock_port=$(cat "$TMP_DIR/mock.port")
  local prov_out1 prov_out2
  prov_out1=$(
    DL_WEB_URL="http://127.0.0.1:${mock_port}" \
    DL_MEGA2_URL="http://127.0.0.1:${mock_port}" \
    DL_AUTH_ORIGIN="https://mega.example:8443" \
    DL_TEST_USER="tester" \
    DL_TEST_EMAIL="tester@mega2.local" \
    DL_TEST_PASSWORD="SecretPass123" \
    DL_TEST_SSH_PUBKEY="$sample_key" \
    DL_CRED_FILE="$TMP_DIR/test-account.json" \
    DL_GRANT_CEDAR=1 \
    DL_FRESH_VOLUME=1 \
    run_py provision-test-account
  )
  prov_out2=$(
    DL_WEB_URL="http://127.0.0.1:${mock_port}" \
    DL_MEGA2_URL="http://127.0.0.1:${mock_port}" \
    DL_AUTH_ORIGIN="https://mega.example:8443" \
    DL_TEST_USER="tester" \
    DL_TEST_EMAIL="tester@mega2.local" \
    DL_TEST_PASSWORD="SecretPass123" \
    DL_TEST_SSH_PUBKEY="$sample_key" \
    DL_CRED_FILE="$TMP_DIR/test-account.json" \
    DL_GRANT_CEDAR=1 \
    DL_FRESH_VOLUME=0 \
    run_py provision-test-account
  )
  run_python_stdin "$prov_out1" "$prov_out2" "$TMP_DIR/test-account.json" <<'PY_PROV_CHECK'
import json, sys
p1, p2 = json.loads(sys.argv[1]), json.loads(sys.argv[2])
saved = json.load(open(sys.argv[3], encoding="utf-8"))
assert p1["status"] == "created" and p1["http_token"] == "tok-1" and p1["ssh_key_added"] is True
assert p2["status"] == "existing" and p2["http_token"] == "tok-1" and p2["ssh_key_added"] is True
assert saved["username"] == "tester" and saved["project_path"] == "/project"
PY_PROV_CHECK
  kill "$TEST_SRV_PID" 2>/dev/null || true
  wait "$TEST_SRV_PID" 2>/dev/null || true
  TEST_SRV_PID=""
  ok "test account provisioning flow"

  assert_eq "$(strip_one_pair '"off"')" off "quoted off"
  assert_eq "$(strip_one_pair off)" off "bare off"
  valid_http_url "https://example.test/v1" || fail "https url"
  if valid_http_url "ftp://example.test"; then fail "ftp url"; fi
  ok "small parsers"

  cat >"$TMP_DIR/linux.json" <<'EOF'
{
  "name": "mega2-linux",
  "services": {
    "mega2": {
      "image": "genedna/mega2:latest",
      "network_mode": "host",
      "command": ["service", "http", "--host", "127.0.0.1", "-p", "9000"],
      "environment": {
        "MEGA2_PUBLIC_BASE_URL": "http://127.0.0.1:9000",
        "MEGA_DATABASE__DB_URL": "postgres://mega2:mega2_local_password@127.0.0.1:15433/mega2",
        "MEGA_REDIS__URL": "redis://127.0.0.1:16380",
        "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://127.0.0.1:29000"
      },
      "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:9000/api/openapi.json"], "interval": "3s"}
    },
    "postgres": {"image": "postgres:18", "ports": [{"host_ip": "127.0.0.1", "target": 5432, "published": "15433", "protocol": "tcp"}]},
    "redis": {"image": "redis:8", "ports": [{"host_ip": "127.0.0.1", "target": 6379, "published": "16380", "protocol": "tcp"}]},
    "rustfs": {"image": "rustfs/rustfs:1", "ports": [{"host_ip": "127.0.0.1", "target": 9000, "published": "29000", "protocol": "tcp"}]}
  }
}
EOF
  reset_test_builder
  result=$(run_builder "$TMP_DIR/linux.json" "$TMP_DIR/none.yml")
  assert_eq "$result" unchanged "default storage override"
  if [[ -e "$TMP_DIR/none.yml" ]]; then
    fail "unchanged override should not create a file"
  fi

  reset_test_builder
  DL_PORT_RUSTFS=29001
  DL_PORT_MEGA2=9001
  DL_IMAGE_MEGA2=genedna/mega2:test
  DL_ADMIN="alice,bob"
  result=$(run_builder "$TMP_DIR/linux.json" "$TMP_DIR/linux-override.yml")
  assert_eq "$result" changed "linux override"
  grep -F -e 'ports: !override' >/dev/null "$TMP_DIR/linux-override.yml" || fail "missing !override"
  grep -F -e '127.0.0.1:29001:9000' >/dev/null "$TMP_DIR/linux-override.yml" || fail "rustfs port"
  grep -F -e 'http://127.0.0.1:29001' >/dev/null "$TMP_DIR/linux-override.yml" || fail "rustfs url"
  grep -F -e '"-p", "9001"' >/dev/null "$TMP_DIR/linux-override.yml" || fail "mega2 command"
  grep -F -e 'http://127.0.0.1:9001/api/openapi.json' >/dev/null "$TMP_DIR/linux-override.yml" || fail "mega2 health"
  grep -F -e 'MEGA_MONOREPO__ADMIN: "alice,bob"' >/dev/null "$TMP_DIR/linux-override.yml" || fail "admin env"
  grep -F -e 'image: "genedna/mega2:test"' >/dev/null "$TMP_DIR/linux-override.yml" || fail "custom image"
  grep -F -e 'pull_policy: always' >/dev/null "$TMP_DIR/linux-override.yml" || fail "pull policy"
  if grep -F -e '15433' >/dev/null "$TMP_DIR/linux-override.yml"; then
    fail "unchanged postgres port leaked into the override"
  fi
  ok "linux override snippet"

  cat >"$TMP_DIR/macos.json" <<'EOF'
{
  "name": "mega2-megaui-macos",
  "services": {
    "mega2": {
      "image": "genedna/mega2:latest",
      "command": ["service", "http", "--host", "0.0.0.0", "-p", "8000"],
      "environment": {
        "MEGA2_PUBLIC_BASE_URL": "http://mega2:8000",
        "MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://megaui-next:7001"
      },
      "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"]},
      "ports": [{"host_ip": "127.0.0.1", "target": 8000, "published": "9000", "protocol": "tcp"}]
    },
    "megaui-next": {
      "image": "genedna/megaui:latest",
      "environment": {
        "APP_BASE_URL": "http://127.0.0.1:7001",
        "BETTER_AUTH_URL": "http://127.0.0.1:7001",
        "BETTER_AUTH_TRUSTED_ORIGINS": "http://localhost:7001,http://127.0.0.1:7001",
        "PORT": "7001",
        "NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL": "ws://127.0.0.1:7002",
        "MEGA_COLLAB_INTERNAL_URL": "http://megaui-collab:7002"
      },
      "ports": [{"host_ip": "127.0.0.1", "target": 7001, "published": "7001", "protocol": "tcp"}]
    },
    "megaui-collab": {
      "image": "genedna/megaui-collab:latest",
      "environment": {"MEGA_COLLAB_PORT": "7002"},
      "healthcheck": {"test": ["CMD", "wget", "-qO-", "http://127.0.0.1:7002/health"]},
      "ports": [{"host_ip": "127.0.0.1", "target": 7002, "published": "7002", "protocol": "tcp"}]
    },
    "website-db-init": {"image": "genedna/megaui-db-init:latest"}
  }
}
EOF
  reset_test_builder
  DL_PLATFORM=macos
  DL_MODE=megaui
  DL_IMAGE_WEB=genedna/megaui:latest
  DL_IMAGE_DBINIT=genedna/megaui-db-init:latest
  DL_IMAGE_COLLAB=genedna/megaui-collab:latest
  DL_PORT_MEGA2=9100
  DL_PORT_WEB=7101
  DL_PORT_COLLAB=7102
  DL_PORT_POSTGRES=""
  DL_PORT_REDIS=""
  DL_PORT_RUSTFS=""
  DL_SITE_NAME="Acme Mono"
  DL_GOOGLE_ID=gid
  DL_GOOGLE_SECRET='sek"ret'
  result=$(run_builder "$TMP_DIR/macos.json" "$TMP_DIR/macos-override.yml")
  assert_eq "$result" changed "macos override"
  grep -F -e 'MEGA_SITE_NAME: "Acme Mono"' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos site name"
  grep -F -e 'MEGA_WORKSPACE_NAME: "Acme Mono"' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos workspace name"
  grep -F -e '127.0.0.1:9100:8000' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos mega2 publish"
  grep -F -e '127.0.0.1:7101:7001' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos web publish"
  grep -F -e '127.0.0.1:7102:7002' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos collab publish"
  grep -F -e 'http://127.0.0.1:7101' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos app url"
  grep -F -e 'http://localhost:7101,http://127.0.0.1:7101' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos origins"
  grep -F -e 'ws://127.0.0.1:7102' >/dev/null "$TMP_DIR/macos-override.yml" || fail "macos collab url"
  grep -F -e 'sek\"ret' >/dev/null "$TMP_DIR/macos-override.yml" || fail "secret quoting"
  if grep -E -e '^    command:' >/dev/null "$TMP_DIR/macos-override.yml"; then
    fail "macos override changed the container command"
  fi
  if grep -F -e 'PORT:' >/dev/null "$TMP_DIR/macos-override.yml"; then
    fail "macos override changed the container listen PORT"
  fi
  if grep -F -e 'MEGA_COLLAB_PORT:' >/dev/null "$TMP_DIR/macos-override.yml"; then
    fail "macos override changed the collab listen port"
  fi
  if grep -F -e 'mega2:8000' >/dev/null "$TMP_DIR/macos-override.yml"; then
    fail "macos internal mega2 URL should stay out of the override"
  fi
  if grep -F -e 'megaui-collab:7102' >/dev/null "$TMP_DIR/macos-override.yml"; then
    fail "macos internal collab URL was rewritten"
  fi
  ok "macos override snippet"

  cat >"$TMP_DIR/linux-web.json" <<'EOF'
{
  "name": "mega2-megaui-linux",
  "services": {
    "mega2": {
      "network_mode": "host",
      "environment": {"MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://127.0.0.1:7001"}
    },
    "megaui-next": {
      "network_mode": "host",
      "environment": {
        "APP_BASE_URL": "http://127.0.0.1:7001",
        "PORT": "7001",
        "MEGA_COLLAB_INTERNAL_URL": "http://127.0.0.1:7002",
        "NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL": "ws://127.0.0.1:7002"
      },
      "healthcheck": {"test": ["CMD-SHELL", "fetch http://127.0.0.1:7001/api/health"]}
    },
    "megaui-collab": {
      "network_mode": "host",
      "environment": {"MEGA_COLLAB_PORT": "7002"},
      "healthcheck": {"test": ["CMD", "wget", "-qO-", "http://127.0.0.1:7002/health"]}
    }
  }
}
EOF
  reset_test_builder
  DL_PLATFORM=linux
  DL_MODE=megaui
  DL_PORT_MEGA2=9000
  DL_PORT_WEB=7101
  DL_PORT_COLLAB=7102
  DL_PORT_POSTGRES=""
  DL_PORT_REDIS=""
  DL_PORT_RUSTFS=""
  result=$(run_builder "$TMP_DIR/linux-web.json" "$TMP_DIR/linux-web-override.yml")
  assert_eq "$result" changed "linux web override"
  grep -F -e 'PORT: "7101"' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux web listen port"
  grep -F -e 'http://127.0.0.1:7101' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux web url"
  grep -F -e 'fetch http://127.0.0.1:7101/api/health' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux web health"
  grep -F -e 'MEGA_COLLAB_PORT: "7102"' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux collab listen"
  grep -F -e 'http://127.0.0.1:7102' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux collab internal"
  grep -F -e 'ws://127.0.0.1:7102' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux collab public"
  grep -F -e 'http://127.0.0.1:7102/health' >/dev/null "$TMP_DIR/linux-web-override.yml" || fail "linux collab health"
  ok "linux web override snippet"

  official_compose_filename macos megaui || fail "macos megaui name"
  assert_eq "$OFFICIAL_COMPOSE_NAME" macos-orbstack-megaui-compose.yml "macos megaui filename"
  official_compose_filename macos storage || fail "macos storage name"
  assert_eq "$OFFICIAL_COMPOSE_NAME" macos-orbstack-storage-only-compose.yml "macos storage filename"
  official_compose_filename linux megaui || fail "linux megaui name"
  assert_eq "$OFFICIAL_COMPOSE_NAME" linux-megaui-compose.yml "linux megaui filename"
  official_compose_filename linux storage || fail "linux storage name"
  assert_eq "$OFFICIAL_COMPOSE_NAME" linux-storage-only-compose.yml "linux storage filename"
  if official_compose_filename freebsd megaui; then fail "invalid os filename"; fi

  is_official_compose_name macos-orbstack-megaui-compose.yml || fail "official macos megaui"
  is_official_compose_name linux-storage-only-compose.yml || fail "official linux storage"
  if is_official_compose_name custom.yml; then fail "non-official name"; fi

  classify_mode_name megaui || fail "mode megaui"
  assert_eq "$CHOSEN_MODE" megaui "mode megaui value"
  classify_mode_name storage-only || fail "mode storage-only"
  assert_eq "$CHOSEN_MODE" storage "mode storage-only value"
  classify_mode_name storage || fail "mode storage"
  assert_eq "$CHOSEN_MODE" storage "mode storage value"
  if classify_mode_name other; then fail "invalid mode"; fi

  url_compose_basename "https://raw.githubusercontent.com/gitmono-dev/mega2/main/macos-orbstack-megaui-compose.yml" || fail "raw url basename"
  assert_eq "$URL_BASENAME" macos-orbstack-megaui-compose.yml "raw url basename value"
  url_compose_basename "https://example.test/dir/custom.yaml?token=1#top" || fail "query yaml basename"
  assert_eq "$URL_BASENAME" custom.yaml "query yaml basename value"
  if url_compose_basename "https://example.test"; then fail "url without path"; fi
  if url_compose_basename "https://example.test/"; then fail "url trailing slash"; fi
  if url_compose_basename "https://example.test/.secret.yml"; then fail "dotfile url"; fi
  if url_compose_basename "https://example.test/file.txt"; then fail "non-yaml url"; fi
  if url_compose_basename "ftp://example.test/file.yml"; then fail "ftp compose url"; fi

  (
    HOME="/tmp/mega2-home-test/"
    MEGA2_DEPLOY_DIR=""
    resolve_state_dir
    assert_eq "$STATE_DIR" "/tmp/mega2-home-test/.mega2" "default state dir"
    MEGA2_DEPLOY_DIR="/tmp/custom-mega2///"
    resolve_state_dir
    assert_eq "$STATE_DIR" "/tmp/custom-mega2" "custom state dir"
    MEGA2_COMPOSE_REF="v1.2.3"
    MEGA2_COMPOSE_BASE_URL=""
    compose_base_url
    assert_eq "$COMPOSE_BASE_URL" "https://raw.githubusercontent.com/gitmono-dev/mega2/v1.2.3" "ref base url"
    MEGA2_COMPOSE_BASE_URL="https://mirror.example.test/mega2///"
    compose_base_url
    assert_eq "$COMPOSE_BASE_URL" "https://mirror.example.test/mega2" "override base url"
  ) || fail "state dir / base url helpers"
  ok "download and state-dir helpers"

  if command -v curl >/dev/null 2>&1; then
    mkdir -p "$TMP_DIR/www" "$TMP_DIR/fake-home" "$TMP_DIR/empty-cwd"
    cat >"$TMP_DIR/www/macos-orbstack-megaui-compose.yml" <<'EOF'
name: mega2-megaui-macos
services:
  mega2:
    environment:
      A: http://mega2-rustfs.orb.local:9000
EOF
    cat >"$TMP_DIR/www/linux-storage-only-compose.yml" <<'EOF'
name: mega2-linux
services:
  mega2:
    network_mode: host
EOF
    cat >"$TMP_DIR/www/custom-remote.yaml" <<'EOF'
name: mega2-custom
services:
  mega2:
    network_mode: host
EOF
    cat >"$TMP_DIR/local-only.yml" <<'EOF'
name: mega2-local
services:
  mega2:
    network_mode: host
EOF
    start_python_stdin "$TMP_DIR/www" "$TMP_DIR/http.port" <<'PY'
import functools, http.server, os, sys
directory, port_file = sys.argv[1], sys.argv[2]
class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass
handler = functools.partial(QuietHandler, directory=directory)
httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
with open(port_file + ".tmp", "w", encoding="utf-8") as handle:
    handle.write(str(httpd.server_address[1]))
os.replace(port_file + ".tmp", port_file)
httpd.serve_forever()
PY
    TEST_SRV_PID=$LAST_PY_BG_PID
    local wait_i=0 srv_port=""
    while [[ "$wait_i" -lt 50 && ! -f "$TMP_DIR/http.port" ]]; do
      run_python_code 'import time; time.sleep(0.05)'
      wait_i=$((wait_i + 1))
    done
    [[ -f "$TMP_DIR/http.port" ]] || fail "local test http server failed to start"
    srv_port=$(cat "$TMP_DIR/http.port")
    (
      HOME="$TMP_DIR/fake-home"
      MEGA2_DEPLOY_DIR=""
      MEGA2_COMPOSE_BASE_URL="http://127.0.0.1:${srv_port}"
      resolve_state_dir
      assert_eq "$STATE_DIR" "$TMP_DIR/fake-home/.mega2" "download test state dir"

      HOST_OS=macos
      resolve_compose_file "megaui" 2>/dev/null
      assert_eq "$DOWNLOADED_COMPOSE" 1 "mode megaui downloaded flag"
      assert_eq "$FINAL_COMPOSE_FILE" "$TMP_DIR/fake-home/.mega2/macos-orbstack-megaui-compose.yml" "mode megaui final path"
      assert_eq "$COMPOSE_SOURCE_URL" "http://127.0.0.1:${srv_port}/macos-orbstack-megaui-compose.yml" "mode megaui source url"
      grep -F -e 'mega2-megaui-macos' >/dev/null "$COMPOSE_FILE" || fail "mode megaui downloaded content"
      if [[ -e "$FINAL_COMPOSE_FILE" ]]; then fail "downloaded file must stay in TMP_DIR before confirmation"; fi

      HOST_OS=linux
      resolve_compose_file "storage-only" 2>/dev/null
      assert_eq "$DOWNLOADED_COMPOSE" 1 "mode storage downloaded flag"
      assert_eq "$FINAL_COMPOSE_FILE" "$TMP_DIR/fake-home/.mega2/linux-storage-only-compose.yml" "mode storage final path"

      resolve_compose_file "http://127.0.0.1:${srv_port}/custom-remote.yaml?v=1" 2>/dev/null
      assert_eq "$DOWNLOADED_COMPOSE" 1 "explicit url downloaded flag"
      assert_eq "$FINAL_COMPOSE_FILE" "$TMP_DIR/fake-home/.mega2/custom-remote.yaml" "explicit url final path"
      grep -F -e 'mega2-custom' >/dev/null "$COMPOSE_FILE" || fail "explicit url content"

      cd "$TMP_DIR/empty-cwd"
      resolve_compose_file "linux-storage-only-compose.yml" 2>/dev/null
      assert_eq "$DOWNLOADED_COMPOSE" 1 "missing official filename downloaded"
      assert_eq "$FINAL_COMPOSE_FILE" "$TMP_DIR/fake-home/.mega2/linux-storage-only-compose.yml" "missing official filename final path"

      resolve_compose_file "$TMP_DIR/local-only.yml" 2>/dev/null
      assert_eq "$DOWNLOADED_COMPOSE" 0 "existing local file not downloaded"
      assert_eq "$COMPOSE_FILE" "$TMP_DIR/local-only.yml" "existing local file path"

      if (resolve_compose_file "http://127.0.0.1:${srv_port}/missing.yml" >/dev/null 2>&1); then
        fail "404 download should fail"
      fi
    ) || fail "resolve_compose_file download tests"
    kill "$TEST_SRV_PID" 2>/dev/null || true
    wait "$TEST_SRV_PID" 2>/dev/null || true
    TEST_SRV_PID=""
    ok "compose download resolution"
  elif [[ "$strict_engine" == 1 ]]; then
    fail "curl is required by --strict-engine"
  else
    ui_line "skip compose download resolution (curl 不在 PATH)" "skip compose download resolution (curl is not on PATH)"
  fi

  dl_ensure_modules
  python3 -I -B - "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" <<'PY_DL83'
import json, socket, subprocess, sys
cg = sys.argv[1]
sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(("127.0.0.1", 0))
sock.listen(1)
occ_port = sock.getsockname()[1]
tmp_web = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
tmp_web.bind(("127.0.0.1", 0))
web_port = tmp_web.getsockname()[1]
tmp_collab = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
tmp_collab.bind(("127.0.0.1", 0))
collab_port = tmp_collab.getsockname()[1]
tmp_web.close()
tmp_collab.close()
try:
    blk = subprocess.run(
        [
            sys.executable, "-I", "-B", cg,
            "probe-ports", "--platform", "macos", "--mode", "storage-only", "--scope", "local",
            "--set", f"ports.mega2_http={occ_port}",
        ],
        capture_output=True, text=True,
    )
    assert blk.returncode == 2, blk
    err_doc = json.loads(blk.stderr)
    assert err_doc["error"]["code"] == "PORT_IN_USE", err_doc
    assert err_doc["error"]["key"] == "ports.mega2_http", err_doc

    av = subprocess.run(
        [
            sys.executable, "-I", "-B", cg,
            "probe-ports", "--platform", "macos", "--mode", "megaui", "--scope", "local",
            "--auto-avoid", "--apply-avoidance",
            "--set", f"ports.mega2_http={occ_port}",
            "--set", f"ports.web={web_port}",
            "--set", f"ports.collab={collab_port}",
            "--set", "megaui.app_url=https://manual.example.test",
        ],
        capture_output=True, text=True,
    )
    assert av.returncode == 0, av.stderr
    av_doc = json.loads(av.stdout)
    new_port = av_doc["suggestions"]["ports.mega2_http"]
    assert new_port != occ_port and 1024 <= new_port <= 65535
    assert av_doc["recomputed_urls"]["mega2.public_url"]["new"] == f"http://127.0.0.1:{new_port}"
    assert av_doc["state"]["values"]["megaui.app_url"] == "https://manual.example.test"

    ex = subprocess.run(
        [
            sys.executable, "-I", "-B", cg,
            "probe-ports", "--platform", "macos", "--mode", "storage-only", "--scope", "local",
            "--set", f"ports.mega2_http={occ_port}",
            "--exempt-binding", f"127.0.0.1:{occ_port}",
        ],
        capture_output=True, text=True,
    )
    assert ex.returncode == 0, ex.stderr
    assert json.loads(ex.stdout)["exempt"][0]["port"] == occ_port
finally:
    sock.close()
PY_DL83
  ok "dl83 port conflict probe"

  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && { [[ "$strict_engine" != 1 ]] || docker info >/dev/null 2>&1; }; then
    if [[ "$has_official" -eq 1 ]]; then
      for file in \
        linux-megaui-compose.yml \
        linux-storage-only-compose.yml \
        macos-orbstack-megaui-compose.yml \
        macos-orbstack-storage-only-compose.yml
      do
        csv=$(service_csv_of_file "$root/$file")
        rendered=$(COMPOSE_PROFILES= docker compose -f "$root/$file" config --services | LC_ALL=C sort | paste -sd, -)
        assert_eq "$rendered" "$(service_csv_of_file "$root/$file" default)" "$file default services"
        rendered=$(COMPOSE_PROFILES= docker compose -f "$root/$file" --profile upgrade config --services | LC_ALL=C sort | paste -sd, -)
        assert_eq "$rendered" "$csv" "$file upgrade services"
      done
      ok "rendered services match"
      (
        COMPOSE_FILE="$root/macos-orbstack-megaui-compose.yml"
        COMPOSE_DIR="$root"
        unset PROJECT
        load_rendered_config
        assert_eq "$PROJECT" mega2-megaui-macos "load_rendered_config project"
        assert_eq "$MODE" megaui "load_rendered_config mode"
      ) || fail "load_rendered_config"
      ok "load_rendered_config"
    fi
    cat >"$TMP_DIR/base.yml" <<'EOF'
name: deploy-local-selftest
services:
  demo:
    image: busybox:1.36
    ports:
      - "127.0.0.1:23456:80"
EOF
    cat >"$TMP_DIR/base-override.yml" <<'EOF'
services:
  demo:
    ports: !override
      - "127.0.0.1:23457:80"
EOF
    if ! docker compose -f "$TMP_DIR/base.yml" -f "$TMP_DIR/base-override.yml" config --format json >"$TMP_DIR/merged.json"; then
      fail "compose rejected ports !override"
    fi
    run_python_stdin "$TMP_DIR/merged.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
ports = cfg["services"]["demo"]["ports"]
if len(ports) != 1 or str(ports[0].get("published")) != "23457":
    sys.exit("!override did not replace the published port")
PY
    cat >"$TMP_DIR/stack.yml" <<'EOF'
name: deploy-local-selftest
services:
  mega2:
    image: busybox:1.36
    network_mode: host
    command: ["service", "http", "--host", "127.0.0.1", "-p", "9000"]
    environment:
      MEGA2_PUBLIC_BASE_URL: http://127.0.0.1:9000
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:9000/api/openapi.json"]
      interval: 3s
      timeout: 5s
      retries: 40
      start_period: 20s
  megaui-next:
    image: busybox:1.36
    environment:
      EMAIL_PROVIDER: test
  postgres:
    image: busybox:1.36
    ports:
      - "127.0.0.1:15433:5432"
  redis:
    image: busybox:1.36
  rustfs:
    image: busybox:1.36
    ports:
      - "127.0.0.1:29000:9000"
EOF
    if ! docker compose -f "$TMP_DIR/stack.yml" -f "$TMP_DIR/linux-override.yml" config --format json >"$TMP_DIR/stack.json"; then
      fail "compose rejected the generated linux override"
    fi
    run_python_stdin "$TMP_DIR/stack.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
mega = cfg["services"]["mega2"]
if mega.get("image") != "genedna/mega2:test":
    sys.exit("merged image mismatch")
if mega.get("command")[-1] != "9001":
    sys.exit("merged listen port mismatch")
test = "".join(mega["healthcheck"]["test"])
if "127.0.0.1:9001" not in test:
    sys.exit("merged healthcheck mismatch")
if mega["healthcheck"].get("interval") not in ("3s", 3000000000):
    sys.exit("healthcheck interval was dropped")
ports = cfg["services"]["rustfs"]["ports"]
if len(ports) != 1 or str(ports[0].get("published")) != "29001":
    sys.exit("merged rustfs port mismatch")
env = mega.get("environment") or {}
if env.get("MEGA_MONOREPO__ADMIN") != "alice,bob":
    sys.exit("merged admin mismatch")
if env.get("MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL") != "http://127.0.0.1:29001":
    sys.exit("merged rustfs url mismatch")
PY
    cat >"$TMP_DIR/secret-base.yml" <<'EOF'
name: deploy-local-selftest
services:
  mega2:
    image: busybox:1.36
    ports:
      - "127.0.0.1:9000:8000"
  megaui-next:
    image: busybox:1.36
    ports:
      - "127.0.0.1:7001:7001"
  megaui-collab:
    image: busybox:1.36
    ports:
      - "127.0.0.1:7002:7002"
EOF
    if ! docker compose -f "$TMP_DIR/secret-base.yml" -f "$TMP_DIR/macos-override.yml" config --format json >"$TMP_DIR/secret.json"; then
      fail "compose rejected the generated macos override"
    fi
    SECRET_EXPECT='sek"ret' run_python_stdin "$TMP_DIR/secret.json" <<'PY'
import json, os, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
env = cfg["services"]["megaui-next"].get("environment") or {}
if env.get("GOOGLE_CLIENT_SECRET") != os.environ["SECRET_EXPECT"]:
    sys.exit("secret round-trip mismatch")
mega_ports = cfg["services"]["mega2"]["ports"]
if len(mega_ports) != 1 or str(mega_ports[0].get("published")) != "9100":
    sys.exit("macos publish port was not replaced")
if str(mega_ports[0].get("target")) != "8000":
    sys.exit("macos container port changed")
PY
    ok "compose config merge"

    assert_eq "$(run_py normalize-volume-dir "" /work)" "" "empty volume dir"
    assert_eq "$(run_py normalize-volume-dir "default" /work)" "" "default volume dir"
    assert_eq "$(run_py normalize-volume-dir "默认" /work)" "" "zh default volume dir"
    assert_eq "$(run_py normalize-volume-dir "-" /work)" "" "dash volume dir"
    assert_eq "$(run_py normalize-volume-dir "data/rustfs//" /tmp/base)" "/tmp/base/data/rustfs" "relative volume dir"
    assert_eq "$(HOME=/tmp/h run_py normalize-volume-dir "~/pg" /work)" "/tmp/h/pg" "tilde volume dir"
    if run_py normalize-volume-dir "/" /work >/dev/null 2>&1; then fail "root dir must fail"; fi
    if run_py normalize-volume-dir $'/tmp/bad\npath' /work >/dev/null 2>&1; then fail "control char dir must fail"; fi
    touch "$TMP_DIR/not-a-dir"
    if run_py normalize-volume-dir "$TMP_DIR/not-a-dir" /work >/dev/null 2>&1; then fail "file path must fail"; fi
    ok "normalize-volume-dir"

    cat >"$TMP_DIR/vol-base.yml" <<'EOF'
name: deploy-local-voltest
services:
  postgres:
    image: busybox:1.36
    volumes:
      - mega2-postgres:/var/lib/postgresql
  redis:
    image: busybox:1.36
    volumes:
      - mega2-redis:/data
  rustfs:
    image: busybox:1.36
    volumes:
      - mega2-rustfs:/data
  mega2:
    image: busybox:1.36
    volumes:
      - mega2-data:/var/lib/mega2
      - type: bind
        source: ./extra.conf
        target: /etc/mega2/extra.conf
        read_only: true
volumes:
  mega2-postgres:
  mega2-redis:
  mega2-rustfs:
  mega2-data:
EOF
    touch "$TMP_DIR/extra.conf"
    docker compose -f "$TMP_DIR/vol-base.yml" config --format json >"$TMP_DIR/vol-base.json"
    reset_test_builder
    DL_VOL_RUSTFS="$TMP_DIR/v-rustfs"
    DL_VOL_POSTGRES="$TMP_DIR/v-rustfs"
    if run_builder "$TMP_DIR/vol-base.json" "$TMP_DIR/vol-dup.yml" >/dev/null 2>&1; then
      fail "duplicate volume dir must fail"
    fi
    reset_test_builder
    DL_VOL_RUSTFS="$TMP_DIR/v-rustfs"
    DL_VOL_POSTGRES="$TMP_DIR/v-pg"
    DL_VOL_REDIS="$TMP_DIR/v-redis"
    DL_VOL_MEGA2="$TMP_DIR/v-mega2"
    result=$(run_builder "$TMP_DIR/vol-base.json" "$TMP_DIR/vol-override.yml")
    assert_eq "$result" changed "volume override changed"
    docker compose -f "$TMP_DIR/vol-base.yml" -f "$TMP_DIR/vol-override.yml" config --format json >"$TMP_DIR/vol-merged.json"
    run_python_stdin "$TMP_DIR/vol-merged.json" "$TMP_DIR" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
tmp = sys.argv[2]
expect = {
    "rustfs": [("/data", tmp + "/v-rustfs")],
    "postgres": [("/var/lib/postgresql", tmp + "/v-pg")],
    "redis": [("/data", tmp + "/v-redis")],
    "mega2": [("/var/lib/mega2", tmp + "/v-mega2"), ("/etc/mega2/extra.conf", tmp + "/extra.conf")],
}
for svc, pairs in expect.items():
    vols = cfg["services"][svc]["volumes"]
    got = [(v["target"], v["source"]) for v in vols if v["type"] == "bind"]
    assert got == pairs, (svc, got, pairs)
PY
    run_py choices "$TMP_DIR/vol-merged.json" storage >"$TMP_DIR/vol-choices"
    local c_key c_val c_rustfs="" c_pg="" c_redis="" c_mega2=""
    while IFS= read -r -d '' c_key && IFS= read -r -d '' c_val; do
      case "$c_key" in
        VOL_DIR_RUSTFS) c_rustfs=$c_val ;;
        VOL_DIR_POSTGRES) c_pg=$c_val ;;
        VOL_DIR_REDIS) c_redis=$c_val ;;
        VOL_DIR_MEGA2) c_mega2=$c_val ;;
      esac
    done <"$TMP_DIR/vol-choices"
    assert_eq "$c_rustfs" "$TMP_DIR/v-rustfs" "choices rustfs dir"
    assert_eq "$c_pg" "$TMP_DIR/v-pg" "choices pg dir"
    assert_eq "$c_redis" "$TMP_DIR/v-redis" "choices redis dir"
    assert_eq "$c_mega2" "$TMP_DIR/v-mega2" "choices mega2 dir"
    ok "volume directory override"

    reset_test_builder
    DL_PLATFORM=linux
    DL_MODE=megaui
    DL_PORT_MEGA2=9001
    DL_PORT_WEB=7001
    DL_PORT_COLLAB=7002
    DL_SSH_ENABLED=true
    DL_PORT_SSH=2223
    assert_eq "$(run_builder "$TMP_DIR/linux.json" "$TMP_DIR/linux-ssh.yml")" changed "linux megaui ssh override"
    docker compose -f "$TMP_DIR/stack.yml" -f "$TMP_DIR/linux-ssh.yml" config --format json >"$TMP_DIR/linux-ssh-merged.json"
    run_py audit-bindings "$TMP_DIR/linux-ssh-merged.json"
    run_python_stdin "$TMP_DIR/linux-ssh-merged.json" <<'PY_LINUX_SSH'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
mega = cfg["services"]["mega2"]
assert mega["command"] == ["service", "multi", "http", "ssh", "--host", "127.0.0.1", "-p", "9001", "--ssh-port", "2223"], mega["command"]
env = mega["environment"]
assert env["MEGA_GIT__SSH_RECEIVE_PACK"] == "true"
assert env["MEGA_LFS__SSH__HTTP_URL"] == "http://127.0.0.1:9001"
PY_LINUX_SSH

    reset_test_builder
    DL_PLATFORM=macos
    DL_MODE=megaui
    DL_PORT_MEGA2=9100
    DL_PORT_WEB=7001
    DL_PORT_COLLAB=7002
    DL_SSH_ENABLED=true
    DL_PORT_SSH=2223
    assert_eq "$(run_builder "$TMP_DIR/macos.json" "$TMP_DIR/macos-ssh.yml")" changed "macos megaui ssh override"
    docker compose -f "$TMP_DIR/secret-base.yml" -f "$TMP_DIR/macos-ssh.yml" config --format json >"$TMP_DIR/macos-ssh-merged.json"
    run_py audit-bindings "$TMP_DIR/macos-ssh-merged.json"
    run_python_stdin "$TMP_DIR/macos-ssh-merged.json" <<'PY_MACOS_SSH'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
mega = cfg["services"]["mega2"]
assert mega["command"] == ["service", "multi", "http", "ssh", "--host", "0.0.0.0", "-p", "8000", "--ssh-port", "2222"], mega["command"]
ports = {(str(p["published"]), str(p["target"])) for p in mega["ports"]}
assert ports == {("9100", "8000"), ("2223", "2222")}, ports
assert mega["environment"]["MEGA_GIT__SSH_RECEIVE_PACK"] == "true"
assert mega["environment"]["MEGA_LFS__SSH__HTTP_URL"] == "http://127.0.0.1:9100"
PY_MACOS_SSH

    reset_test_builder
    DL_PLATFORM=linux
    DL_MODE=storage
    DL_SSH_ENABLED=true
    DL_PORT_SSH=2224
    assert_eq "$(run_builder "$TMP_DIR/linux.json" "$TMP_DIR/storage-ssh.yml")" changed "linux storage ssh override"
    docker compose -f "$TMP_DIR/stack.yml" -f "$TMP_DIR/storage-ssh.yml" config --format json >"$TMP_DIR/storage-ssh-merged.json"
    run_python_stdin "$TMP_DIR/storage-ssh-merged.json" <<'PY_STORAGE_SSH'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
mega = cfg["services"]["mega2"]
assert mega["environment"]["MEGA_GIT__SSH_RECEIVE_PACK"] == "false"
assert mega["command"][-2:] == ["--ssh-port", "2224"]
PY_STORAGE_SSH
    ok "ssh service multi override"

    (
      dl06_st_root="$TMP_DIR/dl06-st-state"
      dl06_st_auth="${dl06_st_root}/secrets/dl06st"
      mkdir -p "$TMP_DIR/dl06-in" || exit 1
      dl06_tpl="$root/linux-storage-only-compose.yml"
      if [[ ! -f "$dl06_tpl" ]]; then
        cat >"$TMP_DIR/dl06-in/synth.yml" <<'EOF'
name: mega2-linux
services:
  mega2:
    image: genedna/mega2:latest
    volumes:
      - mega2-data:/var/lib/mega2
volumes:
  mega2-data: {}
EOF
        dl06_tpl="$TMP_DIR/dl06-in/synth.yml"
      fi
      docker compose -f "$dl06_tpl" config --format json >"$TMP_DIR/dl06-in/base.json" || exit 1
      dl06_run_compose_gen labels-override "$TMP_DIR/dl06-in/base.json" "dl06st" "$dl06_st_auth" "$TMP_DIR/dl06-in/labels.yml" || exit 1
      dl06_dollar_auth="${dl06_st_root}/dir-\$LITERAL/secrets/dl06st"
      dl06_run_compose_gen labels-override "$TMP_DIR/dl06-in/base.json" "dl06st" "$dl06_dollar_auth" "$TMP_DIR/dl06-in/dollar-labels.yml" || exit 1
      docker compose -f "$dl06_tpl" -f "$TMP_DIR/dl06-in/dollar-labels.yml" config --format json >"$TMP_DIR/dl06-in/final.json" || exit 1
      dl06_run_compose_gen verify-final "$TMP_DIR/dl06-in/final.json" "dl06st" "$dl06_dollar_auth" || exit 1
      cat >"$TMP_DIR/dl06-in/forbidden.yml" <<'EOF'
services:
  mega2:
    labels:
      com.mega2.deployment_id: "forbidden-old"
EOF
      docker compose -f "$dl06_tpl" -f "$TMP_DIR/dl06-in/forbidden.yml" config --format json >"$TMP_DIR/dl06-in/forbidden.json" || exit 1
      if dl06_run_compose_gen labels-override "$TMP_DIR/dl06-in/forbidden.json" "dl06st" "$dl06_st_auth" "$TMP_DIR/dl06-in/bad.yml" 2>/dev/null; then
        fail "labels-override must reject forbidden input label"
      fi
      if dl06_run_compose_gen verify-final "$TMP_DIR/dl06-in/forbidden.json" "dl06st" "$dl06_st_auth" 2>/dev/null; then
        fail "verify-final must reject forbidden rendered label"
      fi
    ) || fail "dl06 real compose scope labels check"
    ok "dl06 real compose scope labels"

    if [[ -f "$root/macos-orbstack-storage-only-compose.yml" && -f "$root/macos-orbstack-megaui-compose.yml" ]]; then
      (
        dl43_root="$TMP_DIR/dl43-st"
        mkdir -p "$dl43_root/dir" || exit 1
        for dl43_tpl_name in "macos-orbstack-storage-only-compose.yml" "macos-orbstack-megaui-compose.yml"; do
          dl43_tpl="$root/$dl43_tpl_name"
          docker compose -f "$dl43_tpl" config --format json >"$dl43_root/${dl43_tpl_name}.base.json" || exit 1
          for dl43_proj in "mega2" "dl43a" "dl43b"; do
            dl43_auth="$dl43_root/secrets/${dl43_proj}"
            dl43_lbl="$dl43_root/${dl43_tpl_name}.${dl43_proj}.yml"
            dl43_fin="$dl43_root/${dl43_tpl_name}.${dl43_proj}.final.json"
            dl06_run_compose_gen labels-override "$dl43_root/${dl43_tpl_name}.base.json" "$dl43_proj" "$dl43_auth" "$dl43_lbl" --platform macos || exit 1
            docker compose -f "$dl43_tpl" -f "$dl43_lbl" config --format json >"$dl43_fin" || exit 1
            dl06_run_compose_gen verify-final "$dl43_fin" "$dl43_proj" "$dl43_auth" --platform macos --source "$dl43_root/${dl43_tpl_name}.base.json" || exit 1
          done
        done

        # Adopted legacy default preserves mega2-rustfs & http://mega2-rustfs.orb.local:9000.
        dl43_leg_auth="$dl43_root/secrets/mega2-megaui-macos"
        dl43_leg_lbl="$dl43_root/legacy.yml"
        dl43_leg_fin="$dl43_root/legacy.final.json"
        dl06_run_compose_gen labels-override "$dl43_root/macos-orbstack-megaui-compose.yml.base.json" "mega2-megaui-macos" "$dl43_leg_auth" "$dl43_leg_lbl" --platform macos --orb-project mega2 || exit 1
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_leg_lbl" config --format json >"$dl43_leg_fin" || exit 1
        dl06_run_compose_gen verify-final "$dl43_leg_fin" "mega2-megaui-macos" "$dl43_leg_auth" --platform macos --orb-project mega2 --source "$dl43_root/macos-orbstack-megaui-compose.yml.base.json" || exit 1

        # Trailing dot + https://:39100 host-port remap + non-S3 AI_BASE_URL preservation + !reset null & foreign host rejection on real MegaUI merge.
        cat >"$dl43_root/extra.yml" <<'EOF'
services:
  rustfs:
    ports: !override
      - "127.0.0.1:39100:9000"
  mega2:
    environment:
      AI_BASE_URL: "http://mega2-rustfs.orb.local:8100/v1"
      MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: "https://mega2-rustfs.orb.local.:39100"
  megaui-next:
    environment:
      S3_PUBLIC_URL: "http://mega2-rustfs.orb.local.:9000/mega2"
EOF
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_root/extra.yml" config --format json >"$dl43_root/extra.base.json" || exit 1
        dl06_run_compose_gen labels-override "$dl43_root/extra.base.json" "dl43a" "$dl43_root/secrets/dl43a" "$dl43_root/extra.ov.yml" --platform macos || exit 1
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_root/extra.yml" -f "$dl43_root/extra.ov.yml" config --format json >"$dl43_root/extra.final.json" || exit 1
        dl06_run_compose_gen verify-final "$dl43_root/extra.final.json" "dl43a" "$dl43_root/secrets/dl43a" --platform macos --source "$dl43_root/extra.base.json" || exit 1
        run_python_code 'import json,sys; d=json.load(open(sys.argv[1])); e2=d["services"]["mega2"]["environment"]; ew=d["services"]["megaui-next"]["environment"]; sys.exit(0 if e2["AI_BASE_URL"]=="http://mega2-rustfs.orb.local:8100/v1" and e2["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"]=="http://dl43a-rustfs.orb.local:9000" and ew["S3_PUBLIC_URL"]=="http://dl43a-rustfs.orb.local:9000/mega2" else 1)' "$dl43_root/extra.final.json" || exit 1

        # Custom container_name my-rustfs with trailing dot canonicalizes cleanly on default mega2.
        cat >"$dl43_root/custom.yml" <<'EOF'
services:
  rustfs:
    container_name: my-rustfs
  mega2:
    environment:
      MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: "http://my-rustfs.orb.local.:9000"
  megaui-next:
    environment:
      S3_PUBLIC_URL: "http://my-rustfs.orb.local.:9000/mega2"
EOF
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_root/custom.yml" config --format json >"$dl43_root/custom.base.json" || exit 1
        dl06_run_compose_gen labels-override "$dl43_root/custom.base.json" "mega2" "$dl43_root/secrets/mega2" "$dl43_root/custom.ov.yml" --platform macos || exit 1
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_root/custom.yml" -f "$dl43_root/custom.ov.yml" config --format json >"$dl43_root/custom.final.json" || exit 1
        dl06_run_compose_gen verify-final "$dl43_root/custom.final.json" "mega2" "$dl43_root/secrets/mega2" --platform macos --source "$dl43_root/custom.base.json" || exit 1

        # Reject post-render foreign host tampering even on default/isolated merges.
        # Unchanged shared absolute hostname (trailing dot) passes; foreign addition into omitted field and rustfs deletion fail with --source.
        cat >"$dl43_root/shared-dot.yml" <<'EOF'
services:
  mega2:
    environment:
      MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL: "http://shared-rustfs.orb.local.:9000"
EOF
        docker compose -f "$root/macos-orbstack-storage-only-compose.yml" -f "$dl43_root/shared-dot.yml" config --format json >"$dl43_root/shared-dot.base.json" || exit 1
        dl06_run_compose_gen labels-override "$dl43_root/shared-dot.base.json" "dl43a" "$dl43_root/secrets/dl43a" "$dl43_root/shared-dot.ov.yml" --platform macos || exit 1
        docker compose -f "$root/macos-orbstack-storage-only-compose.yml" -f "$dl43_root/shared-dot.yml" -f "$dl43_root/shared-dot.ov.yml" config --format json >"$dl43_root/shared-dot.final.json" || exit 1
        dl06_run_compose_gen verify-final "$dl43_root/shared-dot.final.json" "dl43a" "$dl43_root/secrets/dl43a" --platform macos --source "$dl43_root/shared-dot.base.json" || exit 1

        cat >"$dl43_root/add-foreign.yml" <<'EOF'
services:
  mega2:
    environment:
      MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: "http://dl43b-rustfs.orb.local:9000"
EOF
        docker compose -f "$root/macos-orbstack-storage-only-compose.yml" -f "$dl43_root/macos-orbstack-storage-only-compose.yml.dl43a.yml" -f "$dl43_root/add-foreign.yml" config --format json >"$dl43_root/add-foreign.final.json" || exit 1
        if dl06_run_compose_gen verify-final "$dl43_root/add-foreign.final.json" "dl43a" "$dl43_root/secrets/dl43a" --platform macos --source "$dl43_root/macos-orbstack-storage-only-compose.yml.base.json" 2>/dev/null; then
          exit 1
        fi

        cat >"$dl43_root/tamper.yml" <<'EOF'
services:
  mega2:
    environment:
      MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: "http://dl43b-rustfs.orb.local:9000"
EOF
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_root/macos-orbstack-megaui-compose.yml.dl43a.yml" -f "$dl43_root/tamper.yml" config --format json >"$dl43_root/tamper.final.json" || exit 1
        if dl06_run_compose_gen verify-final "$dl43_root/tamper.final.json" "dl43a" "$dl43_root/secrets/dl43a" --platform macos --source "$dl43_root/macos-orbstack-megaui-compose.yml.base.json" 2>/dev/null; then
          exit 1
        fi

        cat >"$dl43_root/reset-null.yml" <<'EOF'
services:
  rustfs:
    container_name: !reset null
  mega2:
    environment:
      MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL: "https://git.example.test:10443"
  megaui-next:
    environment:
      S3_PUBLIC_URL: "https://git.example.test:10443/mega2"
EOF
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl43_root/macos-orbstack-megaui-compose.yml.dl43a.yml" -f "$dl43_root/reset-null.yml" config --format json >"$dl43_root/reset-null.final.json" || exit 1
        if dl06_run_compose_gen verify-final "$dl43_root/reset-null.final.json" "dl43a" "$dl43_root/secrets/dl43a" --platform macos 2>/dev/null; then
          exit 1
        fi

        # Unnamed rustfs source with empty mega2.environment + !reset null rejected by verify-final --source.
        python3 -I -B - "$dl43_root/macos-orbstack-storage-only-compose.yml.base.json" "$dl43_root/unnamed-sto.base.json" "$dl43_root/unnamed-sto.final.json" <<'PY' || exit 1
import copy, json, sys
src = json.loads(open(sys.argv[1], encoding="utf-8").read())
src["services"]["mega2"]["environment"] = {}
src["services"]["rustfs"].pop("container_name", None)
open(sys.argv[2], "w", encoding="utf-8").write(json.dumps(src))
fin = copy.deepcopy(src)
for col in ("services", "networks", "volumes"):
    for body in (fin.get(col) or {}).values():
        body.setdefault("labels", {}).update({
            "com.mega2.project": "dl43a",
            "com.mega2.authority_root": "/tmp/dl43a",
        })
open(sys.argv[3], "w", encoding="utf-8").write(json.dumps(fin))
PY
        if dl06_run_compose_gen verify-final "$dl43_root/unnamed-sto.final.json" "dl43a" "/tmp/dl43a" --platform macos --source "$dl43_root/unnamed-sto.base.json" 2>/dev/null; then
          exit 1
        fi
      ) || fail "dl43 macos orb isolation check"
      ok "dl43 macos orb isolation"

      (
        dl25_root="$TMP_DIR/dl25-matrix"
        mkdir -p "$dl25_root" || exit 1
        docker compose -f "$root/linux-megaui-compose.yml" config --format json >"$dl25_root/lin.base.json" || exit 1
        lin_res=$(dl06_run_compose_gen ports-override "$dl25_root/lin.base.json" "$dl25_root/lin.ov.yml" \
          --platform linux --mode megaui \
          --set ports.postgres=25433 --set ports.redis=26380 \
          --set ports.rustfs_api=39000 --set ports.rustfs_console=39001) || exit 1
        assert_eq "$lin_res" "changed" "dl25 linux override changed"
        grep -q 'ports: !override' "$dl25_root/lin.ov.yml" || exit 1
        docker compose -f "$root/linux-megaui-compose.yml" -f "$dl25_root/lin.ov.yml" config --format json >"$dl25_root/lin.final.json" || exit 1
        python3 -I -B - "$dl25_root/lin.final.json" <<'PY' || exit 1
import json, sys
svcs = json.load(open(sys.argv[1], encoding="utf-8"))["services"]
assert svcs["postgres"]["ports"] == [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 5432, "published": "25433", "protocol": "tcp"}]
assert svcs["redis"]["ports"] == [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 6379, "published": "26380", "protocol": "tcp"}]
assert svcs["rustfs"]["ports"] == [
    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 9000, "published": "39000", "protocol": "tcp"},
    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 9001, "published": "39001", "protocol": "tcp"},
]
PY

        docker compose -f "$root/macos-orbstack-megaui-compose.yml" config --format json >"$dl25_root/mac.base.json" || exit 1
        mac_res=$(dl06_run_compose_gen ports-override "$dl25_root/mac.base.json" "$dl25_root/mac.ov.yml" \
          --platform macos --mode megaui --ssh-enabled true \
          --set ports.mega2_http=19000 --set ports.mega2_ssh=12222 \
          --set ports.web=17001 --set ports.collab=17002) || exit 1
        assert_eq "$mac_res" "changed" "dl25 macos override changed"
        grep -q 'ports: !override' "$dl25_root/mac.ov.yml" || exit 1
        docker compose -f "$root/macos-orbstack-megaui-compose.yml" -f "$dl25_root/mac.ov.yml" config --format json >"$dl25_root/mac.final.json" || exit 1
        python3 -I -B - "$dl25_root/mac.final.json" <<'PY' || exit 1
import json, sys
svcs = json.load(open(sys.argv[1], encoding="utf-8"))["services"]
assert svcs["mega2"]["ports"] == [
    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 8000, "published": "19000", "protocol": "tcp"},
    {"mode": "ingress", "host_ip": "127.0.0.1", "target": 2222, "published": "12222", "protocol": "tcp"},
]
assert svcs["megaui-next"]["ports"] == [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 7001, "published": "17001", "protocol": "tcp"}]
assert svcs["megaui-collab"]["ports"] == [{"mode": "ingress", "host_ip": "127.0.0.1", "target": 7002, "published": "17002", "protocol": "tcp"}]
PY
        if dl06_run_compose_gen validate-ports --quiet --platform linux --mode megaui --set ports.postgres=25433 --set ports.redis=25433 2>/dev/null; then
          exit 1
        fi
        dl06_run_compose_gen validate-ports --quiet --platform linux --mode storage-only --set ports.mega2_http=7001 --set ports.web=7001 || exit 1
      ) || fail "dl25 ports override matrix check"
      ok "dl25 ports override matrix"
    elif [[ "$strict_engine" == 1 ]]; then
      fail "dl43 macos orb isolation requires macOS root templates"
    else
      ui_line "未检出 macOS Compose 模板，未执行 dl43 macos orb isolation" "macOS Compose templates absent; dl43 macos orb isolation not run"
    fi

    if [[ "$(uname -s)" == Darwin ]] && docker info >/dev/null 2>&1; then
      if docker image inspect redis:8.10.1-alpine3.23 >/dev/null 2>&1; then
        (
          PLATFORM=macos
          RECREATE=0
          DEPLOY_PULL_POLICY=never
          for dl06_probe_proj in "dl06selftest" "p01234567890123456789012345678901234567890123456789012345678901"; do
            PROJECT="$dl06_probe_proj"
            DL06_LAST_PROBE_NAME=""
            dl06_orb_dns_probe || exit 1
            [[ -n "${DL06_LAST_PROBE_NAME:-}" ]] || fail "dl06 orb probe did not record container name"
            leftover=$(docker ps -aq --filter "name=^/${DL06_LAST_PROBE_NAME}$")
            [[ -z "$leftover" ]] || fail "dl06 orb probe left container behind: $leftover"
          done
        ) || fail "dl06 live macos orb dns probe"
        ok "dl06 live macos orb dns probe"
      elif [[ "$strict_engine" == 1 ]]; then
        fail "dl06 live macos orb dns probe requires cached image redis:8.10.1-alpine3.23"
      else
        ui_line "未缓存 redis:8.10.1-alpine3.23，未执行 dl06 live macos orb dns probe" "redis:8.10.1-alpine3.23 not cached; dl06 live macos orb dns probe not run"
      fi
    fi
  elif [[ "$strict_engine" == 1 ]]; then
    fail "Docker Compose is required by --strict-engine"
  else
    ui_line "skip compose-override (docker compose 不在 PATH)" "skip compose-override (docker compose is not on PATH)"
  fi
  ok "self-test passed"
}

prepare_deployment() {
  local dl26_prep_pre_id=""
  rm -f "$TMP_DIR/previous.json"
  PORT_MEGA2=""; PORT_WEB=""; PORT_COLLAB=""
  PORT_POSTGRES=""; PORT_REDIS=""; PORT_RUSTFS=""
  resolve_compose_file "${1:-}"
  tui_task_start "$(ui_text "读取 Compose 配置" "Reading the Compose configuration")"
  if [[ -n "${COMPOSE_FILE:-}" ]]; then
    if ! dl26_prep_pre_id=$(dl26_base_compose_identity "$COMPOSE_FILE" 2>/dev/null) || [[ -z "$dl26_prep_pre_id" ]]; then
      die "$(ui_text "无法读取 Compose 文件指纹：${COMPOSE_FILE}。未写入文件，也未启动。" "Could not read Compose file identity: ${COMPOSE_FILE}. No files were written.")"
    fi
  fi
  platform_of_file "$COMPOSE_FILE"
  if [[ "$PLATFORM" == invalid && "$PLATFORM_REASON" == both ]]; then
    die "$(ui_text "这个 Compose 文件同时包含 .orb.local 和 network_mode: host，无法判断是 macOS 还是 Linux。注释里的字样已经忽略。" "The Compose file specifies both .orb.local and host networking, so the target platform is ambiguous.")"
  fi
  if [[ "$PLATFORM" == invalid ]]; then
    die "$(ui_text "这个 Compose 文件既没有 .orb.local，也没有 network_mode: host，无法判断目标系统。注释里的字样已经忽略。" "The Compose file specifies neither .orb.local nor host networking, so the target platform is unknown.")"
  fi
  if [[ "$PLATFORM" != "$HOST_OS" ]]; then
    if [[ "$HOST_OS" == macos ]]; then
      die "$(ui_text "这台机器是 macOS，但这个 Compose 文件是 Linux 栈（network_mode: host）。" "This Linux host-network Compose file cannot run on macOS.")"
    fi
    die "$(ui_text "这台机器是 Linux，但这个 Compose 文件是 macOS OrbStack 栈（.orb.local）。" "This macOS OrbStack Compose file cannot run on Linux.")"
  fi
  dl08_cedar_install_guard --base-only "$COMPOSE_FILE"
  load_rendered_config
  if [[ -n "${COMPOSE_FILE:-}" && "$dl26_prep_pre_id" != "${DL26_CACHED_BASE_COMPOSE_ID:-}" ]]; then
    die "$(ui_text "基础 Compose 文件在预览读取期间发生变化：${COMPOSE_FILE}，请重新运行以刷新预览后再应用。未写入文件，也未启动。" "Base Compose file changed during preview: ${COMPOSE_FILE}. Run a fresh preview before applying. No files were written.")"
  fi
  COMPOSE_YAML_NAME=$PROJECT
  local dl06_scope_rc=0
  if dl06_resolve_scope 2>"$TMP_DIR/dl06-scope-res.err"; then :; else
    dl06_scope_rc=$?
    cat "$TMP_DIR/dl06-scope-res.err" >&2
    dl06_die_code "$dl06_scope_rc" \
      "无法解析部署目录或逻辑项目名。" \
      "Could not resolve the deployment directory or logical project name."
  fi
  if dl06_adopt_legacy_default_project 2>"$TMP_DIR/dl06-adopt.err"; then :; else
    dl06_scope_rc=$?
    cat "$TMP_DIR/dl06-adopt.err" >&2
    if [[ "${DL06_ADOPT_ERR_CODE:-}" == "STACK_MODE_MISMATCH" ]]; then
      dl06_die_code "$dl06_scope_rc" \
        "项目 ${PROJECT}（或默认命名空间）已用于另一种部署形态（与当前 ${MODE} 冲突）；请在 ${DEPLOY_DIR}/deploy-state.json 中指定不同的 deployment.project_name，或改用匹配形态（若更换 MEGA2_DEPLOY_DIR，仍需同时指定不同的 deployment.project_name）。" \
        "Project ${PROJECT} (or default namespaces) already holds a different stack type (conflicts with ${MODE}); set a distinct deployment.project_name in ${DEPLOY_DIR}/deploy-state.json or select the matching mode (a separate MEGA2_DEPLOY_DIR also requires a distinct deployment.project_name)."
    elif [[ "${DL06_ADOPT_ERR_CODE:-}" == "ORB_CONTAINER_CHECK_FAILED" ]]; then
      dl06_die_code "$dl06_scope_rc" \
        "无法列举 Docker 容器以确认既有 macOS OrbStack 容器占用状态；已中止部署，未改动数据或卷。" \
        "Could not list Docker containers to verify existing macOS OrbStack container ownership; aborted without modifying data or volumes."
    fi
    dl06_die_code "$dl06_scope_rc" \
      "无法在不产生歧义的情况下自动确定默认项目（在 ${COMPOSE_YAML_NAME} 与 ${PROJECT} 中检测到既有或未识别形态的状态）；请在 ${DEPLOY_DIR}/deploy-state.json 中显式指定 deployment.project_name。" \
      "Cannot unambiguously auto-select a default project (found conflicting or unrecognized state across ${COMPOSE_YAML_NAME} and ${PROJECT}); set deployment.project_name explicitly in ${DEPLOY_DIR}/deploy-state.json."
  fi

  GATEWAY_DIR="$AUTHORITY_ROOT"
  OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"
  ACTIVE_GATEWAY=""
  ACCESS=local
  BIND_IP=""
  DOMAIN=workspace.mega2.internal
  GW_WEB=""

  GOOGLE_ID=""
  GOOGLE_SECRET=""
  GITHUB_ID=""
  GITHUB_SECRET=""
  EMAIL_PROVIDER=""
  EMAIL_FROM=""
  SMTP_HOST=""
  SMTP_PORT=""
  SMTP_USER=""
  SMTP_PASS=""
  RESEND_KEY=""
  ADMIN_EMAILS=""
  AI_BASE=""
  AI_KEY=""
  AI_MODEL=""
  ADMIN_LIST=""
  SITE_NAME=""
  IMAGE_WEB=""
  IMAGE_DBINIT=""
  IMAGE_COLLAB=""
  VOL_DIR_RUSTFS=""
  VOL_DIR_POSTGRES=""
  VOL_DIR_REDIS=""
  VOL_DIR_MEGA2=""
  local env_feishu_enabled="${MEGA2_FEISHU_ENABLED:-${DL28_AMBIENT_FEISHU_ENABLED:-}}"
  FEISHU_ENABLED=0
  DL28_FEISHU_OVERRIDE=""
  DL28_SAVED_FEISHU_APP_ID=""
  DL28_SAVED_FEISHU_APP_SECRET=""
  DL28_SAVED_FEISHU_OTP_KEY=""
  TEST_ACCOUNT_ENABLED=false
  TEST_USER="tester"
  TEST_EMAIL="tester@mega2.local"
  TEST_PASSWORD=""
  TEST_SSH_PUBKEY=""
  SSH_ENABLED=false
  SSH_PORT=2222
  PREFERRED_SSH=2222
  PORT_SSH=""
  GW_SSH=""
  SAVED_SSH_ACTIVE=0
  SAVED_SSH_PORT=""
  OCI_MAX_UPLOAD=1073741824

  inspect_existing_project
  IMAGE_MEGA2=genedna/mega2:latest
  DL26_WIZARD_IMAGE_MEGA2_EDITED=0
  DL26_WIZARD_IMAGE_WEB_EDITED=0
  DL26_WIZARD_IMAGE_DBINIT_EDITED=0
  DL26_WIZARD_IMAGE_COLLAB_EDITED=0
  DL26_WIZARD_IMAGE_NGINX_EDITED=0
  DL26_WIZARD_PULL_EDITED=0
  DL44_WIZARD_OCI_ENABLED_EDITED=0
  DL44_WIZARD_OCI_MAX_UPLOAD_EDITED=0
  DL44_WIZARD_ARTIFACTS_ENABLED_EDITED=0
  DL44_ACCESS_SELECTED=0
  DL44_OCI_MAX_UPLOAD_FROM_ENV=0
  DL28_WIZARD_SITE_NAME_EDITED=0
  DL28_WIZARD_EMAIL_EDITED=0
  DL28_WIZARD_ADMIN_EMAILS_EDITED=0
  DL28_WIZARD_GOOGLE_EDITED=0
  DL28_WIZARD_GITHUB_EDITED=0
  DL28_WIZARD_AI_EDITED=0
  DL28_WIZARD_SEEDED_SITE_NAME=""
  DL28_WIZARD_SEEDED_EMAIL_PROVIDER=""
  DL28_WIZARD_SEEDED_EMAIL_FROM=""
  DL28_WIZARD_SEEDED_ADMIN_EMAILS=""
  DL28_WIZARD_SEEDED_SMTP_HOST=""
  DL28_WIZARD_SEEDED_SMTP_PORT=""
  DL28_WIZARD_SEEDED_SMTP_USER=""
  DL28_WIZARD_SEEDED_SMTP_PASS=""
  DL28_WIZARD_SEEDED_RESEND_KEY=""
  DL28_WIZARD_SEEDED_GOOGLE_ID=""
  DL28_WIZARD_SEEDED_GOOGLE_SECRET=""
  DL28_WIZARD_SEEDED_GITHUB_ID=""
  DL28_WIZARD_SEEDED_GITHUB_SECRET=""
  DL28_WIZARD_SEEDED_AI_BASE=""
  DL28_WIZARD_SEEDED_AI_KEY=""
  DL28_WIZARD_SEEDED_AI_MODEL=""
  DL28_SAVED_SITE_NAME=""
  DL28_SAVED_EMAIL_PROVIDER=""
  DL28_SAVED_EMAIL_FROM=""
  DL28_SAVED_ADMIN_EMAILS=""
  DL28_SAVED_SMTP_HOST=""
  DL28_SAVED_SMTP_PORT=""
  DL28_SAVED_SMTP_USER=""
  DL28_SAVED_SMTP_PASS=""
  DL28_SAVED_RESEND_KEY=""
  DL28_SAVED_GOOGLE_ID=""
  DL28_SAVED_GOOGLE_SECRET=""
  DL28_SAVED_GITHUB_ID=""
  DL28_SAVED_GITHUB_SECRET=""
  DL28_SAVED_AI_BASE=""
  DL28_SAVED_AI_KEY=""
  DL28_SAVED_AI_MODEL=""
  DL28_SAVED_FEISHU_APP_ID=""
  DL28_SAVED_FEISHU_APP_SECRET=""
  DL28_SAVED_FEISHU_OTP_KEY=""
  DL44_WIZARD_SEEDED_OCI_ENABLED=""
  DL44_WIZARD_SEEDED_ARTIFACTS_ENABLED=""
  DL44_WIZARD_SEEDED_OCI_MAX_UPLOAD=""
  DL26_WIZARD_SEEDED_IMAGE_MEGA2=""
  DL26_WIZARD_SEEDED_IMAGE_WEB=""
  DL26_WIZARD_SEEDED_IMAGE_DBINIT=""
  DL26_WIZARD_SEEDED_IMAGE_COLLAB=""
  DL26_WIZARD_SEEDED_GATEWAY_IMAGE=""
  DL26_WIZARD_SEEDED_PULL=""
  DL26_WIZARD_IMAGE_TAG=""
  DL26_WIZARD_IMAGE_TAG_ACTIVE=0
  DL26_WIZARD_SEEDED_DIGEST_SERVICES=""
  DL26_RESOLVED_IMAGE_MEGA2=""
  DL26_RESOLVED_IMAGE_WEB=""
  DL26_RESOLVED_IMAGE_DBINIT=""
  DL26_RESOLVED_IMAGE_COLLAB=""
  DL26_RESOLVED_GATEWAY_IMAGE=""
  DL26_RESOLVED_IMAGE_TAG=""
  DL26_RESOLVED_TAG_OVERRIDDEN=0
  DL26_RESOLVED_DIGEST_STRIPPED=0
  DL26_RESOLVED_DIGEST_SERVICES=""
  if [[ "$MODE" == megaui ]]; then
    SITE_NAME=Mega; EMAIL_PROVIDER="test"; EMAIL_FROM=noreply@mega2-local.test
    IMAGE_WEB=genedna/megaui:latest
    IMAGE_DBINIT=genedna/megaui-db-init:latest
    IMAGE_COLLAB=genedna/megaui-collab:latest
  else
    ADMIN_LIST=mega2
  fi
  local saved_settings="$OVERRIDE_FILE" key value previous_files container
  if [[ ! -f "$saved_settings" && "$RECREATE" == 1 && -f "$STATE_DIR/secrets/deploy-local.compose.yml" ]]; then
    container=$(dl_docker ps -aq --filter "label=com.docker.compose.project=$PROJECT" | sed -n '1p')
    if [[ -n "$container" ]]; then
      previous_files=$(dl_docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.config_files" }}' "$container" 2>/dev/null || true)
    else
      previous_files=""
    fi
    case ",$previous_files," in
      *",$STATE_DIR/secrets/deploy-local.compose.yml,"*) saved_settings="$STATE_DIR/secrets/deploy-local.compose.yml" ;;
    esac
  fi
  local settings_json="$TMP_DIR/config.json"
  if [[ -f "$saved_settings" ]]; then
    if run_py resolve-saved-compose "$saved_settings" "$TMP_DIR/previous.json"; then
      settings_json="$TMP_DIR/previous.json"
    else
      rc=$?
      if [[ "$rc" != 3 ]]; then
        die "$(ui_text "无法读取已保存的部署配置或凭据文件。" "Could not read the saved deployment configuration or credential files.")"
      fi
      (umask 077; previous_override "$saved_settings" >"$TMP_DIR/previous-override.yml")
      saved_settings="$TMP_DIR/previous-override.yml"
      EXTRA_COMPOSE_FILE="$saved_settings" docker_compose config --format json >"$TMP_DIR/previous.json"
      settings_json="$TMP_DIR/previous.json"
    fi
  fi
  run_py choices "$settings_json" "$MODE" >"$TMP_DIR/choices"
  while IFS= read -r -d '' key && IFS= read -r -d '' value; do printf -v "$key" '%s' "$value"; done <"$TMP_DIR/choices"
  DL28_WIZARD_SEEDED_SITE_NAME="${SITE_NAME:-}"
  DL28_WIZARD_SEEDED_EMAIL_PROVIDER="${EMAIL_PROVIDER:-}"
  DL28_WIZARD_SEEDED_EMAIL_FROM="${EMAIL_FROM:-}"
  DL28_WIZARD_SEEDED_ADMIN_EMAILS="${ADMIN_EMAILS:-}"
  DL28_WIZARD_SEEDED_SMTP_HOST="${SMTP_HOST:-}"
  DL28_WIZARD_SEEDED_SMTP_PORT="${SMTP_PORT:-}"
  DL28_WIZARD_SEEDED_SMTP_USER="${SMTP_USER:-}"
  DL28_WIZARD_SEEDED_SMTP_PASS="${SMTP_PASS:-}"
  DL28_WIZARD_SEEDED_RESEND_KEY="${RESEND_KEY:-}"
  DL28_WIZARD_SEEDED_GOOGLE_ID="${GOOGLE_ID:-}"
  DL28_WIZARD_SEEDED_GOOGLE_SECRET="${GOOGLE_SECRET:-}"
  DL28_WIZARD_SEEDED_GITHUB_ID="${GITHUB_ID:-}"
  DL28_WIZARD_SEEDED_GITHUB_SECRET="${GITHUB_SECRET:-}"
  DL28_WIZARD_SEEDED_AI_BASE="${AI_BASE:-}"
  DL28_WIZARD_SEEDED_AI_KEY="${AI_KEY:-}"
  DL28_WIZARD_SEEDED_AI_MODEL="${AI_MODEL:-}"
  if [[ -f "$saved_settings" ]]; then
    [[ -n "${SITE_NAME:-}" && "${SITE_NAME:-}" != "Mega" ]] && DL28_SAVED_SITE_NAME="$SITE_NAME"
    [[ -n "${EMAIL_PROVIDER:-}" && "${EMAIL_PROVIDER:-}" != "test" ]] && DL28_SAVED_EMAIL_PROVIDER="$EMAIL_PROVIDER"
    [[ -n "${EMAIL_FROM:-}" && "${EMAIL_FROM:-}" != "noreply@mega2-local.test" ]] && DL28_SAVED_EMAIL_FROM="$EMAIL_FROM"
    [[ -n "${ADMIN_EMAILS:-}" ]] && DL28_SAVED_ADMIN_EMAILS="$ADMIN_EMAILS"
    [[ -n "${SMTP_HOST:-}" ]] && DL28_SAVED_SMTP_HOST="$SMTP_HOST"
    [[ -n "${SMTP_PORT:-}" ]] && DL28_SAVED_SMTP_PORT="$SMTP_PORT"
    [[ -n "${SMTP_USER:-}" ]] && DL28_SAVED_SMTP_USER="$SMTP_USER"
    [[ -n "${SMTP_PASS:-}" ]] && DL28_SAVED_SMTP_PASS="$SMTP_PASS"
    [[ -n "${RESEND_KEY:-}" ]] && DL28_SAVED_RESEND_KEY="$RESEND_KEY"
    [[ -n "${GOOGLE_ID:-}" ]] && DL28_SAVED_GOOGLE_ID="$GOOGLE_ID"
    [[ -n "${GOOGLE_SECRET:-}" ]] && DL28_SAVED_GOOGLE_SECRET="$GOOGLE_SECRET"
    [[ -n "${GITHUB_ID:-}" ]] && DL28_SAVED_GITHUB_ID="$GITHUB_ID"
    [[ -n "${GITHUB_SECRET:-}" ]] && DL28_SAVED_GITHUB_SECRET="$GITHUB_SECRET"
    [[ -n "${AI_BASE:-}" ]] && DL28_SAVED_AI_BASE="$AI_BASE"
    [[ -n "${AI_KEY:-}" ]] && DL28_SAVED_AI_KEY="$AI_KEY"
    [[ -n "${AI_MODEL:-}" ]] && DL28_SAVED_AI_MODEL="$AI_MODEL"
  fi
  if [[ "$MODE" == megaui ]]; then
    if [[ -n "$env_feishu_enabled" ]]; then
      local norm_feishu
      norm_feishu=$(printf '%s' "$env_feishu_enabled" | tr '[:upper:]' '[:lower:]')
      case "$norm_feishu" in
        1|true|yes|on)
          FEISHU_ENABLED=1
          DL28_FEISHU_OVERRIDE=true
          ;;
        0|false|no|off)
          FEISHU_ENABLED=0
          DL28_FEISHU_OVERRIDE=false
          ;;
      esac
    elif [[ "${FEISHU_ENABLED:-0}" == 1 ]]; then
      DL28_FEISHU_OVERRIDE=true
    fi
    if [[ "${FEISHU_ENABLED:-0}" == 1 ]]; then
      dl28_load_saved_feishu_creds "$settings_json" "${GATEWAY_DIR:-}/megaui-next.env" \
        || die "$(ui_text "无法加载或校验已保存的飞书凭据（包括 ENTERPRISE_OTP_HMAC_KEY）。" "Failed to load or validate saved Feishu credentials (including ENTERPRISE_OTP_HMAC_KEY).")"
    fi
  else
    FEISHU_ENABLED=0
    DL28_FEISHU_OVERRIDE=""
  fi
  apply_volume_env_overrides
  # A saved bind-mount deployment remains existing data even after its
  # containers are removed or the Docker daemon is replaced.
  if [[ "$VOLUME_ACTION" == create ]] && has_custom_volume_dirs &&
    [[ "$RECREATE" == 1 || -f "$saved_settings" ]]; then
    VOLUME_ACTION=keep
  fi
  if [[ -n "${MEGA2_OCI_MAX_LAYER_SIZE:-}" ]]; then
    normalize_size_val "$MEGA2_OCI_MAX_LAYER_SIZE" || die "MEGA2_OCI_MAX_LAYER_SIZE: ${SIZE_ERROR}"
    OCI_MAX_UPLOAD=$NORMALIZED_SIZE
    DL44_OCI_MAX_UPLOAD_FROM_ENV=1
  fi
  if [[ "$RECREATE" == 1 ]]; then
    tui_task_end ok "$PROJECT · $(ui_text "已有部署" "existing deployment")"
  else
    tui_task_end ok "$PROJECT"
  fi
  SAVED_ADMIN_LIST=$ADMIN_LIST
  SAVED_ADMIN_EMAILS=$ADMIN_EMAILS
  if [[ "$MODE" == megaui ]]; then
    if [[ "${FEISHU_ENABLED:-0}" == 0 ]]; then
      TEST_ACCOUNT_ENABLED=true
      if [[ -f "$GATEWAY_DIR/test-account.json" ]]; then
        local saved_ta _u="" _e="" _p=""
        saved_ta=$(run_python_code 'import json,sys
try:
    d=json.load(open(sys.argv[1]))
    print(d.get("username", ""))
    print(d.get("email", ""))
    print(d.get("password", ""))
except Exception:
    print("\n\n")' "$GATEWAY_DIR/test-account.json")
        { IFS= read -r _u; IFS= read -r _e; IFS= read -r _p || true; } <<< "$saved_ta"
        [[ -z "$_u" ]] || TEST_USER=$_u
        [[ -z "$_e" ]] || TEST_EMAIL=$_e
        [[ -z "$_p" ]] || TEST_PASSWORD=$_p
      fi
    else
      TEST_ACCOUNT_ENABLED=false
    fi
    if [[ -f "$saved_settings" ]]; then
      if [[ "${SAVED_SSH_ACTIVE:-0}" == 1 ]]; then SSH_ENABLED=true; else SSH_ENABLED=false; fi
    else
      SSH_ENABLED=true
    fi
  else
    TEST_ACCOUNT_ENABLED=false
    if [[ "${SAVED_SSH_ACTIVE:-0}" == 1 ]]; then SSH_ENABLED=true; else SSH_ENABLED=false; fi
  fi
  SSH_PORT=${SAVED_SSH_PORT:-${PREFERRED_SSH:-2222}}
  if [[ -f "$GATEWAY_DIR/gateway.json" ]]; then
    local saved_endpoint saved_gw_ssh=""
    saved_endpoint=$(run_python_code 'import json,sys
labels=json.load(open(sys.argv[1]))["services"]["nginx"]["labels"]
for name in ("bind", "domain", "web-port", "git-port", "object-port"):
    print(labels["ai.gitmega." + name])
print(labels.get("ai.gitmega.ssh-port", ""))' "$GATEWAY_DIR/gateway.json")
    { IFS= read -r BIND_IP; IFS= read -r DOMAIN; IFS= read -r PREFERRED_WEB;
      IFS= read -r PREFERRED_GIT; IFS= read -r PREFERRED_S3; IFS= read -r saved_gw_ssh || true; } <<< "$saved_endpoint"
    if [[ -n "$saved_gw_ssh" ]]; then
      PREFERRED_SSH=$saved_gw_ssh
      SSH_PORT=$saved_gw_ssh
    fi
    ui_info "上次选择了外部访问。本次可在第二步关闭 Nginx 入口。" "External access was selected last time. You can turn off the gateway in step 2."
    ACCESS=external
  fi
  apply_test_account_and_ssh_env_overrides
  dl26_seed_effective_images "${saved_settings:-}" || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
}

dl26_seed_effective_images() {
  local saved_settings="${1:-}" seed_mode="megaui" seed_dir="" seed_base="" seed_state="" seed_pairs="" base_json="" k="" v=""
  [[ "${MODE:-megaui}" == storage ]] && seed_mode="storage-only"
  seed_dir="${DL_DEPLOY_DIR_CLI:-${DEPLOY_DIR:-${STATE_DIR:-}}}"
  seed_base="${TMP_DIR:-${TMPDIR:-/tmp}}"
  seed_state="${seed_base}/dl26-wizard-seed.$$.json"
  seed_pairs="${seed_base}/dl26-wizard-seed.$$.nul"
  if [[ -n "${TMP_DIR:-}" && -f "${TMP_DIR}/config.json" ]]; then
    base_json="${TMP_DIR}/config.json"
  fi
  rm -f "$seed_state" "$seed_pairs"
  if ! (
    unset IMAGE_MEGA2 IMAGE_WEB IMAGE_DBINIT IMAGE_COLLAB GATEWAY_IMAGE DEPLOY_PULL_POLICY DL_ACCESS DL_SSH_ENABLED
    unset DL_PORT_MEGA2 DL_PORT_WEB DL_PORT_COLLAB DL_PORT_POSTGRES DL_PORT_REDIS DL_PORT_RUSTFS DL_PORT_SSH DL_PORT_GW_WEB DL_PORT_GW_GIT DL_PORT_GW_OBJECT DL_PORT_GW_SSH
    unset FEISHU_ENABLED MEGA2_FEISHU_ENABLED FEISHU_APP_ID FEISHU_APP_SECRET ENTERPRISE_OTP_HMAC_KEY MEGA2_FEISHU_APP_ID MEGA2_FEISHU_APP_SECRET MEGA2_ENTERPRISE_OTP_HMAC_KEY
    export \
      DL_MODE="$seed_mode" \
      DL_PLATFORM="$PLATFORM" \
      DL_PROJECT="$PROJECT" \
      DL_DEPLOY_DIR_CLI="$seed_dir"
    if [[ "${ACCESS:-}" == external ]]; then
      dl_ensure_modules
      local scope_rc=0
      run_python_code '
import json, os, sys
sys.path.insert(0, sys.argv[1])
from deploy_local.py import compose_gen, options_schema as schema
try:
    configured = compose_gen._dl44_has_configured_scope(os.environ)
except schema.ConfigError as exc:
    sys.stderr.write(json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True) + "\n")
    raise SystemExit(2)
raise SystemExit(0 if configured else 1)
' "$SCRIPT_RUNTIME_DIR" || scope_rc=$?
      if [[ "$scope_rc" -eq 1 ]]; then
        export DL_ACCESS="external"
      elif [[ "$scope_rc" -gt 1 ]]; then
        exit "$scope_rc"
      fi
    fi
    dl06_run_compose_gen state-from-env "$seed_state"
  ); then
    rm -f "$seed_state" "$seed_pairs"
    return 2
  fi
  if ! run_python_code '
import json, sys
from pathlib import Path
rt_dir, state_file, out_file, mode, base_json = sys.argv[1:6]
cur_mega2, cur_web, cur_dbinit, cur_collab, cur_gw = sys.argv[6:11]
sys.path.insert(0, rt_dir)
from deploy_local.py import compose_gen, options_schema as schema

doc = json.loads(Path(state_file).read_text(encoding="utf-8"))
try:
    base_cfg = compose_gen._load_base_config_json(base_json) if base_json else None
except compose_gen.ConfigError as exc:
    sys.stderr.write(f"{exc.code}: {exc.message}\n")
    sys.exit(2)
values = doc["values"]
vstates = doc["value_states"]
prov = doc["provenance"]
tag = values.get("images.tag")
use_tag = vstates.get("images.tag") in ("explicit", "explicit-empty") and bool(tag)

specs = [
    ("IMAGE_MEGA2", "DL26_WIZARD_SEEDED_IMAGE_MEGA2", "images.mega2", schema.OPTIONS["images.mega2"]["default"], cur_mega2),
    ("GATEWAY_IMAGE", "DL26_WIZARD_SEEDED_GATEWAY_IMAGE", "images.nginx", schema.OPTIONS["images.nginx"]["default"], cur_gw),
]
if mode == "megaui":
    specs.extend([
        ("IMAGE_WEB", "DL26_WIZARD_SEEDED_IMAGE_WEB", "images.megaui_next", schema.OPTIONS["images.megaui_next"]["default"], cur_web),
        ("IMAGE_DBINIT", "DL26_WIZARD_SEEDED_IMAGE_DBINIT", "images.website_db_init", schema.OPTIONS["images.website_db_init"]["default"], cur_dbinit),
        ("IMAGE_COLLAB", "DL26_WIZARD_SEEDED_IMAGE_COLLAB", "images.megaui_collab", schema.OPTIONS["images.megaui_collab"]["default"], cur_collab),
    ])

pairs = []
seeded_digest_services = []
for var_name, seeded_var, key, stock_def, cur_val in specs:
    svc_label = key.split(".", 1)[1].replace("_", "-")
    eff_cur = cur_val or (compose_gen._base_service_image(base_cfg, svc_label) if base_cfg is not None else "") or ""
    if prov.get(key, "default") != "default":
        raw_ref = values[key]
        eff = compose_gen.rewrite_image_tag(raw_ref, tag) if use_tag else raw_ref
        pairs.append((var_name, eff))
        pairs.append((seeded_var, eff))
    elif eff_cur and eff_cur != stock_def:
        raw_ref = eff_cur
        eff = compose_gen.rewrite_image_tag(raw_ref, tag) if use_tag else raw_ref
        pairs.append((var_name, eff))
        pairs.append((seeded_var, ""))
    else:
        raw_ref = values[key]
        eff = compose_gen.rewrite_image_tag(raw_ref, tag) if use_tag else raw_ref
        pairs.append((var_name, eff))
        pairs.append((seeded_var, eff))
    if use_tag and "@" in str(raw_ref):
        seeded_digest_services.append(svc_label)

pull = values["images.pull_policy"]
pairs.append(("DEPLOY_PULL_POLICY", pull))
pairs.append(("DL26_WIZARD_SEEDED_PULL", pull))
pairs.append(("DL26_WIZARD_IMAGE_TAG", str(tag) if use_tag else ""))
pairs.append(("DL26_WIZARD_IMAGE_TAG_ACTIVE", "1" if use_tag else "0"))
pairs.append(("DL26_WIZARD_SEEDED_DIGEST_SERVICES", ",".join(seeded_digest_services)))

eff_oci_enabled = "true" if values.get("oci.enabled", True) else "false"
eff_artifacts_enabled = "true" if values.get("artifacts.enabled", True) else "false"
eff_oci_max_upload = str(int(values.get("oci.max_upload_chunk_bytes") or 1073741824))
pairs.append(("DL44_WIZARD_SEEDED_OCI_ENABLED", eff_oci_enabled))
pairs.append(("DL44_WIZARD_SEEDED_ARTIFACTS_ENABLED", eff_artifacts_enabled))
pairs.append(("DL44_WIZARD_SEEDED_OCI_MAX_UPLOAD", eff_oci_max_upload))
if prov.get("oci.enabled", "default") != "default":
    pairs.append(("OCI_ENABLED", eff_oci_enabled))
if prov.get("artifacts.enabled", "default") != "default":
    pairs.append(("ARTIFACTS_ENABLED", eff_artifacts_enabled))
if prov.get("oci.max_upload_chunk_bytes", "default") != "default":
    pairs.append(("OCI_MAX_UPLOAD", eff_oci_max_upload))
if prov.get("ssh.enabled", "default") != "default":
    pairs.append(("SSH_ENABLED", "true" if values.get("ssh.enabled") else "false"))

payload = b"".join(k.encode("utf-8") + b"\0" + str(v).encode("utf-8") + b"\0" for k, v in pairs)
compose_gen.write_generated(out_file, payload.decode("utf-8"), mode=0o600)
' "$SCRIPT_RUNTIME_DIR" "$seed_state" "$seed_pairs" "$MODE" "$base_json" "${IMAGE_MEGA2:-}" "${IMAGE_WEB:-}" "${IMAGE_DBINIT:-}" "${IMAGE_COLLAB:-}" "${GATEWAY_IMAGE:-}"; then
    rm -f "$seed_state" "$seed_pairs"
    return 2
  fi
  while IFS= read -r -d '' k && IFS= read -r -d '' v; do
    printf -v "$k" '%s' "$v"
  done <"$seed_pairs"
  rm -f "$seed_state" "$seed_pairs"
  return 0
}

dl26_collect_wizard_image_env() {
  local eff_mode="${1:-megaui}" from_apply="${2:-0}"
  DL26_EFF_IMG_MEGA2=""
  DL26_EFF_IMG_WEB=""
  DL26_EFF_IMG_DBINIT=""
  DL26_EFF_IMG_COLLAB=""
  DL26_EFF_IMG_NGINX=""
  if [[ "$from_apply" == 1 && "${DL26_BUILDER_ENV_RESET:-0}" == 1 ]]; then
    DL26_EFF_IMG_MEGA2="${DL26_CALLER_DL_IMAGE_MEGA2:-}"
    DL26_EFF_IMG_WEB="${DL26_CALLER_DL_IMAGE_WEB:-}"
    DL26_EFF_IMG_DBINIT="${DL26_CALLER_DL_IMAGE_DBINIT:-}"
    DL26_EFF_IMG_COLLAB="${DL26_CALLER_DL_IMAGE_COLLAB:-}"
    DL26_EFF_IMG_NGINX="${DL26_CALLER_DL_IMAGE_NGINX:-${DL26_CALLER_DL_IMAGE_GATEWAY:-}}"
  else
    DL26_EFF_IMG_MEGA2="${DL_IMAGE_MEGA2:-}"
    DL26_EFF_IMG_WEB="${DL_IMAGE_WEB:-}"
    DL26_EFF_IMG_DBINIT="${DL_IMAGE_DBINIT:-}"
    DL26_EFF_IMG_COLLAB="${DL_IMAGE_COLLAB:-}"
    DL26_EFF_IMG_NGINX="${DL_IMAGE_NGINX:-${DL_IMAGE_GATEWAY:-}}"
  fi
  # Explicit wizard edits win over inherited DL_IMAGE_* / caller env values.
  if [[ "${DL26_WIZARD_IMAGE_MEGA2_EDITED:-0}" == 1 && -n "${IMAGE_MEGA2:-}" ]]; then
    DL26_EFF_IMG_MEGA2="$IMAGE_MEGA2"
  elif [[ -z "$DL26_EFF_IMG_MEGA2" && -n "${IMAGE_MEGA2:-}" ]]; then
    if [[ "${IMAGE_MEGA2}" != "genedna/mega2:latest" && "${IMAGE_MEGA2}" != "${DL26_WIZARD_SEEDED_IMAGE_MEGA2:-}" ]]; then
      DL26_EFF_IMG_MEGA2="$IMAGE_MEGA2"
    fi
  fi
  if [[ "$eff_mode" == megaui ]]; then
    if [[ "${DL26_WIZARD_IMAGE_WEB_EDITED:-0}" == 1 && -n "${IMAGE_WEB:-}" ]]; then
      DL26_EFF_IMG_WEB="$IMAGE_WEB"
    elif [[ -z "$DL26_EFF_IMG_WEB" && -n "${IMAGE_WEB:-}" ]]; then
      if [[ "${IMAGE_WEB}" != "genedna/megaui:latest" && "${IMAGE_WEB}" != "${DL26_WIZARD_SEEDED_IMAGE_WEB:-}" ]]; then
        DL26_EFF_IMG_WEB="$IMAGE_WEB"
      fi
    fi
    if [[ "${DL26_WIZARD_IMAGE_DBINIT_EDITED:-0}" == 1 && -n "${IMAGE_DBINIT:-}" ]]; then
      DL26_EFF_IMG_DBINIT="$IMAGE_DBINIT"
    elif [[ -z "$DL26_EFF_IMG_DBINIT" && -n "${IMAGE_DBINIT:-}" ]]; then
      if [[ "${IMAGE_DBINIT}" != "genedna/megaui-db-init:latest" && "${IMAGE_DBINIT}" != "${DL26_WIZARD_SEEDED_IMAGE_DBINIT:-}" ]]; then
        DL26_EFF_IMG_DBINIT="$IMAGE_DBINIT"
      fi
    fi
    if [[ "${DL26_WIZARD_IMAGE_COLLAB_EDITED:-0}" == 1 && -n "${IMAGE_COLLAB:-}" ]]; then
      DL26_EFF_IMG_COLLAB="$IMAGE_COLLAB"
    elif [[ -z "$DL26_EFF_IMG_COLLAB" && -n "${IMAGE_COLLAB:-}" ]]; then
      if [[ "${IMAGE_COLLAB}" != "genedna/megaui-collab:latest" && "${IMAGE_COLLAB}" != "${DL26_WIZARD_SEEDED_IMAGE_COLLAB:-}" ]]; then
        DL26_EFF_IMG_COLLAB="$IMAGE_COLLAB"
      fi
    fi
  fi
  if [[ "${DL26_WIZARD_IMAGE_NGINX_EDITED:-0}" == 1 && -n "${GATEWAY_IMAGE:-}" ]]; then
    DL26_EFF_IMG_NGINX="$GATEWAY_IMAGE"
  elif [[ -z "$DL26_EFF_IMG_NGINX" && -n "${GATEWAY_IMAGE:-}" ]]; then
    if [[ "${GATEWAY_IMAGE}" != "nginx:stable-alpine" && "${GATEWAY_IMAGE}" != "${DL26_WIZARD_SEEDED_GATEWAY_IMAGE:-}" ]]; then
      DL26_EFF_IMG_NGINX="$GATEWAY_IMAGE"
    fi
  fi
}

dl26_resolve_wizard_images() {
  local raw_tag="" use_tag=0 res_pairs="" base_json="" k="" v=""
  local eff_mode="${DL_MODE:-${MODE:-megaui}}"
  local eff_platform="${DL_PLATFORM:-${PLATFORM:-linux}}"
  local eff_project="${DL_PROJECT:-${PROJECT:-mega2}}"
  local eff_deploy_dir="${DL_DEPLOY_DIR_CLI:-${DEPLOY_DIR:-${STATE_DIR:-}}}"
  local eff_access="" access_selected="${DL44_ACCESS_SELECTED:-0}"
  if [[ "$access_selected" == 1 ]]; then
    eff_access="${ACCESS:-${DL_ACCESS:-}}"
  elif [[ "${ACCESS:-}" == external ]]; then
    eff_access="external"
  fi
  if [[ -n "${DL_IMAGE_TAG:-}" ]]; then
    raw_tag="$DL_IMAGE_TAG"
    use_tag=1
  elif [[ "${DL26_WIZARD_IMAGE_TAG_ACTIVE:-0}" == 1 && -n "${DL26_WIZARD_IMAGE_TAG:-}" ]]; then
    raw_tag="$DL26_WIZARD_IMAGE_TAG"
    use_tag=1
  fi
  if [[ -n "${TMP_DIR:-}" && -f "${TMP_DIR}/config.json" ]]; then
    base_json="${TMP_DIR}/config.json"
  fi
  dl26_collect_wizard_image_env "$eff_mode" 0
  dl_ensure_modules
  res_pairs="${TMP_DIR:-${TMPDIR:-/tmp}}/dl26-wizard-resolved.$$.nul"
  rm -f "$res_pairs"
  if ! run_python_code '
import json, os, sys
rt_dir, out_file, mode, platform, project, deploy_dir, access = sys.argv[1:8]
use_tag_flag, raw_tag, base_json = sys.argv[8] == "1", sys.argv[9], sys.argv[10]
eff_mega2, eff_web, eff_dbinit, eff_collab, eff_gw = sys.argv[11:16]
ed_mega2, ed_web, ed_dbinit, ed_collab, ed_gw = [x == "1" for x in sys.argv[16:21]]
seeded_digests = {s for s in sys.argv[21].split(",") if s}
cur_mega2, cur_web, cur_dbinit, cur_collab, cur_gw = sys.argv[22:27]
access_selected = sys.argv[27] == "1"
sys.path.insert(0, rt_dir)
from deploy_local.py import compose_gen, options_schema as schema

base_cfg = None
if base_json:
    try:
        base_cfg = compose_gen._load_base_config_json(base_json)
    except compose_gen.ConfigError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.exit(2)

env = dict(os.environ)
for k in (
    "IMAGE_MEGA2", "IMAGE_WEB", "IMAGE_DBINIT", "IMAGE_COLLAB", "GATEWAY_IMAGE",
    "DL_IMAGE_MEGA2", "DL_IMAGE_WEB", "DL_IMAGE_DBINIT", "DL_IMAGE_COLLAB",
    "DL_IMAGE_NGINX", "DL_IMAGE_GATEWAY",
    "DL_SSH_ENABLED",
    "FEISHU_ENABLED", "MEGA2_FEISHU_ENABLED",
    "FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY",
    "MEGA2_FEISHU_APP_ID", "MEGA2_FEISHU_APP_SECRET", "MEGA2_ENTERPRISE_OTP_HMAC_KEY",
):
    env.pop(k, None)
env["DL_MODE"] = mode
env["DL_PLATFORM"] = platform
env["DL_PROJECT"] = project
if access_selected and access:
    env["DL_ACCESS"] = access
else:
    env.pop("DL_ACCESS", None)
if deploy_dir:
    env["DL_DEPLOY_DIR_CLI"] = deploy_dir
for env_name, val in (
    ("DL_IMAGE_MEGA2", eff_mega2),
    ("DL_IMAGE_WEB", eff_web),
    ("DL_IMAGE_DBINIT", eff_dbinit),
    ("DL_IMAGE_COLLAB", eff_collab),
    ("DL_IMAGE_NGINX", eff_gw),
):
    if val:
        env[env_name] = val
if use_tag_flag and raw_tag:
    env["DL_IMAGE_TAG"] = raw_tag

try:
    if (
        not access_selected
        and access == "external"
        and not compose_gen._dl44_has_configured_scope(env)
    ):
        env["DL_ACCESS"] = "external"
    doc = compose_gen.state_from_env(env)
except schema.ConfigError as exc:
    sys.stderr.write(json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True) + "\n")
    raise SystemExit(2)
values = doc["values"]
vstates = doc["value_states"]
res_mode = values["deployment.mode"]
res_scope = values.get("access.scope") or "local"
tag = values.get("images.tag")
use_tag = vstates.get("images.tag") in ("explicit", "explicit-empty") and bool(tag)
if use_tag:
    tag = schema.coerce_value("images.tag", tag)
else:
    tag = ""

active_services = list(compose_gen.SERVICES[res_mode])
if res_scope == "external":
    active_services.append("nginx")
active_set = set(active_services)

out_vars = {
    "mega2": "DL26_RESOLVED_IMAGE_MEGA2",
    "nginx": "DL26_RESOLVED_GATEWAY_IMAGE",
    "megaui-next": "DL26_RESOLVED_IMAGE_WEB",
    "website-db-init": "DL26_RESOLVED_IMAGE_DBINIT",
    "megaui-collab": "DL26_RESOLVED_IMAGE_COLLAB",
}
edited_map = {
    "mega2": ed_mega2,
    "nginx": ed_gw,
    "megaui-next": ed_web,
    "website-db-init": ed_dbinit,
    "megaui-collab": ed_collab,
}
env_override_map = {
    "mega2": bool(eff_mega2 and eff_mega2 != cur_mega2),
    "nginx": bool(eff_gw and eff_gw != cur_gw),
    "megaui-next": bool(eff_web and eff_web != cur_web),
    "website-db-init": bool(eff_dbinit and eff_dbinit != cur_dbinit),
    "megaui-collab": bool(eff_collab and eff_collab != cur_collab),
}

pairs = []
tag_overridden = False
digest_services = []
for svc_label in compose_gen.SERVICE_ORDER:
    key = compose_gen.CANONICAL_IMAGES[svc_label]
    try:
        raw_ref = compose_gen._resolve_service_image(doc, svc_label, key, config=base_cfg, use_tag=False)
    except compose_gen.ConfigError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.exit(2)
    eff = compose_gen.rewrite_image_tag(raw_ref, tag) if (use_tag and raw_ref) else raw_ref
    if svc_label in out_vars:
        pairs.append((out_vars[svc_label], eff))
    if svc_label not in active_set or not use_tag:
        continue
    if raw_ref and eff != raw_ref:
        tag_overridden = True
    if (raw_ref and "@" in raw_ref) or (
        not edited_map.get(svc_label, False)
        and not env_override_map.get(svc_label, False)
        and svc_label in seeded_digests
    ):
        digest_services.append(svc_label)

pairs.append(("DL26_RESOLVED_IMAGE_TAG", tag if use_tag else ""))
pairs.append(("DL26_RESOLVED_TAG_OVERRIDDEN", "1" if tag_overridden else "0"))
pairs.append(("DL26_RESOLVED_DIGEST_STRIPPED", "1" if digest_services else "0"))
pairs.append(("DL26_RESOLVED_DIGEST_SERVICES", ", ".join(digest_services)))

payload = b"".join(k.encode("utf-8") + b"\0" + str(v).encode("utf-8") + b"\0" for k, v in pairs)
compose_gen.write_generated(out_file, payload.decode("utf-8"), mode=0o600)
' "$SCRIPT_RUNTIME_DIR" "$res_pairs" "$eff_mode" "$eff_platform" "$eff_project" "$eff_deploy_dir" "$eff_access" "$use_tag" "$raw_tag" "$base_json" \
    "$DL26_EFF_IMG_MEGA2" "$DL26_EFF_IMG_WEB" "$DL26_EFF_IMG_DBINIT" "$DL26_EFF_IMG_COLLAB" "$DL26_EFF_IMG_NGINX" \
    "${DL26_WIZARD_IMAGE_MEGA2_EDITED:-0}" "${DL26_WIZARD_IMAGE_WEB_EDITED:-0}" "${DL26_WIZARD_IMAGE_DBINIT_EDITED:-0}" "${DL26_WIZARD_IMAGE_COLLAB_EDITED:-0}" "${DL26_WIZARD_IMAGE_NGINX_EDITED:-0}" \
    "${DL26_WIZARD_SEEDED_DIGEST_SERVICES:-}" \
    "${IMAGE_MEGA2:-}" "${IMAGE_WEB:-}" "${IMAGE_DBINIT:-}" "${IMAGE_COLLAB:-}" "${GATEWAY_IMAGE:-}" "$access_selected"; then
    rm -f "$res_pairs"
    return 2
  fi
  while IFS= read -r -d '' k && IFS= read -r -d '' v; do
    printf -v "$k" '%s' "$v"
  done <"$res_pairs"
  rm -f "$res_pairs"
  return 0
}

dl26_disclose_image_rewrite() {
  local svc_label="$1" raw_ref="$2" resolved_ref="$3"
  [[ -n "${DL26_RESOLVED_IMAGE_TAG:-}" ]] || return 0
  if [[ "$raw_ref" == *@* ]]; then
    ui_note \
      "全局 images.tag=${DL26_RESOLVED_IMAGE_TAG} 已覆盖 ${svc_label} 并移除 @sha256 摘要 -> ${resolved_ref}" \
      "Global images.tag=${DL26_RESOLVED_IMAGE_TAG} overrides ${svc_label} and strips @sha256 digest -> ${resolved_ref}"
  elif [[ "$raw_ref" != "$resolved_ref" ]]; then
    ui_note \
      "全局 images.tag=${DL26_RESOLVED_IMAGE_TAG} 已覆盖 ${svc_label} 标签 -> ${resolved_ref}" \
      "Global images.tag=${DL26_RESOLVED_IMAGE_TAG} overrides ${svc_label} tag -> ${resolved_ref}"
  fi
}

edit_images() {
  while true; do
    dl26_resolve_wizard_images || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
    local -a entries
    entries=("$(ui_text "完成镜像设置" "Done editing images")" "mega2  ·  $DL26_RESOLVED_IMAGE_MEGA2")
    if [[ "$MODE" == megaui ]]; then entries+=("$(ui_text "MegaUI  ·  网页、数据库初始化与协作镜像" "MegaUI  ·  web, database initialization and collaboration images")"); fi
    entries+=("$(ui_text "拉取策略  ·  $DEPLOY_PULL_POLICY" "Pull policy  ·  $DEPLOY_PULL_POLICY")")
    setup_menu "$(ui_text "部署镜像" "Deployment images")" 0 "${entries[@]}"
    case "$MENU_CHOICE" in
      1) return ;;
      2)
        local prev_mega2="$IMAGE_MEGA2"
        ask_image_into IMAGE_MEGA2 mega2 "$(ui_text "mega2 镜像" "Mega2 image")" "$DL26_RESOLVED_IMAGE_MEGA2"
        [[ "$IMAGE_MEGA2" == "$prev_mega2" ]] || DL26_WIZARD_IMAGE_MEGA2_EDITED=1
        dl26_resolve_wizard_images || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
        dl26_disclose_image_rewrite "mega2" "$IMAGE_MEGA2" "$DL26_RESOLVED_IMAGE_MEGA2"
        ;;
      3|4)
        if [[ "$MODE" == megaui && "$MENU_CHOICE" == 3 ]]; then
          local prev_web="$IMAGE_WEB" prev_dbinit="$IMAGE_DBINIT" prev_collab="$IMAGE_COLLAB"
          ask_megaui_images
          [[ "$IMAGE_WEB" == "$prev_web" ]] || DL26_WIZARD_IMAGE_WEB_EDITED=1
          [[ "$IMAGE_DBINIT" == "$prev_dbinit" ]] || DL26_WIZARD_IMAGE_DBINIT_EDITED=1
          [[ "$IMAGE_COLLAB" == "$prev_collab" ]] || DL26_WIZARD_IMAGE_COLLAB_EDITED=1
          dl26_resolve_wizard_images || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
          dl26_disclose_image_rewrite "megaui-next" "$IMAGE_WEB" "$DL26_RESOLVED_IMAGE_WEB"
          dl26_disclose_image_rewrite "website-db-init" "$IMAGE_DBINIT" "$DL26_RESOLVED_IMAGE_DBINIT"
          dl26_disclose_image_rewrite "megaui-collab" "$IMAGE_COLLAB" "$DL26_RESOLVED_IMAGE_COLLAB"
        else
          local selected=0 prev_pull="$DEPLOY_PULL_POLICY" new_pull="$DEPLOY_PULL_POLICY"
          case "$DEPLOY_PULL_POLICY" in missing) selected=1 ;; never) selected=2 ;; esac
          setup_menu "$(ui_text "拉取策略" "Pull policy")" "$selected" \
            "$(ui_text "always · 每次拉取" "always · pull every time")" \
            "$(ui_text "missing · 优先使用本地镜像" "missing · prefer a local image")" \
            "$(ui_text "never · 只使用本地镜像" "never · use only local images")"
          case "$MENU_CHOICE" in 1) new_pull=always ;; 2) new_pull=missing ;; 3) new_pull=never ;; esac
          if [[ "$new_pull" != "$prev_pull" ]]; then
            DEPLOY_PULL_POLICY="$new_pull"
            DL26_WIZARD_PULL_EDITED=1
          fi
        fi ;;
    esac
  done
}

edit_application() {
  if [[ "$MODE" == storage ]]; then
    while true; do
      setup_menu "$(ui_text "Mega2 存储服务设置" "Mega2 storage settings")" 0 \
        "$(ui_text "完成应用设置" "Done editing application settings")" \
        "$(ui_text "Cedar 写入管理员  ·  $ADMIN_LIST" "Cedar write administrators  ·  $ADMIN_LIST")" \
        "$(ui_text "Git SSH 服务  ·  $(ssh_summary)" "Git SSH service  ·  $(ssh_summary)")"
      case "$MENU_CHOICE" in
        1) return ;;
        2) ask_cedar_admins ;;
        3) edit_ssh ;;
      esac
    done
  fi
  while true; do
    setup_menu "$(ui_text "MegaUI 设置" "MegaUI settings")" 0 \
      "$(ui_text "完成应用设置" "Done editing application settings")" \
      "$(ui_text "站点名称  ·  $SITE_NAME" "Site name  ·  $SITE_NAME")" \
      "$(ui_text "Google 登录" "Google sign-in")" \
      "$(ui_text "GitHub 登录" "GitHub sign-in")" \
      "$(ui_text "邮件  ·  $EMAIL_PROVIDER" "Email  ·  $EMAIL_PROVIDER")" \
      "$(ui_text "管理员邮箱" "Administrator emails")" \
      "$(ui_text "AI 接口" "AI API")" \
      "$(ui_text "测试账号  ·  $(test_account_summary)" "Test account  ·  $(test_account_summary)")" \
      "$(ui_text "Git SSH 服务  ·  $(ssh_summary)" "Git SSH service  ·  $(ssh_summary)")"
    case "$MENU_CHOICE" in
      1) return ;;
      2) ask_site_name ;;
      3) ask_pair GOOGLE_ID GOOGLE_SECRET Google ;;
      4) ask_pair GITHUB_ID GITHUB_SECRET GitHub ;;
      5) ask_email ;;
      6) ask_admin_emails ;;
      7) ask_ai ;;
      8) edit_test_account ;;
      9) edit_ssh ;;
    esac
  done
}

confirm_deployment_settings() {
  local data
  local -a cells
  while true; do
    dl26_resolve_wizard_images || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
    cells=("mega2" "$DL26_RESOLVED_IMAGE_MEGA2")
    if [[ "$MODE" == megaui ]]; then
      cells+=("MegaUI" "$DL26_RESOLVED_IMAGE_WEB" "$(ui_text "数据库初始化" "Database initialization")" "$DL26_RESOLVED_IMAGE_DBINIT"
        "$(ui_text "协作" "Collaboration")" "$DL26_RESOLVED_IMAGE_COLLAB")
    fi
    if [[ -n "${DL26_RESOLVED_IMAGE_TAG:-}" ]]; then
      if [[ "${DL26_RESOLVED_DIGEST_STRIPPED:-0}" == 1 ]]; then
        cells+=("$(ui_text "全局标签" "Global tag")" "warn:${DL26_RESOLVED_IMAGE_TAG} ($(ui_text "覆盖镜像标签并移除 @sha256 摘要：${DL26_RESOLVED_DIGEST_SERVICES}" "overrides image tags and strips @sha256 digests: ${DL26_RESOLVED_DIGEST_SERVICES}"))")
      else
        cells+=("$(ui_text "全局标签" "Global tag")" "${DL26_RESOLVED_IMAGE_TAG} ($(ui_text "覆盖镜像标签" "overrides individual image tags"))")
      fi
    fi
    cells+=("$(ui_text "拉取策略" "Pull policy")" "$DEPLOY_PULL_POLICY")
    tui_panel info "$(ui_text "镜像设置" "Image settings")" "${cells[@]}"
    setup_menu "$(ui_text "确认镜像设置？" "Confirm image settings?")" 0 \
      "$(ui_text "确认并继续" "Confirm and continue")" \
      "$(ui_text "修改镜像设置" "Edit image settings")" \
      "$(ui_text "返回部署菜单" "Back to deployment menu")"
    case "$MENU_CHOICE" in 1) break ;; 2) edit_images ;; 3) return 1 ;; esac
  done

  while true; do
    cells=("Git SSH" "$(state_cell "${SSH_ENABLED:-false}" "$(ssh_summary)")")
    if [[ "$MODE" == megaui ]]; then
      cells+=("$(ui_text "站点名称" "Site name")" "$SITE_NAME"
        "$(ui_text "测试账号" "Test account")" "$(state_cell "${TEST_ACCOUNT_ENABLED:-false}" "$(test_account_summary)")"
        "Google" "$(configured_cell "$GOOGLE_ID")" "GitHub" "$(configured_cell "$GITHUB_ID")")
      if [[ "$EMAIL_PROVIDER" == smtp ]]; then
        cells+=("$(ui_text "邮件" "Email")" "smtp ${SMTP_HOST}:${SMTP_PORT} · ${EMAIL_FROM}")
      else
        cells+=("$(ui_text "邮件" "Email")" "${EMAIL_PROVIDER} · ${EMAIL_FROM}")
      fi
      cells+=("$(ui_text "管理员邮箱" "Administrator emails")" "${ADMIN_EMAILS:-$(ui_text "未设置" "not configured")}")
      if [[ -n "$AI_BASE" ]]; then
        cells+=("AI" "$(ui_text "已设置，模型 ${AI_MODEL}" "configured, model ${AI_MODEL}")")
      else
        cells+=("AI" "$(ui_text "未设置" "not configured")")
      fi
    else
      cells+=("$(ui_text "Cedar 写入管理员" "Cedar write administrators")" "$ADMIN_LIST")
    fi
    tui_panel info "$(ui_text "应用设置" "Application settings")" "${cells[@]}"
    setup_menu "$(ui_text "确认应用设置？" "Confirm application settings?")" 0 \
      "$(ui_text "确认并继续" "Confirm and continue")" \
      "$(ui_text "修改应用设置" "Edit application settings")" \
      "$(ui_text "返回部署菜单" "Back to deployment menu")"
    case "$MENU_CHOICE" in 1) break ;; 2) edit_application ;; 3) return 1 ;; esac
  done

  while true; do
    case "$VOLUME_ACTION" in
      keep) data=$(ui_text "保留已有数据卷" "Keep existing volumes") ;;
      wipe) data="warn:$(ui_text "清空已有数据卷" "Wipe existing volumes")" ;;
      *) data=$(ui_text "新建数据卷" "Create volumes") ;;
    esac
    tui_panel info "$(ui_text "数据卷设置" "Volume settings")" \
      "$(ui_text "数据" "Data")" "$data" \
      "RustFS" "$(volume_dir_label "$VOL_DIR_RUSTFS")" \
      "PostgreSQL" "$(volume_dir_label "$VOL_DIR_POSTGRES")" \
      "Redis" "$(volume_dir_label "$VOL_DIR_REDIS")" \
      "Mega2" "$(volume_dir_label "$VOL_DIR_MEGA2")"
    setup_menu "$(ui_text "确认数据卷设置？" "Confirm volume settings?")" 0 \
      "$(ui_text "确认并继续" "Confirm and continue")" \
      "$(ui_text "修改数据卷设置" "Edit volume settings")" \
      "$(ui_text "返回部署菜单" "Back to deployment menu")"
    case "$MENU_CHOICE" in 1) break ;; 2) edit_volumes ;; 3) return 1 ;; esac
  done
}

choose_feature() {
  local setting="$1" label="$2" selected=0
  [[ "${!setting}" != false ]] || selected=1
  setup_menu "$(ui_text "是否启用 ${label}？" "Enable ${label}?")" "$selected" \
    "$(ui_text "启用" "Enable")" \
    "$(ui_text "关闭" "Disable")"
  if [[ "$MENU_CHOICE" == 1 ]]; then printf -v "$setting" true; else printf -v "$setting" false; fi
  if [[ "$setting" == ARTIFACTS_ENABLED ]]; then DL44_WIZARD_ARTIFACTS_ENABLED_EDITED=1; fi
}

deployment_card() {
  local data="$2"
  local -a cells
  dl26_resolve_wizard_images || die "$(ui_text "无法解析有效镜像或拉取策略设置。" "Could not resolve effective image or pull policy settings.")"
  case "$VOLUME_ACTION" in keep) data="on:${data}" ;; wipe) data="warn:${data}" ;; esac
  cells=("Compose" "$(tui_path "$DISPLAY_COMPOSE_FILE")" "$(ui_text "镜像" "Images")" "$DL26_RESOLVED_IMAGE_MEGA2")
  if [[ "$MODE" == megaui ]]; then cells+=("" "$DL26_RESOLVED_IMAGE_WEB"); fi
  if [[ -n "${DL26_RESOLVED_IMAGE_TAG:-}" ]]; then
    if [[ "${DL26_RESOLVED_DIGEST_STRIPPED:-0}" == 1 ]]; then
      cells+=("$(ui_text "全局标签" "Global tag")" "warn:${DL26_RESOLVED_IMAGE_TAG} ($(ui_text "覆盖标签并移除摘要" "overrides tags & strips @sha256 digests"))")
    else
      cells+=("$(ui_text "全局标签" "Global tag")" "${DL26_RESOLVED_IMAGE_TAG} ($(ui_text "覆盖镜像标签" "overrides image tags"))")
    fi
  fi
  cells+=("$(ui_text "拉取策略" "Pull policy")" "$DEPLOY_PULL_POLICY" "$(ui_text "数据" "Data")" "$data")
  if has_custom_volume_dirs; then
    cells+=("$(ui_text "目录" "Dirs")" "RustFS    $(volume_dir_label "$VOL_DIR_RUSTFS")"
      "" "Postgres  $(volume_dir_label "$VOL_DIR_POSTGRES")"
      "" "Redis     $(volume_dir_label "$VOL_DIR_REDIS")"
      "" "Mega2     $(volume_dir_label "$VOL_DIR_MEGA2")")
  fi
  if [[ "$MODE" == megaui ]]; then
    cells+=("$(ui_text "测试账号" "Test account")" "$(state_cell "${TEST_ACCOUNT_ENABLED:-false}" "$(test_account_summary)")")
  fi
  cells+=("Git SSH" "$(state_cell "${SSH_ENABLED:-false}" "$(ssh_summary)")")
  # Returning from a submenu without changes keeps the card already on screen.
  local signature="$1|$PROJECT|${cells[*]}"
  [[ "$signature" != "$TUI_CARD_SHOWN" ]] || return 0
  TUI_CARD_SHOWN=$signature
  tui_panel done "$1  ·  $PROJECT" "${cells[@]}"
}

deployment_step() {
  local source_arg="$1" desired="$1"
  tui_stepper 1
  if [[ -z "$desired" && -z "$PREPARED_SOURCE" ]]; then ask_deploy_mode; desired=$CHOSEN_MODE; fi
  if [[ -z "$desired" ]]; then desired=$PREPARED_SOURCE; fi
  while true; do
    if [[ "$PREPARED_SOURCE" != "$desired" ]]; then
      prepare_deployment "$desired"
      PREPARED_SOURCE=$desired
    fi
    local label="$(ui_text "Mega2 存储服务" "Mega2 storage")" data="$(ui_text "新建数据卷" "Create volumes")" app="$(ui_text "Cedar 管理员" "Cedar administrators")"
    if [[ "$MODE" == megaui ]]; then label="$(ui_text "Mega2 + MegaUI Web 工作区" "Mega2 + MegaUI Web workspace")"; app="$(ui_text "应用设置" "Application settings")"; fi
    case "$VOLUME_ACTION" in keep) data="$(ui_text "保留已有数据卷" "Keep existing volumes")" ;; wipe) data="$(ui_text "清空已有数据卷" "Wipe existing volumes")" ;; esac
    deployment_card "$label" "$data"
    local -a options
    options=("$(ui_text "逐项确认并继续" "Review each setting and continue")" "$(ui_text "调整镜像" "Edit images")" "$app" "$(ui_text "数据卷  ·  $data" "Volumes  ·  $data")")
    if [[ -z "$source_arg" ]]; then options+=("$(ui_text "重选部署内容" "Choose a different deployment")"); fi
    setup_menu "$(ui_text "部署设置" "Deployment settings")" 0 "${options[@]}"
    case "$MENU_CHOICE" in
      1)
        if ! confirm_deployment_settings; then continue; fi
        choose_oci
        choose_feature ARTIFACTS_ENABLED "$(ui_text "Artifact 存储（仓库制品上传与下载）" "Artifact storage (repository uploads and downloads)")"
        WIZARD_STEP=2
        return ;;
      2) edit_images ;;
      3) edit_application ;;
      4) edit_volumes ;;
      5)
        ask_deploy_mode
        if [[ "$CHOSEN_MODE" != "$desired" ]]; then
          setup_menu "$(ui_text "切换部署内容将放弃本项目的未应用设置" "Changing the deployment will discard its pending settings")" 0 \
            "$(ui_text "保留当前设置" "Keep current settings")" \
            "$(ui_text "切换部署内容" "Change deployment")"
          if [[ "$MENU_CHOICE" == 2 ]]; then desired=$CHOSEN_MODE; fi
        fi ;;
    esac
  done
}

access_step() {
  PORT_SSH=""
  GW_SSH=""
  tui_stepper 2
  ask_access
  if [[ "$WIZARD_STEP" != 3 ]]; then return; fi
  assign_ports
  if [[ "$ACCESS" == external ]]; then choose_gateway_ports; fi
  if dl25_validate_ports 2>"$TMP_DIR/dl25-ports.err"; then :; else
    local dl25_rc=$?
    cat "$TMP_DIR/dl25-ports.err" >&2
    dl06_die_code "$dl25_rc" \
      "端口角色校验失败，检测到冲突或越界端口。" \
      "Port role validation failed due to a conflict or out-of-range port."
  fi
  tui_say "$T_GREEN" "◇" "$(ui_text "端口可用" "Ports available")  ${T_DIM}$(port_summary)${T_RESET}"
}

port_summary() {
  local -a parts=()
  local joined="" part
  [[ -z "${PORT_MEGA2:-}" ]] || parts+=("mega2 ${PORT_MEGA2}")
  if [[ "$MODE" == megaui ]]; then
    [[ -z "${PORT_WEB:-}" ]] || parts+=("$(ui_text "网页" "web") ${PORT_WEB}")
    [[ -z "${PORT_COLLAB:-}" ]] || parts+=("$(ui_text "协作" "collab") ${PORT_COLLAB}")
  fi
  if [[ "$PLATFORM" == linux ]]; then
    [[ -z "${PORT_POSTGRES:-}" ]] || parts+=("postgres ${PORT_POSTGRES}")
    [[ -z "${PORT_REDIS:-}" ]] || parts+=("redis ${PORT_REDIS}")
    [[ -z "${PORT_RUSTFS:-}" ]] || parts+=("rustfs ${PORT_RUSTFS}")
  fi
  if [[ "$ACCESS" == external ]]; then
    parts+=("$(ui_text "对外" "public") HTTPS ${GW_WEB:+${GW_WEB}/}${GW_GIT}/${GW_S3}${GW_SSH:+ · SSH ${GW_SSH}}")
  elif [[ -n "${PORT_SSH:-}" ]]; then
    parts+=("ssh ${PORT_SSH}")
  fi
  for part in ${parts[@]+"${parts[@]}"}; do
    joined="${joined:+${joined} · }${part}"
  done
  printf '%s' "$joined"
}

review_step() {
  local action="$(ui_text "开始安装" "Start installation")" selected=0 data="$(ui_text "新建" "Create")" host="${DOMAIN:-$BIND_IP}"
  case "$VOLUME_ACTION" in keep) data="$(ui_text "保留" "Keep")" ;; wipe) data="$(ui_text "清空并重建" "Wipe and recreate")" ;; esac
  if [[ "$RECREATE" == 1 ]]; then action="$(ui_text "确认重建现有容器" "Confirm recreation of existing containers")"; selected=4; fi
  if [[ "$VOLUME_ACTION" == wipe ]]; then action="!$(ui_text "确认清空数据并安装" "Confirm wipe and install")"; selected=4; fi
  tui_stepper 3
  local oci artifacts
  local -a cells
  if [[ "$OCI_ENABLED" == true ]]; then
    oci="on:$(ui_text "启用（Git/API 端口的 /v2/）· 单层上限 $(size_label "$OCI_MAX_UPLOAD")" "enabled (/v2/ on the Git/API port) · layer limit $(size_label "$OCI_MAX_UPLOAD")")"
  else
    oci="off:$(ui_text "关闭" "disabled")"
  fi
  if [[ "$ARTIFACTS_ENABLED" == true ]]; then
    artifacts="on:$(ui_text "启用" "enabled")"
  else
    artifacts="off:$(ui_text "关闭（保留已有数据）" "disabled (existing data retained)")"
  fi
  case "$VOLUME_ACTION" in keep) data="on:${data}" ;; wipe) data="warn:${data}" ;; esac
  cells=("$(ui_text "项目" "Project")" "$PROJECT" "$(ui_text "数据卷" "Volumes")" "$data")
  if has_custom_volume_dirs; then
    cells+=("$(ui_text "卷目录" "Volume dirs")" "RustFS=$(volume_dir_label "$VOL_DIR_RUSTFS")"
      "" "Postgres=$(volume_dir_label "$VOL_DIR_POSTGRES")"
      "" "Redis=$(volume_dir_label "$VOL_DIR_REDIS")"
      "" "Mega2=$(volume_dir_label "$VOL_DIR_MEGA2")")
  fi
  cells+=("OCI Registry" "$oci" "$(ui_text "Artifact 存储" "Artifact storage")" "$artifacts")
  if [[ "$MODE" == megaui ]]; then
    cells+=("$(ui_text "测试账号" "Test account")" "$(state_cell "${TEST_ACCOUNT_ENABLED:-false}" "$(test_account_summary)")")
  fi
  cells+=("Git SSH" "$(state_cell "${SSH_ENABLED:-false}" "$(ssh_summary)")" "#$(ui_text "访问地址" "Addresses")" "")
  if [[ "$ACCESS" == external ]]; then
    cells+=("$(ui_text "入口" "Access")" "Nginx HTTPS  ·  $BIND_IP")
    if [[ "$MODE" == megaui ]]; then cells+=("$(ui_text "网页" "Web")" "url:https://${host}:${GW_WEB}"); fi
    cells+=("Git/API" "url:https://${host}:${GW_GIT}" "$(ui_text "对象" "Objects")" "url:https://${host}:${GW_S3}")
    if [[ "${SSH_ENABLED:-false}" == true && -n "${GW_SSH:-}" ]]; then cells+=("SSH" "url:ssh://git@${host}:${GW_SSH}/project"); fi
    if [[ -n "$DOMAIN" ]]; then
      cells+=("DNS / hosts" "$(ui_text "${DOMAIN} → ${BIND_IP}（需自行配置）" "${DOMAIN} → ${BIND_IP} (configure on clients)")")
    fi
    if [[ "$(dl29_preview_tls_mode)" == "custom" ]]; then
      cells+=("$(ui_text "证书" "Certificate")" "$(ui_text "自备证书，客户端使用系统信任或指定 CA" "supplied certificate; clients use system trust or the specified CA")")
    else
      cells+=("$(ui_text "证书" "Certificate")" "$(ui_text "本地 CA 签发，客户端需要信任 CA" "issued by the local CA, which clients must trust")")
    fi
  else
    cells+=("$(ui_text "入口" "Access")" "$(ui_text "仅此设备" "this device only")")
    if [[ "$MODE" == megaui ]] && dl83_role_endpoint_active "ports.web" "${PORT_WEB:-}"; then
      cells+=("$(ui_text "网页" "Web")" "url:http://127.0.0.1:${PORT_WEB}")
    fi
    cells+=("Git/API" "url:http://127.0.0.1:${PORT_MEGA2}")
    if [[ "${SSH_ENABLED:-false}" == true && -n "${PORT_SSH:-}" ]]; then cells+=("SSH" "url:ssh://git@127.0.0.1:${PORT_SSH}/project"); fi
  fi
  tui_panel done "$(ui_text "安装摘要" "Installation summary")" "${cells[@]}"
  setup_menu "$(ui_text "应用这些设置？" "Apply these settings?")" "$selected" "$action" \
    "$(ui_text "返回访问方式" "Back to access settings")" \
    "$(ui_text "返回部署内容" "Back to deployment settings")" \
    "$(ui_text "查看配置明细" "View configuration details")" \
    "$(ui_text "退出" "Quit")"
  case "$MENU_CHOICE" in
    1) WIZARD_STEP=complete ;;
    2) WIZARD_STEP=2 ;;
    3) WIZARD_STEP=1 ;;
    4) print_details ;;
    5) quit_clean "$(ui_text "已取消安装。" "Installation canceled.")" ;;
  esac
}

run_wizard() {
  local PREPARED_SOURCE="" WIZARD_STEP=1
  while [[ "$WIZARD_STEP" != complete ]]; do
    case "$WIZARD_STEP" in
      1) deployment_step "$1" ;;
      2) access_step ;;
      3) review_step ;;
    esac
  done
}

main() {
  reset_runtime_state
  DL26_WIZARD_IMAGE_MEGA2_EDITED=0
  DL26_WIZARD_IMAGE_WEB_EDITED=0
  DL26_WIZARD_IMAGE_DBINIT_EDITED=0
  DL26_WIZARD_IMAGE_COLLAB_EDITED=0
  DL26_WIZARD_IMAGE_NGINX_EDITED=0
  DL26_WIZARD_PULL_EDITED=0
  DL44_WIZARD_OCI_ENABLED_EDITED=0
  DL44_WIZARD_OCI_MAX_UPLOAD_EDITED=0
  DL44_WIZARD_ARTIFACTS_ENABLED_EDITED=0
  DL44_ACCESS_SELECTED=0
  DL44_OCI_MAX_UPLOAD_FROM_ENV=0
  DL28_WIZARD_SITE_NAME_EDITED=0
  DL28_WIZARD_EMAIL_EDITED=0
  DL28_WIZARD_ADMIN_EMAILS_EDITED=0
  DL28_WIZARD_GOOGLE_EDITED=0
  DL28_WIZARD_GITHUB_EDITED=0
  DL28_WIZARD_AI_EDITED=0
  DL28_WIZARD_SEEDED_SITE_NAME=""
  DL28_WIZARD_SEEDED_EMAIL_PROVIDER=""
  DL28_WIZARD_SEEDED_EMAIL_FROM=""
  DL28_WIZARD_SEEDED_ADMIN_EMAILS=""
  DL28_WIZARD_SEEDED_SMTP_HOST=""
  DL28_WIZARD_SEEDED_SMTP_PORT=""
  DL28_WIZARD_SEEDED_SMTP_USER=""
  DL28_WIZARD_SEEDED_SMTP_PASS=""
  DL28_WIZARD_SEEDED_RESEND_KEY=""
  DL28_WIZARD_SEEDED_GOOGLE_ID=""
  DL28_WIZARD_SEEDED_GOOGLE_SECRET=""
  DL28_WIZARD_SEEDED_GITHUB_ID=""
  DL28_WIZARD_SEEDED_GITHUB_SECRET=""
  DL28_WIZARD_SEEDED_AI_BASE=""
  DL28_WIZARD_SEEDED_AI_KEY=""
  DL28_WIZARD_SEEDED_AI_MODEL=""
  DL28_SAVED_SITE_NAME=""
  DL28_SAVED_EMAIL_PROVIDER=""
  DL28_SAVED_EMAIL_FROM=""
  DL28_SAVED_ADMIN_EMAILS=""
  DL28_SAVED_SMTP_HOST=""
  DL28_SAVED_SMTP_PORT=""
  DL28_SAVED_SMTP_USER=""
  DL28_SAVED_SMTP_PASS=""
  DL28_SAVED_RESEND_KEY=""
  DL28_SAVED_GOOGLE_ID=""
  DL28_SAVED_GOOGLE_SECRET=""
  DL28_SAVED_GITHUB_ID=""
  DL28_SAVED_GITHUB_SECRET=""
  DL28_SAVED_AI_BASE=""
  DL28_SAVED_AI_KEY=""
  DL28_SAVED_AI_MODEL=""
  DL28_SAVED_FEISHU_APP_ID=""
  DL28_SAVED_FEISHU_APP_SECRET=""
  DL28_SAVED_FEISHU_OTP_KEY=""
  DL44_WIZARD_SEEDED_OCI_ENABLED=""
  DL44_WIZARD_SEEDED_ARTIFACTS_ENABLED=""
  DL44_WIZARD_SEEDED_OCI_MAX_UPLOAD=""
  DL26_WIZARD_SEEDED_IMAGE_MEGA2=""
  DL26_WIZARD_SEEDED_IMAGE_WEB=""
  DL26_WIZARD_SEEDED_IMAGE_DBINIT=""
  DL26_WIZARD_SEEDED_IMAGE_COLLAB=""
  DL26_WIZARD_SEEDED_GATEWAY_IMAGE=""
  DL26_WIZARD_SEEDED_PULL=""
  DL26_WIZARD_IMAGE_TAG=""
  DL26_WIZARD_IMAGE_TAG_ACTIVE=0
  DL26_WIZARD_SEEDED_DIGEST_SERVICES=""
  DL26_RESOLVED_IMAGE_MEGA2=""
  DL26_RESOLVED_IMAGE_WEB=""
  DL26_RESOLVED_IMAGE_DBINIT=""
  DL26_RESOLVED_IMAGE_COLLAB=""
  DL26_RESOLVED_GATEWAY_IMAGE=""
  DL26_RESOLVED_IMAGE_TAG=""
  DL26_RESOLVED_TAG_OVERRIDDEN=0
  DL26_RESOLVED_DIGEST_STRIPPED=0
  DL26_RESOLVED_DIGEST_SERVICES=""
  DL26_BUILDER_ENV_RESET=0
  DL26_CALLER_DL_IMAGE_MEGA2=""
  DL26_CALLER_DL_IMAGE_WEB=""
  DL26_CALLER_DL_IMAGE_DBINIT=""
  DL26_CALLER_DL_IMAGE_COLLAB=""
  DL26_CALLER_DL_IMAGE_NGINX=""
  DL26_CALLER_DL_IMAGE_GATEWAY=""
  DL44_CALLER_DL_OCI_ENABLED=""
  DL44_CALLER_DL_ARTIFACTS_ENABLED=""
  DL44_CALLER_DL_OCI_MAX_UPLOAD=""
  DL28_CALLER_DL_SITE_NAME=""
  DL28_CALLER_DL_EMAIL_PROVIDER=""
  DL28_CALLER_DL_EMAIL_FROM=""
  DL28_CALLER_DL_ADMIN_EMAILS=""
  DL28_CALLER_DL_SMTP_HOST=""
  DL28_CALLER_DL_SMTP_PORT=""
  DL28_CALLER_DL_SMTP_USER=""
  DL28_CALLER_DL_SMTP_PASS=""
  DL28_CALLER_DL_RESEND_KEY=""
  DL28_CALLER_DL_GOOGLE_ID=""
  DL28_CALLER_DL_GOOGLE_SECRET=""
  DL28_CALLER_DL_GITHUB_ID=""
  DL28_CALLER_DL_GITHUB_SECRET=""
  DL28_CALLER_DL_AI_BASE=""
  DL28_CALLER_DL_AI_KEY=""
  DL28_CALLER_DL_AI_MODEL=""
  DLWB_OVERRIDE_FILE=""
  DL26_PUBLISH_PENDING=0
  DL26_PUBLISH_TRAPS_ARMED=0
  DL26_OVERRIDE_SNAP_READY=0
  DL26_PUBLISH_STAGE_TMP=""
  DL26_PUBLISH_SAVED_UMASK=""
  DL26_PUBLISH_SAVED_INT_TRAP=""
  DL26_PUBLISH_SAVED_TERM_TRAP=""
  DL26_PUBLISH_SAVED_EXIT_TRAP=""
  trap cleanup_tmp EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  make_py_runtime
  open_wizard_terminal
  tui_init
  trap tui_interrupted INT
  tui_intro
  case "${MEGA2_DEPLOY_LANG:-}" in
    en|zh) ;;
    "")
      command -v python3 >/dev/null || die "需要 Python 3 / Python 3 is required."
      setup_menu "选择语言 / Select language" 0 "简体中文" "English"
      if [[ "$MENU_CHOICE" == 2 ]]; then MEGA2_DEPLOY_LANG=en; else MEGA2_DEPLOY_LANG=zh; fi ;;
    *) die "MEGA2_DEPLOY_LANG 必须为 zh 或 en / expected zh or en." ;;
  esac
  export MEGA2_DEPLOY_LANG
  ui_note "本地部署向导 · 三步完成配置并安装" "Local deployment wizard · configure and install in three steps"
  make_tmp
  DEPLOY_PULL_POLICY=${MEGA2_DEPLOY_PULL_POLICY:-always}
  case "$DEPLOY_PULL_POLICY" in
    always|missing|never) ;;
    *) die "$(ui_text "MEGA2_DEPLOY_PULL_POLICY 必须为 always、missing 或 never。" "MEGA2_DEPLOY_PULL_POLICY must be always, missing or never.")" ;;
  esac
  check_host
  resolve_state_dir
  run_wizard "${1:-}"
  apply_stack --probe-ports
}

# DL-06: single-source scope resolution, legacy default upgrade adoption,
# preflight validation, merged-final label verification, and Orb DNS probe.

dl06_die_code() {
  local code="$1"
  local zh="$2"
  local en="$3"
  tui_task_end fail
  tui_flush
  printf '%s\n%s■%s  %s\n' "$(tui_bar)" "$T_RED" "$T_RESET" "$(ui_text "错误：$zh" "Error: $en")" >&2
  if [[ "${TUI_LOG_KEPT:-0}" == 1 && -n "${TUI_LOG:-}" ]]; then
    printf '%s  %s%s%s\n' "$(tui_bar)" "$T_DIM" "$(ui_text "完整日志：${TUI_LOG}" "Full log: ${TUI_LOG}")" "$T_RESET" >&2
  fi
  exit "$code"
}

dl06_resolve_scope() {
  local -a args
  local raw="" line="" key="" val="" rc=0
  args=(resolve-scope --cwd "$PWD" --home "${HOME:-}")
  if [[ -n "${DL_DEPLOY_DIR_CLI:-}" ]]; then args+=(--cli-dir "$DL_DEPLOY_DIR_CLI"); fi
  if [[ -n "${MEGA2_DEPLOY_DIR+x}" && -n "${MEGA2_DEPLOY_DIR:-}" ]]; then args+=(--env-dir "$MEGA2_DEPLOY_DIR"); fi
  if [[ -n "${DL_CONFIGURED_DIR:-}" ]]; then args+=(--cfg-dir "$DL_CONFIGURED_DIR"); fi
  if [[ -n "${STATE_DIR:-}" ]]; then args+=(--state-dir "$STATE_DIR"); fi
  if [[ -n "${DL_PROJECT:-}" ]]; then args+=(--cli-project "$DL_PROJECT"); fi
  if [[ -n "${DL_CONFIGURED_PROJECT:-}" ]]; then args+=(--cfg-project "$DL_CONFIGURED_PROJECT"); fi
  if raw=$(dl06_run_compose_gen "${args[@]}"); then :; else
    rc=$?
    return "$rc"
  fi
  DL43_ORB_PROJECT=""
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    key="${line%%=*}"
    val="${line#*=}"
    case "$key" in
      DEPLOY_DIR|PROJECT|AUTHORITY_ROOT|DL06_SCOPE_SOURCE|DL06_PROJECT_SOURCE)
        printf -v "$key" '%s' "$val"
        ;;
    esac
  done <<< "$raw"
  STATE_DIR="$DEPLOY_DIR"
  return 0
}

dl06_run_compose_gen() {
  dl_ensure_modules
  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/compose_gen.py" "$@"
}

dl06_docker_is_filter_oblivious() {
  command -v docker >/dev/null 2>&1 || return 1
  local sentinel="dl06-filter-probe-$$" s_ids="" s_vls=""
  s_ids=$(docker ps -aq --filter "label=com.docker.compose.project=${sentinel}" 2>/dev/null || true)
  [[ -z "$s_ids" ]] || return 0
  s_vls=$(docker volume ls -q --filter "label=com.docker.compose.project=${sentinel}" 2>/dev/null || true)
  [[ -z "$s_vls" ]] || return 0
  return 1
}

dl06_project_has_state() {
  local proj="$1" use_docker="${2:-1}" ids="" vls="" volume="" sec=""
  [[ -n "$proj" ]] || return 1
  sec="${DEPLOY_DIR}/secrets/${proj}"
  if [[ -f "$sec/deploy-local.compose.yml" || -f "$sec/scope-labels.yml" || -f "$sec/gateway.json" || -f "$sec/test-account.json" || -f "$sec/ca/ca.crt" || -f "$sec/.mega2-scope.json" ]]; then
    return 0
  fi
  if [[ "$use_docker" == 1 ]] && command -v docker >/dev/null 2>&1; then
    ids=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" 2>/dev/null || true)
    [[ -z "$ids" ]] || return 0
    vls=$(docker volume ls -q --filter "label=com.docker.compose.project=${proj}" 2>/dev/null || true)
    [[ -z "$vls" ]] || return 0
    for volume in mega2-postgres mega2-redis mega2-rustfs mega2-data; do
      if docker volume inspect "${proj}_${volume}" >/dev/null 2>&1; then
        return 0
      fi
    done
  fi
  return 1
}

dl06_project_stack_mode() {
  local proj="$1" use_docker="${2:-1}" sec="${DEPLOY_DIR}/secrets/${1}" disk_mode="unknown" cids=""
  if [[ -d "$sec" ]]; then
    disk_mode=$(dl06_run_compose_gen detect-stack-mode "$sec" 2>/dev/null || printf 'unknown\n')
    if [[ "$disk_mode" == "megaui" || "$disk_mode" == "storage" ]]; then
      printf '%s\n' "$disk_mode"
      return 0
    fi
  fi
  if [[ "$use_docker" == 1 ]] && command -v docker >/dev/null 2>&1; then
    cids=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" --filter "label=com.docker.compose.service=megaui-next" 2>/dev/null || true)
    [[ -z "$cids" ]] && cids=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" --filter "label=com.docker.compose.service=website-next" 2>/dev/null || true)
    [[ -z "$cids" ]] && cids=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" --filter "label=com.docker.compose.service=megaui-collab" 2>/dev/null || true)
    [[ -z "$cids" ]] && cids=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" --filter "label=com.docker.compose.service=website-db-init" 2>/dev/null || true)
    if [[ -n "$cids" ]]; then
      printf '%s\n' "megaui"
      return 0
    fi
  fi
  case "$proj" in
    mega2-megaui-linux|mega2-megaui-macos) printf '%s\n' "megaui"; return 0 ;;
    mega2-linux|mega2-macos) printf '%s\n' "storage"; return 0 ;;
  esac
  if [[ "$use_docker" == 1 ]] && command -v docker >/dev/null 2>&1; then
    cids=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" --filter "label=com.docker.compose.service=mega2" 2>/dev/null || true)
    if [[ -n "$cids" ]]; then
      printf '%s\n' "storage"
      return 0
    fi
  fi
  printf '%s\n' "unknown"
}

dl43_sanitize_err() {
  local err_file="$1"
  [[ -n "$err_file" && -f "$err_file" ]] || return 0
  tr '\r\n\t' '   ' <"$err_file" 2>/dev/null | tr -s ' ' | sed 's/^ //; s/ $//' | cut -c1-240 || true
}

dl43_docker_rustfs_container() {
  local proj="$1" use_docker="${2:-1}" cname="" rf_out="" rf_ok=0 rf_rc=0 rf_err="" rf_err_file="" attempt=0 line="" occ_name="" rest="" occ_proj="" occ_svc="" occ_oneoff="" seen_names="" match_count=0 match_list=""
  [[ "$use_docker" == 1 ]] || return 0
  command -v docker >/dev/null 2>&1 || return 0
  rf_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-rf-err.XXXXXX")
  for attempt in 1 2; do
    rf_out=""
    if rf_out=$(docker ps -a --filter "label=com.docker.compose.project=${proj}" --filter "label=com.docker.compose.service=rustfs" --format '{{.Names}}|{{.Label "com.docker.compose.oneoff"}}' 2>"$rf_err_file"); then
      rf_ok=1
      break
    else
      rf_rc=$?
    fi
  done
  if [[ "$rf_ok" == 1 ]]; then
    while IFS= read -r line; do
      [[ -n "$line" ]] || continue
      if [[ "$line" == *"|"* ]]; then
        occ_name="${line%%|*}"
        occ_oneoff="${line#*|}"
        occ_oneoff="${occ_oneoff%%|*}"
      else
        occ_name="$line"
        occ_oneoff=""
      fi
      occ_name="${occ_name#/}"
      [[ "$occ_oneoff" == "<no value>" ]] && occ_oneoff=""
      [[ "$(dl43_lower "$occ_oneoff")" == "true" ]] && continue
      if [[ -n "$occ_name" ]]; then
        case "$seen_names" in
          *"|NAME|${occ_name}|END|"*) ;;
          *)
            seen_names="${seen_names}|NAME|${occ_name}|END|"
            match_count=$((match_count + 1))
            if [[ -z "$cname" ]]; then
              cname="$occ_name"
              match_list="$occ_name"
            else
              match_list="${match_list}, ${occ_name}"
            fi
            ;;
        esac
      fi
    done <<< "$rf_out"
    rm -f "$rf_err_file" 2>/dev/null || true
    if [[ "$match_count" -gt 1 ]]; then
      printf 'ambiguous regular rustfs containers for %s (%s); remove the stale container(s) before retrying\n' "$proj" "$match_list" >&2
      return 3
    fi
    [[ -n "$cname" ]] && printf '%s\n' "$cname"
    return 0
  fi
  for attempt in 1 2; do
    rf_out=""
    if rf_out=$(docker ps -a --format '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.oneoff"}}' 2>"$rf_err_file"); then
      rf_ok=1
      break
    else
      rf_rc=$?
    fi
  done
  if [[ "$rf_ok" == 1 ]]; then
    while IFS= read -r line; do
      [[ "$line" == *"|"* ]] || continue
      occ_name="${line%%|*}"
      rest="${line#*|}"
      [[ "$rest" == *"|"* ]] || continue
      occ_proj="${rest%%|*}"
      rest="${rest#*|}"
      if [[ "$rest" == *"|"* ]]; then
        occ_svc="${rest%%|*}"
        occ_oneoff="${rest#*|}"
        occ_oneoff="${occ_oneoff%%|*}"
      else
        occ_svc="$rest"
        occ_oneoff=""
      fi
      occ_name="${occ_name#/}"
      [[ "$occ_proj" == "<no value>" ]] && occ_proj=""
      [[ "$occ_svc" == "<no value>" ]] && occ_svc=""
      [[ "$occ_oneoff" == "<no value>" ]] && occ_oneoff=""
      [[ "$(dl43_lower "$occ_oneoff")" == "true" ]] && continue
      if [[ -n "$occ_name" && "$occ_proj" == "$proj" && "$occ_svc" == "rustfs" ]]; then
        case "$seen_names" in
          *"|NAME|${occ_name}|END|"*) ;;
          *)
            seen_names="${seen_names}|NAME|${occ_name}|END|"
            match_count=$((match_count + 1))
            if [[ -z "$cname" ]]; then
              cname="$occ_name"
              match_list="$occ_name"
            else
              match_list="${match_list}, ${occ_name}"
            fi
            ;;
        esac
      fi
    done <<< "$rf_out"
    rm -f "$rf_err_file" 2>/dev/null || true
    if [[ "$match_count" -gt 1 ]]; then
      printf 'ambiguous regular rustfs containers for %s (%s); remove the stale container(s) before retrying\n' "$proj" "$match_list" >&2
      return 3
    fi
    [[ -n "$cname" ]] && printf '%s\n' "$cname"
    return 0
  fi
  rf_err=$(dl43_sanitize_err "$rf_err_file")
  rm -f "$rf_err_file" 2>/dev/null || true
  printf 'docker ps -a rustfs lookup failed for %s (exit %s)%s\n' "$proj" "$rf_rc" "${rf_err:+: $rf_err}" >&2
  return 3
}

dl43_lower() {
  printf '%s' "$1" | tr '[:upper:]' '[:lower:]'
}

dl43_emit_error_json() {
  python3 -I -B -c 'import json,sys; sys.stderr.write(json.dumps({"error":{"code":sys.argv[1],"message":sys.argv[2]}}, ensure_ascii=False, sort_keys=True) + "\n")' "$1" "$2"
}

dl43_docker_container_occupants() {
  local cname="$1" use_docker="${2:-1}" target_lower="" ps_out="" ps_ok=0 ps_rc=0 ps_err="" attempt=0 ps_err_file="" line="" occ_name="" rest="" occ_proj="" occ_svc="" occ_oneoff="" info="" rec="" seen_recs=""
  [[ "$use_docker" == 1 && -n "$cname" ]] || return 0
  command -v docker >/dev/null 2>&1 || return 0
  target_lower=$(dl43_lower "$cname")
  ps_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-ps-err.XXXXXX")
  for attempt in 1 2; do
    ps_out=""
    if ps_out=$(docker ps -a --format '{{.Names}}|{{.Label "com.docker.compose.project"}}|{{.Label "com.docker.compose.service"}}|{{.Label "com.docker.compose.oneoff"}}' 2>"$ps_err_file"); then
      ps_ok=1
      break
    else
      ps_rc=$?
    fi
  done
  if [[ "$ps_ok" != 1 ]]; then
    ps_err=$(tr '\r\n\t' '   ' <"$ps_err_file" 2>/dev/null | tr -s ' ' | sed 's/^ //; s/ $//' | cut -c1-240 || true)
    rm -f "$ps_err_file" 2>/dev/null || true
    printf 'docker ps -a inventory failed (exit %s)%s\n' "$ps_rc" "${ps_err:+: $ps_err}" >&2
    return 3
  fi
  rm -f "$ps_err_file" 2>/dev/null || true
  if [[ -n "$ps_out" ]]; then
    while IFS= read -r line; do
      [[ "$line" == *"|"* ]] || continue
      occ_name="${line%%|*}"
      rest="${line#*|}"
      [[ "$rest" == *"|"* ]] || continue
      occ_proj="${rest%%|*}"
      rest="${rest#*|}"
      if [[ "$rest" == *"|"* ]]; then
        occ_svc="${rest%%|*}"
        occ_oneoff="${rest#*|}"
        occ_oneoff="${occ_oneoff%%|*}"
      else
        occ_svc="$rest"
        occ_oneoff=""
      fi
      occ_name="${occ_name#/}"
      [[ "$occ_proj" == "<no value>" ]] && occ_proj=""
      [[ "$occ_svc" == "<no value>" ]] && occ_svc=""
      [[ "$occ_oneoff" == "<no value>" ]] && occ_oneoff=""
      if [[ "$(dl43_lower "$occ_oneoff")" == "true" ]]; then
        occ_oneoff="true"
      else
        occ_oneoff=""
      fi
      if [[ -n "$occ_name" && "$(dl43_lower "$occ_name")" == "$target_lower" ]]; then
        rec="${occ_name}|${occ_proj}|${occ_svc}|${occ_oneoff}"
        case "$seen_recs" in
          *"|REC|${rec}|END|"*) ;;
          *)
            seen_recs="${seen_recs}|REC|${rec}|END|"
            printf '%s\n' "$rec"
            ;;
        esac
      fi
    done <<< "$ps_out"
  fi
  info=$(docker inspect --format '{{.Name}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{index .Config.Labels "com.docker.compose.oneoff"}}' "$cname" 2>/dev/null | head -n 1 || true)
  [[ -n "$info" ]] || return 0
  if [[ "$info" == *"|"* ]]; then
    occ_name="${info%%|*}"
    rest="${info#*|}"
    [[ "$rest" == *"|"* ]] || return 0
    occ_proj="${rest%%|*}"
    rest="${rest#*|}"
    if [[ "$rest" == *"|"* ]]; then
      occ_svc="${rest%%|*}"
      occ_oneoff="${rest#*|}"
      occ_oneoff="${occ_oneoff%%|*}"
    else
      occ_svc="$rest"
      occ_oneoff=""
    fi
    occ_name="${occ_name#/}"
    [[ "$occ_proj" == "<no value>" ]] && occ_proj=""
    [[ "$occ_svc" == "<no value>" ]] && occ_svc=""
    [[ "$occ_oneoff" == "<no value>" ]] && occ_oneoff=""
    if [[ "$(dl43_lower "$occ_oneoff")" == "true" ]]; then
      occ_oneoff="true"
    else
      occ_oneoff=""
    fi
    [[ -n "$occ_name" ]] || occ_name="$cname"
    rec="${occ_name}|${occ_proj}|${occ_svc}|${occ_oneoff}"
    case "$seen_recs" in
      *"|REC|${rec}|END|"*) ;;
      *) printf '%s\n' "$rec" ;;
    esac
    return 0
  fi
  case "$info" in
    "<no value>"|*" "*) return 0 ;;
  esac
  if [[ "$info" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
    rec="${cname}|${info}|rustfs|"
    case "$seen_recs" in
      *"|REC|${rec}|END|"*) ;;
      *) printf '%s\n' "$rec" ;;
    esac
  fi
  return 0
}

dl43_docker_mega2_rustfs_owner() {
  local use_docker="${1:-1}" occs="" occ_rc=0 ps_aq_out="" err_file="" line="" occ_name="" rest="" occ_proj="" occ_svc="" occ_oneoff="" first_proj=""
  err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-m2-err.XXXXXX")
  if occs=$(dl43_docker_container_occupants "mega2-rustfs" "$use_docker" 2>"$err_file"); then
    rm -f "$err_file" 2>/dev/null || true
  else
    occ_rc=$?
    if ps_aq_out=$(docker ps -aq 2>/dev/null) && [[ -z "$ps_aq_out" ]]; then
      rm -f "$err_file" 2>/dev/null || true
      return 0
    fi
    cat "$err_file" >&2
    rm -f "$err_file" 2>/dev/null || true
    return "$occ_rc"
  fi
  [[ -n "$occs" ]] || return 0
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    occ_name="${line%%|*}"
    rest="${line#*|}"
    occ_proj="${rest%%|*}"
    rest="${rest#*|}"
    if [[ "$rest" == *"|"* ]]; then
      occ_svc="${rest%%|*}"
      occ_oneoff="${rest#*|}"
    else
      occ_svc="$rest"
      occ_oneoff=""
    fi
    if [[ -n "$occ_proj" && "$occ_svc" == "rustfs" && "$occ_proj" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
      if [[ "$occ_proj" != "mega2" ]]; then
        printf '%s\n' "$occ_proj"
        return 0
      fi
      [[ -n "$first_proj" ]] || first_proj="$occ_proj"
    fi
  done <<< "$occs"
  [[ -n "$first_proj" ]] && printf '%s\n' "$first_proj"
  return 0
}

dl43_recorded_orb_project() {
  local proj="$1"
  [[ -n "$proj" && -n "${DEPLOY_DIR:-}" && -f "${DEPLOY_DIR}/secrets/${proj}/scope-labels.yml" ]] || return 0
  dl06_run_compose_gen recorded-orb-project "${DEPLOY_DIR}/secrets/${proj}" 2>/dev/null || true
}

dl43_recorded_orb_container() {
  local proj="$1" rec=""
  [[ -n "$proj" && -n "${DEPLOY_DIR:-}" && -f "${DEPLOY_DIR}/secrets/${proj}/scope-labels.yml" ]] || return 0
  rec=$(dl06_run_compose_gen recorded-orb-container "${DEPLOY_DIR}/secrets/${proj}" 2>/dev/null || true)
  case "$rec" in
    set:*)
      printf '%s\n' "${rec#set:}"
      ;;
  esac
  return 0
}

dl43_project_has_state_checked() {
  local proj="$1" use_docker="${2:-1}" sec="" err_file="" err_msg="" rc=0 out="" line="" volume=""
  [[ -n "$proj" ]] || return 1
  sec="${DEPLOY_DIR}/secrets/${proj}"
  if [[ -f "$sec/deploy-local.compose.yml" || -f "$sec/scope-labels.yml" || -f "$sec/gateway.json" || -f "$sec/test-account.json" || -f "$sec/ca/ca.crt" || -f "$sec/.mega2-scope.json" ]]; then
    return 0
  fi
  [[ "$use_docker" == 1 ]] || return 1
  command -v docker >/dev/null 2>&1 || return 1
  err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-st-err.XXXXXX")
  if out=$(docker ps -aq --filter "label=com.docker.compose.project=${proj}" 2>"$err_file"); then
    if [[ -n "$out" ]]; then
      rm -f "$err_file" 2>/dev/null || true
      return 0
    fi
  else
    rc=$?
    err_msg=$(dl43_sanitize_err "$err_file")
    rm -f "$err_file" 2>/dev/null || true
    printf 'docker ps -aq state lookup failed for %s (exit %s)%s\n' "$proj" "$rc" "${err_msg:+: $err_msg}" >&2
    return 3
  fi
  if out=$(docker volume ls -q --filter "label=com.docker.compose.project=${proj}" 2>"$err_file"); then
    if [[ -n "$out" ]]; then
      rm -f "$err_file" 2>/dev/null || true
      return 0
    fi
  else
    rc=$?
    err_msg=$(dl43_sanitize_err "$err_file")
    rm -f "$err_file" 2>/dev/null || true
    printf 'docker volume ls filtered lookup failed for %s (exit %s)%s\n' "$proj" "$rc" "${err_msg:+: $err_msg}" >&2
    return 3
  fi
  if out=$(docker volume ls -q 2>"$err_file"); then
    while IFS= read -r line; do
      for volume in mega2-postgres mega2-redis mega2-rustfs mega2-data; do
        if [[ "$line" == "${proj}_${volume}" ]]; then
          rm -f "$err_file" 2>/dev/null || true
          return 0
        fi
      done
    done <<< "$out"
  else
    rc=$?
    err_msg=$(dl43_sanitize_err "$err_file")
    rm -f "$err_file" 2>/dev/null || true
    printf 'docker volume ls lookup failed for %s (exit %s)%s\n' "$proj" "$rc" "${err_msg:+: $err_msg}" >&2
    return 3
  fi
  rm -f "$err_file" 2>/dev/null || true
  return 1
}

dl43_project_orb_container() {
  local proj="$1" use_docker="${2:-1}" allow_empty_ps_aq="${3:-0}" check_live_even_if_recorded="${4:-0}" rec="" live="" live_rc=0 live_err_file="" ps_aq_out="" hs_rc=0
  [[ -n "$proj" ]] || return 0
  if [[ -n "${DEPLOY_DIR:-}" && -f "${DEPLOY_DIR}/secrets/${proj}/scope-labels.yml" ]]; then
    rec=$(dl06_run_compose_gen recorded-orb-container "${DEPLOY_DIR}/secrets/${proj}" 2>/dev/null || true)
    if [[ "$check_live_even_if_recorded" != 1 ]]; then
      case "$rec" in
        set:*)
          printf '%s\n' "${rec#set:}"
          return 0
          ;;
        absent)
          return 0
          ;;
      esac
    fi
  fi
  live_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-poc-err.XXXXXX")
  if live=$(dl43_docker_rustfs_container "$proj" "$use_docker" 2>"$live_err_file"); then
    rm -f "$live_err_file" 2>/dev/null || true
  else
    live_rc=$?
    if [[ "$allow_empty_ps_aq" == 1 ]] && ps_aq_out=$(docker ps -aq 2>/dev/null) && [[ -z "$ps_aq_out" ]]; then
      rm -f "$live_err_file" 2>/dev/null || true
      live=""
    else
      cat "$live_err_file" >&2
      rm -f "$live_err_file" 2>/dev/null || true
      return "$live_rc"
    fi
  fi
  case "$rec" in
    set:*)
      printf '%s\n' "${rec#set:}"
      return 0
      ;;
    absent)
      return 0
      ;;
  esac
  if [[ -n "$live" ]]; then
    printf '%s\n' "$live"
    return 0
  fi
  if dl43_project_has_state_checked "$proj" "$use_docker"; then
    hs_rc=0
  else
    hs_rc=$?
  fi
  if [[ "$hs_rc" == 3 ]]; then
    return 3
  fi
  if [[ "$hs_rc" == 0 ]]; then
    case "$proj" in
      mega2|mega2-macos|mega2-megaui-macos) printf 'mega2-rustfs\n' ;;
      *) printf '%s-rustfs\n' "$proj" ;;
    esac
  fi
  return 0
}

dl43_resolve_orb_project() {
  local scope_json="${1:-}" use_docker=1 self_rec="" self_orb="" self_saved_cname="" src_custom="" orb_proj="" target_cname="" target_lower="" self_lower="" occs="" occ="" occ_name="" occ_rest="" occ_proj="" occ_svc="" occ_oneoff="" occ_reason="" occ_action="" live_self_owned=0 regular_self_count=0 regular_self_names="" sib=""
  if [[ "${PLATFORM:-}" != "macos" ]]; then
    DL43_ORB_PROJECT="$PROJECT"
    return 0
  fi
  if dl06_docker_is_filter_oblivious; then
    use_docker=0
  fi
  local self_err_file="" self_err=""
  self_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-self-err.XXXXXX")
  if self_rec=$(dl43_project_orb_container "$PROJECT" "$use_docker" 0 1 2>"$self_err_file"); then
    rm -f "$self_err_file" 2>/dev/null || true
  else
    self_err=$(dl43_sanitize_err "$self_err_file")
    rm -f "$self_err_file" 2>/dev/null || true
    dl43_emit_error_json "ORB_CONTAINER_CHECK_FAILED" \
      "Could not determine existing macOS .orb.local RustFS container for project ${PROJECT}${self_err:+: $self_err}; refusing to continue before wiping or starting services."
    return 2
  fi
  self_orb=$(dl43_recorded_orb_project "$PROJECT")
  self_saved_cname=$(dl43_recorded_orb_container "$PROJECT")
  if [[ -n "$scope_json" && -f "$scope_json" ]]; then
    src_custom=$(dl06_run_compose_gen source-custom-orb-container "$scope_json" 2>/dev/null || true)
  fi
  case "$PROJECT" in
    mega2)
      orb_proj="mega2"
      ;;
    mega2-macos|mega2-megaui-macos)
      if [[ "$self_orb" == "mega2" ]]; then
        orb_proj="mega2"
      elif [[ "$self_orb" == "$PROJECT" ]]; then
        orb_proj="$PROJECT"
      elif [[ "$self_saved_cname" == "${PROJECT}-rustfs" ]]; then
        orb_proj="$PROJECT"
      elif [[ "$self_rec" == "${PROJECT}-rustfs" ]]; then
        if [[ -n "$src_custom" && "$(dl43_lower "$src_custom")" == "$(dl43_lower "${PROJECT}-rustfs")" ]]; then
          orb_proj="mega2"
        else
          orb_proj="$PROJECT"
        fi
      elif [[ -n "$self_rec" ]]; then
        orb_proj="mega2"
      elif [[ "${DL06_PROJECT_SOURCE:-}" == "legacy-default" ]]; then
        orb_proj="mega2"
      else
        orb_proj="$PROJECT"
      fi
      ;;
    *)
      orb_proj="$PROJECT"
      ;;
  esac
  if [[ -n "$scope_json" && -f "$scope_json" ]]; then
    target_cname=$(dl06_run_compose_gen target-orb-container "$scope_json" "$orb_proj" 2>/dev/null || true)
  else
    target_cname="${orb_proj}-rustfs"
  fi
  if [[ -n "$target_cname" ]]; then
    target_lower=$(dl43_lower "$target_cname")
    self_lower=$(dl43_lower "$self_rec")
    local occ_err_file="" occ_err="" occ_rc=0
    occ_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-occ-err.XXXXXX")
    if occs=$(dl43_docker_container_occupants "$target_cname" "$use_docker" 2>"$occ_err_file"); then
      rm -f "$occ_err_file" 2>/dev/null || true
    else
      occ_rc=$?
      occ_err=$(tr '\r\n\t' '   ' <"$occ_err_file" 2>/dev/null | tr -s ' ' | sed 's/^ //; s/ $//' | cut -c1-240 || true)
      rm -f "$occ_err_file" 2>/dev/null || true
      dl43_emit_error_json "ORB_CONTAINER_CHECK_FAILED" \
        "Could not list Docker containers to verify macOS .orb.local ownership for ${target_cname} (${target_lower}.orb.local)${occ_err:+: $occ_err}; refusing to continue before wiping or starting services."
      return 2
    fi
    if [[ -n "$occs" ]]; then
      while IFS= read -r occ; do
        [[ -n "$occ" ]] || continue
        occ_name="${occ%%|*}"
        occ_rest="${occ#*|}"
        occ_proj="${occ_rest%%|*}"
        occ_rest="${occ_rest#*|}"
        if [[ "$occ_rest" == *"|"* ]]; then
          occ_svc="${occ_rest%%|*}"
          occ_oneoff="${occ_rest#*|}"
        else
          occ_svc="$occ_rest"
          occ_oneoff=""
        fi
        if [[ "$occ_proj" == "$PROJECT" && "$occ_svc" == "rustfs" && "$occ_oneoff" != "true" ]]; then
          live_self_owned=1
          regular_self_count=$((regular_self_count + 1))
          if [[ -z "$regular_self_names" ]]; then
            regular_self_names="$occ_name"
          else
            regular_self_names="${regular_self_names}, ${occ_name}"
          fi
        else
          if [[ "$occ_oneoff" == "true" ]]; then
            if [[ -n "$occ_proj" ]]; then
              occ_reason="Compose one-off container ${occ_name} (project ${occ_proj}, service ${occ_svc:-unknown})"
            else
              occ_reason="Compose one-off container ${occ_name}"
            fi
            occ_action="remove that one-off container (for example: docker rm -f ${occ_name}) or choose a distinct deployment.project_name."
          elif [[ -z "$occ_proj" ]]; then
            occ_reason="standalone container ${occ_name} without a Compose project label"
            occ_action="remove that container or choose a distinct deployment.project_name."
          elif [[ "$occ_proj" == "$PROJECT" ]]; then
            occ_reason="container ${occ_name} belonging to service ${occ_svc:-unknown} of project ${PROJECT} (expected service rustfs)"
            occ_action="remove that container or choose a distinct deployment.project_name."
          else
            occ_reason="live project ${occ_proj} container ${occ_name}"
            occ_action="choose a distinct deployment.project_name or remove that container."
          fi
          dl43_emit_error_json "ORB_CONTAINER_CONFLICT" \
            "Container name ${target_cname} (${target_lower}.orb.local) is already occupied by ${occ_reason}; ${occ_action}"
          return 2
        fi
      done <<< "$occs"
      if [[ "$regular_self_count" -gt 1 ]]; then
        dl43_emit_error_json "ORB_CONTAINER_CHECK_FAILED" \
          "Ambiguous regular rustfs containers for project ${PROJECT} (${regular_self_names}); remove the stale container(s) before retrying."
        return 2
      fi
    fi
    local -a candidates=("mega2" "mega2-macos" "mega2-megaui-macos")
    local cand_dir="" seen="" sib_rec="" existing="" sib_inferred=""
    if [[ -n "${DEPLOY_DIR:-}" && -d "${DEPLOY_DIR}/secrets" ]]; then
      for cand_dir in "${DEPLOY_DIR}/secrets/"*; do
        [[ -d "$cand_dir" ]] || continue
        candidates+=("${cand_dir##*/}")
      done
    fi
    for sib in "${candidates[@]}"; do
      [[ -n "$sib" && "$sib" != "$PROJECT" ]] || continue
      case " $seen " in
        *" $sib "*) continue ;;
      esac
      seen="$seen $sib"
      case "$sib" in
        mega2|mega2-macos|mega2-megaui-macos) sib_inferred="mega2-rustfs" ;;
        *) sib_inferred="$(dl43_lower "${sib}-rustfs")" ;;
      esac
      sib_rec=$(dl43_recorded_orb_container "$sib")
      if [[ -n "$sib_rec" && "$(dl43_lower "$sib_rec")" == "$target_lower" ]]; then
        if [[ "$live_self_owned" == 1 || "$self_lower" == "$target_lower" ]]; then
          dl43_emit_error_json "ORB_CONTAINER_CONFLICT" \
            "Container name ${target_cname} (${target_lower}.orb.local) conflicts with project ${sib} (recorded in ${DEPLOY_DIR:-}/secrets/${sib}/scope-labels.yml as ${sib_rec}); cannot also assign ${target_cname} to project ${PROJECT}. Choose a distinct deployment.project_name to keep both stacks; because project ${PROJECT} already holds a matching claim on ${target_cname}, moving aside ${DEPLOY_DIR:-}/secrets/${sib}/scope-labels.yml clears ${sib}'s recorded claim without deleting data or volumes (any remaining container using ${target_cname} still blocks until removed)."
        elif [[ "$target_lower" != "$sib_inferred" ]]; then
          dl43_emit_error_json "ORB_CONTAINER_CONFLICT" \
            "Container name ${target_cname} (${target_lower}.orb.local) conflicts with project ${sib} (recorded in ${DEPLOY_DIR:-}/secrets/${sib}/scope-labels.yml as ${sib_rec}); cannot also assign ${target_cname} to project ${PROJECT}. Choose a distinct deployment.project_name to keep both stacks; if project ${sib} is retired, moving aside ${DEPLOY_DIR:-}/secrets/${sib}/scope-labels.yml clears its recorded custom claim without deleting data or volumes (residual state only infers ${sib_inferred}; any remaining container using ${target_cname} still blocks until removed)."
        else
          dl43_emit_error_json "ORB_CONTAINER_CONFLICT" \
            "Container name ${target_cname} (${target_lower}.orb.local) conflicts with project ${sib} (recorded in ${DEPLOY_DIR:-}/secrets/${sib}/scope-labels.yml as ${sib_rec}); cannot also assign ${target_cname} to project ${PROJECT}. Choose a distinct deployment.project_name to keep both stacks without touching ${sib}'s data; if project ${sib} is retired and no longer needed, move ${DEPLOY_DIR:-}/secrets/${sib} outside ${DEPLOY_DIR:-}/secrets/ (moving only scope-labels.yml leaves files such as deploy-local.compose.yml that still infer ${sib_inferred}) and, only after backing up any needed data, remove ${sib}'s obsolete containers/volumes before retrying."
        fi
        return 2
      fi
      if [[ "$live_self_owned" == 0 && "$self_lower" != "$target_lower" ]]; then
        local ex_err_file="" ex_err=""
        ex_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-ex-err.XXXXXX")
        if existing=$(dl43_project_orb_container "$sib" "$use_docker" 0 2>"$ex_err_file"); then
          rm -f "$ex_err_file" 2>/dev/null || true
        else
          ex_err=$(dl43_sanitize_err "$ex_err_file")
          rm -f "$ex_err_file" 2>/dev/null || true
          dl43_emit_error_json "ORB_CONTAINER_CHECK_FAILED" \
            "Could not determine existing macOS .orb.local RustFS container for project ${sib}${ex_err:+: $ex_err}; refusing to continue before wiping or starting services."
          return 2
        fi
        if [[ -n "$existing" && "$(dl43_lower "$existing")" == "$target_lower" ]]; then
          dl43_emit_error_json "ORB_CONTAINER_CONFLICT" \
            "Container name ${target_cname} (${target_lower}.orb.local) is already owned by project ${sib} (inferred as ${existing} from existing state); cannot also assign ${target_cname} to project ${PROJECT}. Choose a distinct deployment.project_name to keep both stacks without touching ${sib}'s data; if project ${sib} is retired and no longer needed, move ${DEPLOY_DIR:-}/secrets/${sib} outside ${DEPLOY_DIR:-}/secrets/ (including any deploy-local.compose.yml) and, only after backing up any needed data, remove ${sib}'s obsolete containers/volumes before retrying."
          return 2
        fi
      fi
    done
  fi
  DL43_ORB_PROJECT="$orb_proj"
  return 0
}

dl06_adopt_legacy_default_project() {
  DL06_ADOPT_ERR_CODE=""
  local use_docker=1 has_legacy=0 has_unified=0 legacy_mode="unknown" unified_mode="unknown" existing_mode="unknown"
  if dl06_docker_is_filter_oblivious; then
    use_docker=0
  fi
  if [[ "${DL06_PROJECT_SOURCE:-default}" != "default" ]]; then
    if dl06_project_has_state "$PROJECT" "$use_docker"; then
      existing_mode=$(dl06_project_stack_mode "$PROJECT" "$use_docker")
      if [[ -n "${MODE:-}" && "$existing_mode" != "unknown" && "$existing_mode" != "$MODE" ]]; then
        DL06_ADOPT_ERR_CODE="STACK_MODE_MISMATCH"
        printf '{"error":{"code":"STACK_MODE_MISMATCH","message":"Project %s holds stack mode %s, which conflicts with %s. Set a distinct deployment.project_name in %s/deploy-state.json or select a matching stack (a separate MEGA2_DEPLOY_DIR also requires a distinct deployment.project_name)."}}\n' \
          "$PROJECT" "$existing_mode" "$MODE" "$DEPLOY_DIR" >&2
        return 2
      fi
    fi
    return 0
  fi
  [[ "${PROJECT:-mega2}" == "mega2" ]] || return 0
  [[ -n "${COMPOSE_YAML_NAME:-}" && "$COMPOSE_YAML_NAME" != "mega2" ]] || return 0
  dl06_project_has_state "$COMPOSE_YAML_NAME" "$use_docker" && has_legacy=1
  dl06_project_has_state "mega2" "$use_docker" && has_unified=1
  if [[ "$has_legacy" == 1 ]]; then
    legacy_mode=$(dl06_project_stack_mode "$COMPOSE_YAML_NAME" "$use_docker")
  fi
  if [[ "$has_unified" == 1 ]]; then
    unified_mode=$(dl06_project_stack_mode "mega2" "$use_docker")
  fi
  if [[ "$has_legacy" == 0 && "$has_unified" == 0 ]]; then
    if [[ "${PLATFORM:-}" == "macos" ]]; then
      local sib_leg="" live_owner=""
      case "$COMPOSE_YAML_NAME" in
        mega2-macos) sib_leg="mega2-megaui-macos" ;;
        mega2-megaui-macos) sib_leg="mega2-macos" ;;
      esac
      if [[ -n "$sib_leg" ]]; then
        local sib_cname="" sib_err_file="" sib_err=""
        sib_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-sib-err.XXXXXX")
        if sib_cname=$(dl43_project_orb_container "$sib_leg" "$use_docker" 1 2>"$sib_err_file"); then
          rm -f "$sib_err_file" 2>/dev/null || true
        else
          sib_err=$(dl43_sanitize_err "$sib_err_file")
          rm -f "$sib_err_file" 2>/dev/null || true
          DL06_ADOPT_ERR_CODE="ORB_CONTAINER_CHECK_FAILED"
          dl43_emit_error_json "ORB_CONTAINER_CHECK_FAILED" \
            "Could not determine existing macOS .orb.local RustFS container for project ${sib_leg}${sib_err:+: $sib_err}; refusing to continue."
          return 2
        fi
        if [[ "$(dl43_lower "$sib_cname")" == "mega2-rustfs" ]]; then
          PROJECT="$COMPOSE_YAML_NAME"
          AUTHORITY_ROOT="${DEPLOY_DIR}/secrets/${PROJECT}"
          DL06_PROJECT_SOURCE="mode-isolated"
          return 0
        fi
      fi
      local lo_err_file="" lo_err=""
      lo_err_file=$(mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl43-lo-err.XXXXXX")
      if live_owner=$(dl43_docker_mega2_rustfs_owner "$use_docker" 2>"$lo_err_file"); then
        rm -f "$lo_err_file" 2>/dev/null || true
      else
        lo_err=$(tr '\r\n\t' '   ' <"$lo_err_file" 2>/dev/null | tr -s ' ' | sed 's/^ //; s/ $//' | cut -c1-240 || true)
        rm -f "$lo_err_file" 2>/dev/null || true
        DL06_ADOPT_ERR_CODE="ORB_CONTAINER_CHECK_FAILED"
        dl43_emit_error_json "ORB_CONTAINER_CHECK_FAILED" \
          "Could not list Docker containers to check existing mega2-rustfs ownership${lo_err:+: $lo_err}; refusing to continue."
        return 2
      fi
      if [[ -n "$live_owner" && "$live_owner" != "mega2" ]]; then
        PROJECT="$COMPOSE_YAML_NAME"
        AUTHORITY_ROOT="${DEPLOY_DIR}/secrets/${PROJECT}"
        DL06_PROJECT_SOURCE="mode-isolated"
        return 0
      fi
    fi
    return 0
  fi
  if [[ "$has_legacy" == 0 && "$has_unified" == 1 ]]; then
    if [[ -n "${MODE:-}" && "$unified_mode" == "$MODE" ]]; then
      return 0
    fi
    if [[ -n "${MODE:-}" && "$unified_mode" != "unknown" && "$unified_mode" != "$MODE" ]]; then
      PROJECT="$COMPOSE_YAML_NAME"
      AUTHORITY_ROOT="${DEPLOY_DIR}/secrets/${PROJECT}"
      DL06_PROJECT_SOURCE="mode-isolated"
      return 0
    fi
    DL06_ADOPT_ERR_CODE="AMBIGUOUS_LEGACY_PROJECT"
    printf '{"error":{"code":"AMBIGUOUS_LEGACY_PROJECT","message":"Existing state for mega2 has unknown stack mode; set deployment.project_name explicitly in %s/deploy-state.json."}}\n' \
      "$DEPLOY_DIR" >&2
    return 2
  fi
  if [[ "$has_legacy" == 1 && "$has_unified" == 0 ]]; then
    if [[ -n "${MODE:-}" && "$legacy_mode" == "$MODE" ]]; then
      PROJECT="$COMPOSE_YAML_NAME"
      AUTHORITY_ROOT="${DEPLOY_DIR}/secrets/${PROJECT}"
      DL06_PROJECT_SOURCE="legacy-default"
      return 0
    fi
    if [[ -n "${MODE:-}" && "$legacy_mode" != "unknown" && "$legacy_mode" != "$MODE" ]]; then
      return 0
    fi
    DL06_ADOPT_ERR_CODE="AMBIGUOUS_LEGACY_PROJECT"
    printf '{"error":{"code":"AMBIGUOUS_LEGACY_PROJECT","message":"Existing state for legacy project %s has unknown stack mode; set deployment.project_name explicitly in %s/deploy-state.json."}}\n' \
      "$COMPOSE_YAML_NAME" "$DEPLOY_DIR" >&2
    return 2
  fi
  # Both legacy and unified projects have existing state: validate both modes explicitly.
  if [[ -n "${MODE:-}" && "$legacy_mode" == "$MODE" && "$unified_mode" != "unknown" && "$unified_mode" != "$MODE" ]]; then
    PROJECT="$COMPOSE_YAML_NAME"
    AUTHORITY_ROOT="${DEPLOY_DIR}/secrets/${PROJECT}"
    DL06_PROJECT_SOURCE="legacy-default"
    return 0
  fi
  if [[ -n "${MODE:-}" && "$legacy_mode" != "unknown" && "$legacy_mode" != "$MODE" && "$unified_mode" == "$MODE" ]]; then
    return 0
  fi
  if [[ -n "${MODE:-}" && "$legacy_mode" != "unknown" && "$legacy_mode" != "$MODE" && "$unified_mode" != "unknown" && "$unified_mode" != "$MODE" ]]; then
    DL06_ADOPT_ERR_CODE="STACK_MODE_MISMATCH"
    printf '{"error":{"code":"STACK_MODE_MISMATCH","message":"Both %s (%s) and mega2 (%s) hold a conflicting stack mode against %s. Set a distinct deployment.project_name in %s/deploy-state.json or select a matching stack (a separate MEGA2_DEPLOY_DIR also requires a distinct deployment.project_name)."}}\n' \
      "$COMPOSE_YAML_NAME" "$legacy_mode" "$unified_mode" "$MODE" "$DEPLOY_DIR" >&2
    return 2
  fi
  DL06_ADOPT_ERR_CODE="AMBIGUOUS_LEGACY_PROJECT"
  printf '{"error":{"code":"AMBIGUOUS_LEGACY_PROJECT","message":"Existing state found across %s (mode=%s) and mega2 (mode=%s); set deployment.project_name explicitly in %s/deploy-state.json."}}\n' \
    "$COMPOSE_YAML_NAME" "$legacy_mode" "$unified_mode" "$DEPLOY_DIR" >&2
  return 2
}

dl06_build_bind_args() {
  local subcmd="$1"
  DL06_BIND_ARGS=("$subcmd" "$AUTHORITY_ROOT" "$PROJECT")
  if [[ "${DL45_DRY_RUN:-0}" == 1 ]]; then
    DL06_BIND_ARGS+=(--dry-run)
  fi
  if [[ -n "${PLATFORM:-}" ]]; then
    DL06_BIND_ARGS+=(--platform "$PLATFORM")
  fi
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${FINAL_COMPOSE_FILE:-}" ]]; then
    DL06_BIND_ARGS+=(--pending-compose-file "$FINAL_COMPOSE_FILE")
  fi
  [[ -n "${VOL_DIR_POSTGRES:-}" ]] && DL06_BIND_ARGS+=("postgres=${VOL_DIR_POSTGRES}")
  [[ -n "${VOL_DIR_REDIS:-}" ]] && DL06_BIND_ARGS+=("redis=${VOL_DIR_REDIS}")
  [[ -n "${VOL_DIR_RUSTFS:-}" ]] && DL06_BIND_ARGS+=("rustfs=${VOL_DIR_RUSTFS}")
  [[ -n "${VOL_DIR_MEGA2:-}" ]] && DL06_BIND_ARGS+=("mega2=${VOL_DIR_MEGA2}")
  return 0
}

dl06_validate_scope_evidence() {
  dl06_build_bind_args validate-scope
  dl06_run_compose_gen "${DL06_BIND_ARGS[@]}"
}

dl06_stamp_scope_labels() {
  local labels_file="$TMP_DIR/dl06-labels.yml"
  DL06_LABELS_FILE=""
  DL43_ORB_PROJECT=""
  dl28_run_stderr_to_log --fallback-stderr docker_compose config --format json >"$TMP_DIR/dl06-scope.json" || return 1
  dl43_resolve_orb_project "$TMP_DIR/dl06-scope.json" || return $?
  local -a cmd=(labels-override "$TMP_DIR/dl06-scope.json" "$PROJECT" "$AUTHORITY_ROOT" "$labels_file")
  [[ -n "${PLATFORM:-}" ]] && cmd+=(--platform "$PLATFORM")
  [[ -n "${DL43_ORB_PROJECT:-}" ]] && cmd+=(--orb-project "$DL43_ORB_PROJECT")
  if [[ "${VOLUME_ACTION:-keep}" != wipe && "${MEGA2_TLS_DRY_RUN:-0}" != 1 && "${DL45_DRY_RUN:-0}" != 1 ]] && command -v docker >/dev/null 2>&1; then
    local adopt_out="" pair=""
    adopt_out=$(run_python_code 'import json, os, subprocess, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
project = sys.argv[2]
canon_root = os.path.realpath(os.path.abspath(sys.argv[3]))
endpoint = sys.argv[4]
raw_nets = cfg.get("networks") or {"default": {}}
base = ["docker"] + (["--host", endpoint] if endpoint else [])
for net_key, body in raw_nets.items():
    ext = body.get("external") if isinstance(body, dict) else False
    if ext is True or (isinstance(ext, dict) and bool(ext)):
        continue
    net_name = (body.get("name") if isinstance(body, dict) else None) or f"{project}_{net_key}"
    try:
        proc = subprocess.run(
            base + ["network", "inspect", net_name, "--format", "{{json .Labels}}"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=15,
        )
    except Exception:
        continue
    if proc.returncode != 0:
        continue
    try:
        labels = json.loads(proc.stdout) or {}
    except Exception:
        continue
    if labels.get("com.docker.compose.project") != project or labels.get("com.docker.compose.network") != net_key:
        continue
    if labels.get("com.mega2.project") != project or labels.get("com.mega2.authority_root") != canon_root:
        print(f"{net_key}={net_name}")
' "$TMP_DIR/dl06-scope.json" "$PROJECT" "$AUTHORITY_ROOT" "${ENGINE_ENDPOINT:-}" 2>/dev/null) || adopt_out=""
    while IFS= read -r pair; do
      [[ -n "$pair" ]] && cmd+=(--adopt-existing-network "$pair")
    done <<<"$adopt_out"
  fi
  dl06_run_compose_gen "${cmd[@]}" || return $?
  DL06_LABELS_FILE="$labels_file"
}

dl06_verify_final_labels() {
  local final_json="${1:-$TMP_DIR/final.json}"
  if [[ -z "${DL43_ORB_PROJECT:-}" ]]; then
    dl43_resolve_orb_project "${TMP_DIR:-}/dl06-scope.json" || return $?
  fi
  local -a cmd=(verify-final "$final_json" "$PROJECT" "$AUTHORITY_ROOT")
  [[ -n "${TMP_DIR:-}" && -f "$TMP_DIR/dl06-scope.json" ]] && cmd+=(--source "$TMP_DIR/dl06-scope.json")
  [[ -n "${PLATFORM:-}" ]] && cmd+=(--platform "$PLATFORM")
  [[ -n "${DL43_ORB_PROJECT:-}" ]] && cmd+=(--orb-project "$DL43_ORB_PROJECT")
  dl06_run_compose_gen "${cmd[@]}"
}

dl25_emit_ports() {
  if [[ -n "${1:-}" ]]; then
    dl06_run_compose_gen emit-ports "$1"
  else
    dl06_run_compose_gen emit-ports
  fi
}

dlwb_state_file() {
  printf '%s' "$TMP_DIR/dlwb-state.json"
}

dl26_validate_restart_policy() {
  local policy="${1:-${DL_RESTART_POLICY:-unless-stopped}}"
  case "$policy" in
    no|on-failure|always|unless-stopped) return 0 ;;
    *)
      printf '%s\n' '{"error":{"code":"INVALID_VALUE","message":"expected a restart policy"}}' >&2
      return 2
      ;;
  esac
}

dl26_restore_publish_traps() {
  [[ "${DL26_PUBLISH_TRAPS_ARMED:-0}" == 1 ]] || return 0
  DL26_PUBLISH_TRAPS_ARMED=0
  case "${DL26_PUBLISH_SAVED_INT_TRAP:-}" in
    *"'tui_interrupted'"*) trap tui_interrupted INT ;;
    *"'cleanup_tmp; exit 130'"*) trap 'cleanup_tmp; exit 130' INT ;;
    *"'exit 130'"*) trap 'exit 130' INT ;;
    *"''"*) trap '' INT ;;
    *) trap - INT ;;
  esac
  case "${DL26_PUBLISH_SAVED_TERM_TRAP:-}" in
    *"'cleanup_tmp; exit 143'"*) trap 'cleanup_tmp; exit 143' TERM ;;
    *"'exit 143'"*) trap 'exit 143' TERM ;;
    *"''"*) trap '' TERM ;;
    *) trap - TERM ;;
  esac
  case "${DL26_PUBLISH_SAVED_EXIT_TRAP:-}" in
    *"'cleanup_tmp'"*) trap cleanup_tmp EXIT ;;
    *"''"*) trap '' EXIT ;;
    *) trap - EXIT ;;
  esac
}

dl26_on_publish_signal() {
  local sig_rc="$1" sig_name="$2"
  trap '' INT TERM
  if [[ "${DL26_PUBLISH_PENDING:-0}" == 1 ]]; then
    DL26_PUBLISH_PENDING=0
    [[ -n "${DL26_PUBLISH_STAGE_TMP:-}" ]] && rm -f "$DL26_PUBLISH_STAGE_TMP" 2>/dev/null || true
    DL26_PUBLISH_STAGE_TMP=""
    if [[ -n "${DL26_PUBLISH_SAVED_UMASK:-}" ]]; then
      umask "$DL26_PUBLISH_SAVED_UMASK" 2>/dev/null || true
      DL26_PUBLISH_SAVED_UMASK=""
    fi
    dl26_restore_published_overrides || true
  fi
  dl26_restore_publish_traps
  if [[ "$sig_name" == INT && "${DL26_PUBLISH_SAVED_INT_TRAP:-}" == *tui_interrupted* ]]; then
    tui_interrupted
  fi
  exit "$sig_rc"
}

dl26_on_publish_exit() {
  local orig_rc=$?
  trap '' INT TERM
  if [[ "${DL26_PUBLISH_PENDING:-0}" == 1 ]]; then
    DL26_PUBLISH_PENDING=0
    [[ -n "${DL26_PUBLISH_STAGE_TMP:-}" ]] && rm -f "$DL26_PUBLISH_STAGE_TMP" 2>/dev/null || true
    DL26_PUBLISH_STAGE_TMP=""
    if [[ -n "${DL26_PUBLISH_SAVED_UMASK:-}" ]]; then
      umask "$DL26_PUBLISH_SAVED_UMASK" 2>/dev/null || true
      DL26_PUBLISH_SAVED_UMASK=""
    fi
    dl26_restore_published_overrides || true
  fi
  DL26_PUBLISH_TRAPS_ARMED=0
  case "${DL26_PUBLISH_SAVED_EXIT_TRAP:-}" in
    *"'cleanup_tmp'"*) cleanup_tmp ;;
  esac
  return "$orig_rc"
}

dl26_snapshot_published_file() {
  local src="$1" snap="$2" src_digest=""
  if [[ -e "$src" ]]; then
    if [[ -L "$src" || ! -f "$src" || ! -r "$src" ]]; then
      return 1
    fi
    cp -p "$src" "$snap" || return 1
    if ! src_digest=$(python3 -I -B -c '
import hashlib, os, stat, sys
src, snap = sys.argv[1:3]
def digest_regular(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError("not regular: " + path)
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest(), st.st_size
s_sha, s_sz = digest_regular(src)
p_sha, p_sz = digest_regular(snap)
if s_sha != p_sha or s_sz != p_sz:
    raise RuntimeError("snapshot copy mismatch")
print(f"{p_sha} {p_sz}")
' "$src" "$snap" 2>/dev/null); then
      rm -f "$snap" "${snap}.sha256" 2>/dev/null || true
      return 1
    fi
    printf '%s\n' "$src_digest" >"${snap}.sha256" || return 1
    printf 'present\n' >"${snap}.meta" || return 1
  else
    rm -f "$snap" "${snap}.sha256" 2>/dev/null || return 1
    printf 'absent\n' >"${snap}.meta" || return 1
  fi
}

dl26_restore_published_file() {
  local dest="$1" snap="$2" meta="" meta_file=""
  meta_file="${snap}.meta"
  if [[ -L "$meta_file" || ! -f "$meta_file" || ! -r "$meta_file" ]]; then
    printf 'dl26 rollback error: missing or unreadable snapshot marker %s (preserving %s)\n' "$meta_file" "$dest" >&2
    return 1
  fi
  if ! meta=$(cat "$meta_file" && printf x); then
    printf 'dl26 rollback error: failed to read snapshot marker %s (preserving %s)\n' "$meta_file" "$dest" >&2
    return 1
  fi
  case "$meta" in
    $'present\nx'|presentx)
      if [[ -L "$snap" || ! -f "$snap" || ! -r "$snap" ]]; then
        printf 'dl26 rollback error: missing or unreadable snapshot payload %s (preserving %s)\n' "$snap" "$dest" >&2
        return 1
      fi
      local sha_file="${snap}.sha256" exp_meta="" exp_sha="" exp_sz=""
      if [[ -e "$sha_file" || -L "$sha_file" || "${DL26_REQUIRE_SNAP_DIGEST:-0}" == 1 ]]; then
        if [[ -L "$sha_file" || ! -f "$sha_file" || ! -r "$sha_file" ]]; then
          printf 'dl26 rollback error: missing or unreadable snapshot digest %s (preserving %s)\n' "$sha_file" "$dest" >&2
          return 1
        fi
        if ! exp_meta=$(cat "$sha_file" && printf x); then
          printf 'dl26 rollback error: failed to read snapshot digest %s (preserving %s)\n' "$sha_file" "$dest" >&2
          return 1
        fi
        exp_meta="${exp_meta%x}"
        exp_meta="${exp_meta%$'\n'}"
        exp_sha="${exp_meta%% *}"
        exp_sz="${exp_meta#* }"
        if [[ ! "$exp_sha" =~ ^[0-9a-f]{64}$ || ! "$exp_sz" =~ ^[0-9]+$ || "$exp_meta" != "$exp_sha $exp_sz" ]]; then
          printf 'dl26 rollback error: invalid snapshot digest in %s (preserving %s)\n' "$sha_file" "$dest" >&2
          return 1
        fi
        if ! dl07_verify_file_digest "$snap" "$exp_sha" "$exp_sz"; then
          printf 'dl26 rollback error: snapshot digest/size mismatch for %s (preserving %s)\n' "$snap" "$dest" >&2
          return 1
        fi
      fi
      local dest_dir="" dest_base="" tmp_dest=""
      dest_dir=$(dirname "$dest")
      dest_base=$(basename "$dest")
      tmp_dest=$(mktemp "${dest_dir}/.${dest_base}.restore.XXXXXX") || {
        printf 'dl26 rollback error: failed to allocate staging file in %s for %s\n' "$dest_dir" "$dest" >&2
        return 1
      }
      if ! cp -p "$snap" "$tmp_dest" || ([[ "$dest" == "${GATEWAY_DIR:-}/"* || "$dest" == "${OVERRIDE_FILE:-}" ]] && ! chmod 600 "$tmp_dest") || ([[ -n "$exp_sha" ]] && ! dl07_verify_file_digest "$tmp_dest" "$exp_sha" "$exp_sz") || ! mv -f "$tmp_dest" "$dest"; then
        rm -f "$tmp_dest" 2>/dev/null || true
        printf 'dl26 rollback error: failed to restore %s from %s\n' "$dest" "$snap" >&2
        return 1
      fi
      ;;
    $'absent\nx'|absentx)
      if [[ -e "$dest" || -L "$dest" ]]; then
        rm -f "$dest" || {
          printf 'dl26 rollback error: failed to remove %s\n' "$dest" >&2
          return 1
        }
      fi
      ;;
    *)
      printf 'dl26 rollback error: invalid snapshot marker %q in %s (preserving %s)\n' "$meta" "$meta_file" "$dest" >&2
      return 1
      ;;
  esac
}

DL26_COMPOSE_BASE_LOCK_PATH=""
DL26_COMPOSE_BASE_LOCK_MODE=""
DL26_FINAL_COMPOSE_PUBLISHED=0
DL26_CACHED_BASE_COMPOSE_PATH=""
DL26_CACHED_BASE_COMPOSE_TARGET=""
DL26_CACHED_BASE_COMPOSE_ID=""
DL26_CACHED_BASE_COMPOSE_SHA256=""
DL26_VERIFIED_COMPOSE_FILE=""

reset_runtime_state() {
  TMP_DIR=""
  SCRIPT_RUNTIME_DIR=""
  TEST_SRV_PID=""
  LAST_PY_BG_PID=""
  DL_OWNED_TMP_DIR=""
  DL_OWNED_RUNTIME_DIR=""
  DL_RUNTIME_OWNER_PID=""
  DL_MODULES_READY=""
  DL_TRAPS_ARMED=0
  DL_DEFERRED_SIG=""
  TUI_SPIN_PID=""
  SECURE_TMP_BASE=""
  DL45_PREVIEW_DIR=""
  DL45_PREVIEW_PARENT=""
  DL45_PREVIEW_OWNER_PID=""
  DL45_RESOLVED_PATH=""
  CLEAN_PRIVATE=0
  DL_VERIFY_BATCH=0
  DL_VERIFY_FILES=()
  DL_VERIFY_WANTS=()
  dl26_release_compose_base_lock
  DL26_FINAL_COMPOSE_PUBLISHED=0
  DL26_CACHED_BASE_COMPOSE_PATH=""
  DL26_CACHED_BASE_COMPOSE_TARGET=""
  DL26_CACHED_BASE_COMPOSE_ID=""
  DL26_CACHED_BASE_COMPOSE_SHA256=""
  DL26_VERIFIED_COMPOSE_FILE=""
  DL26_REQUIRE_SNAP_DIGEST=0
  DL07_BACKUP_ARMED=0
  DL07_PUBLICATION_BACKED_UP=0
  DL07_PUBLICATION_COMMITTED=0
  DL86_TX_CA_OWNED=0
  DL86_TX_CA_DIR=""
  DL86_TX_CA_CERT_SHA=""
  DL86_TX_CA_KEY_SHA=""
  DL86_TX_TLS_OWNED=0
  DL86_TX_TLS_DIR=""
  DL86_TX_TLS_DIGESTS=""
  DL86_TX_GW_DIR=""
  DL07_IN_TRAP_RESTORE=0
  DL07_RESTORE_DEFERRED_SIG=""
}

_dl26_path_tool() {
  local mode="${1:-}"
  shift || true
  python3 -I -B -c '
import fcntl, hashlib, os, stat, sys
P = os.path
ex, sf, il, jn = P.exists, P.samefile, P.islink, P.join

def canonical_existing(path):
 real = P.realpath(path)
 if hasattr(fcntl, "F_GETPATH"):
  try:
   fd = os.open(real, os.O_RDONLY)
   try:
    raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\x00" * 1024)
    got = raw.split(b"\x00", 1)[0].decode("utf-8", errors="surrogateescape")
    if got and ex(got):
     return got
   finally:
    os.close(fd)
  except (OSError, ValueError):
   pass
 if not ex(real):
  return real
 hd, tl = P.splitdrive(real)
 cur = (hd + os.sep) if real.startswith(os.sep) else (hd or ".")
 for c in [p for p in tl.split(os.sep) if p]:
  cand = jn(cur, c)
  try:
   with os.scandir(cur) as it:
    ents = list(it)
   if any(e.name == c for e in ents):
    cur = cand
    continue
   cf, m = c.casefold(), None
   for e in ents:
    if e.name.casefold() == cf:
     try:
      if sf(e.path, cand):
       m = e.name
       break
     except OSError:
      pass
   cur = jn(cur, m if m is not None else c)
  except OSError:
   cur = cand
 return cur

def is_case_insensitive_dir(anc):
 if sys.platform == "darwin" and ex(anc):
  try:
   cs = os.pathconf(anc, 11)
   if cs in (0, 1):
    return cs == 0
  except (OSError, ValueError):
   pass
 try:
  dev = os.stat(anc).st_dev
 except OSError:
  return False
 cur = anc
 while True:
  par, nm = P.dirname(cur), P.basename(cur)
  if not nm or par == cur:
   break
  try:
   if os.stat(par).st_dev != dev:
    break
  except OSError:
   break
  alt_nm = nm.swapcase()
  if alt_nm != nm:
   alt = jn(par, alt_nm)
   try:
    if not il(cur) and not il(alt) and sf(cur, alt):
     return True
   except OSError:
    pass
  cur = par
 try:
  with os.scandir(anc) as it:
   for e in it:
    alt_nm = e.name.swapcase()
    if alt_nm == e.name:
     continue
    alt = jn(anc, alt_nm)
    try:
     st = e.stat(follow_symlinks=False)
     if (stat.S_ISDIR(st.st_mode) or (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)) and not il(alt) and sf(e.path, alt):
      return True
    except OSError:
     continue
 except OSError:
  pass
 return False

def canonical_dir(path):
 rem, cur = [], P.realpath(path)
 while not ex(cur):
  par = P.dirname(cur)
  if par == cur:
   break
  rem.append(P.basename(cur))
  cur = par
 anc = canonical_existing(cur) if ex(cur) else cur
 ci = is_case_insensitive_dir(anc)
 return (jn(anc, *[s.casefold() if ci else s for s in reversed(rem)]) if rem else anc), ci

mode = sys.argv[1]
if mode == "in-state-dir":
 t, s = sys.argv[2], sys.argv[3]
 if not t or not s or t.endswith("/"):
  sys.exit(1)
 sys.exit(0 if canonical_dir(P.dirname(P.abspath(t)))[0] == canonical_dir(P.abspath(s))[0] else 1)
elif mode == "lock-path":
 t = sys.argv[2]
 if not t or t.endswith("/"):
  sys.exit(1)
 ab = P.abspath(t)
 b = P.basename(ab)
 if not b:
  sys.exit(1)
 pr, ci = canonical_dir(P.dirname(ab))
 dig = hashlib.sha256((b.casefold() if ci else b).encode("utf-8")).hexdigest()[:16]
 print(jn(pr, f".dl26-compose-{dig}.lock"))
elif mode == "resolve-target":
 p = sys.argv[2]
 if not p or p.endswith("/") or not ex(p):
  sys.exit(1)
 real = canonical_existing(p)
 if il(real) or not P.isfile(real):
  sys.exit(1)
 print(real)
else:
 sys.exit(1)
' "$mode" "$@"
}

dl26_compose_base_in_state_dir() {
  local target="${1:-}"
  [[ -n "$target" && -n "${STATE_DIR:-}" ]] || return 1
  if [[ "$target" == */ ]]; then
    return 1
  fi
  _dl26_path_tool in-state-dir "$target" "$STATE_DIR" 2>/dev/null
}

dl26_compose_base_lock_path() {
  local target="${1:-}"
  [[ -n "$target" ]] || return 1
  _dl26_path_tool lock-path "$target"
}

dl26_release_compose_base_lock() {
  if [[ -n "${DL26_COMPOSE_BASE_LOCK_PATH:-}" ]]; then
    { exec 9<&-; } 2>/dev/null || true
  fi
  DL26_COMPOSE_BASE_LOCK_PATH=""
  DL26_COMPOSE_BASE_LOCK_MODE=""
  return 0
}

dl26_acquire_compose_base_lock() {
  local target="${1:-}" mode="${2:-}" create="${3:-1}" lock_path=""
  [[ -n "$target" ]] || return 1
  case "$mode" in
    exclusive|shared) ;;
    *) return 1 ;;
  esac
  case "$create" in
    0|1) ;;
    *) return 1 ;;
  esac
  if [[ "${DL45_DRY_RUN:-0}" == 1 || "${DRY_RUN:-0}" == 1 || "${PRINT_CONFIG:-0}" == 1 ]]; then
    create=0
  fi
  lock_path=$(dl26_compose_base_lock_path "$target") || return 1
  [[ -n "$lock_path" ]] || return 1

  if [[ "${DL26_COMPOSE_BASE_LOCK_PATH:-}" == "$lock_path" ]]; then
    if [[ "${DL26_COMPOSE_BASE_LOCK_MODE:-}" == "exclusive" || "${DL26_COMPOSE_BASE_LOCK_MODE:-}" == "$mode" ]]; then
      if python3 -I -B -c '
import os, stat, sys
p = sys.argv[1]
if os.path.islink(p):
    sys.exit(1)
lst = os.lstat(p)
fst = os.fstat(9)
if not (stat.S_ISREG(lst.st_mode) and stat.S_ISREG(fst.st_mode)):
    sys.exit(1)
if (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino):
    sys.exit(1)
' "$lock_path" 9>&9 2>/dev/null; then
        return 0
      fi
      dl26_release_compose_base_lock
    elif [[ "${DL26_COMPOSE_BASE_LOCK_MODE:-}" == "shared" && "$mode" == "exclusive" ]]; then
      if [[ -L "$lock_path" ]]; then
        dl26_release_compose_base_lock
        return 1
      fi
      if python3 -I -B -c '
import fcntl, os, stat, sys
p = sys.argv[1]
if os.path.islink(p):
    sys.exit(1)
lst = os.lstat(p)
fst = os.fstat(9)
if not (stat.S_ISREG(lst.st_mode) and stat.S_ISREG(fst.st_mode)):
    sys.exit(1)
if (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino):
    sys.exit(1)
fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
' "$lock_path" 9>&9 2>/dev/null; then
        DL26_COMPOSE_BASE_LOCK_MODE="exclusive"
        return 0
      fi
      dl26_release_compose_base_lock
      return 1
    fi
  elif [[ -n "${DL26_COMPOSE_BASE_LOCK_PATH:-}" ]]; then
    dl26_release_compose_base_lock
  fi

  if [[ -L "$lock_path" ]]; then
    return 1
  fi

  if [[ "$create" == 0 ]]; then
    if [[ ! -e "$lock_path" ]]; then
      return 0
    fi
    if [[ ! -f "$lock_path" ]]; then
      return 1
    fi
  else
    if ! (
      umask 077
      python3 -I -B -c '
import os, stat, sys
p = sys.argv[1]
parent = os.path.dirname(p)
os.makedirs(parent, mode=0o700, exist_ok=True)
if os.path.islink(p):
    sys.exit(1)
fd = os.open(p, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        sys.exit(1)
finally:
    os.close(fd)
' "$lock_path" 2>/dev/null
    ); then
      return 1
    fi
  fi

  if [[ -L "$lock_path" || ! -f "$lock_path" ]]; then
    return 1
  fi
  if ! { exec 9<"$lock_path"; } 2>/dev/null; then
    return 1
  fi
  if ! python3 -I -B -c '
import fcntl, os, stat, sys
p, mode = sys.argv[1], sys.argv[2]
if os.path.islink(p):
    sys.exit(1)
lst = os.lstat(p)
fst = os.fstat(9)
if not (stat.S_ISREG(lst.st_mode) and stat.S_ISREG(fst.st_mode)):
    sys.exit(1)
if (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino):
    sys.exit(1)
flag = fcntl.LOCK_EX if mode == "exclusive" else fcntl.LOCK_SH
fcntl.flock(9, flag | fcntl.LOCK_NB)
' "$lock_path" "$mode" 9>&9 2>/dev/null; then
    { exec 9<&-; } 2>/dev/null || true
    DL26_COMPOSE_BASE_LOCK_PATH=""
    DL26_COMPOSE_BASE_LOCK_MODE=""
    return 1
  fi
  DL26_COMPOSE_BASE_LOCK_PATH="$lock_path"
  DL26_COMPOSE_BASE_LOCK_MODE="$mode"
  return 0
}

dl26_file_identity() {
  local path="${1:-}"
  [[ -n "$path" && ! -L "$path" && -f "$path" ]] || return 1
  python3 -I -B -c '
import hashlib, os, stat, sys
p = sys.argv[1]
if os.path.islink(p):
    sys.exit(1)
flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
fd = os.open(p, flags)
try:
    lst = os.lstat(p)
    fst = os.fstat(fd)
    if not (stat.S_ISREG(lst.st_mode) and stat.S_ISREG(fst.st_mode)):
        sys.exit(1)
    if (lst.st_dev, lst.st_ino) != (fst.st_dev, fst.st_ino):
        sys.exit(1)
    h = hashlib.sha256()
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        h.update(chunk)
    print(f"{fst.st_dev}:{fst.st_ino}:{fst.st_size}:{h.hexdigest()}")
finally:
    os.close(fd)
' "$path"
}

dl26_resolve_base_compose_target() {
  local path="${1:-}" target=""
  [[ -n "$path" ]] || return 1
  target=$(_dl26_path_tool resolve-target "$path" 2>/dev/null) || return 1
  [[ -n "$target" && ! -L "$target" && -f "$target" ]] || return 1
  printf '%s\n' "$target"
}

dl26_base_compose_identity() {
  local path="${1:-}" target=""
  [[ -n "$path" ]] || return 1
  if [[ ! -e "$path" && ! -L "$path" ]]; then
    printf 'ABSENT\n'
    return 0
  fi
  if [[ -L "$path" ]]; then
    target=$(dl26_resolve_base_compose_target "$path") || return 1
    dl26_file_identity "$target"
    return $?
  fi
  dl26_file_identity "$path"
}

dl26_write_publish_marker() {
  local marker_path="${1:-}" prior_id="${2:-}" staged_id="${3:-}"
  [[ -n "$marker_path" && -n "$prior_id" && -n "$staged_id" ]] || return 1
  if [[ -L "$marker_path" ]]; then
    return 1
  fi
  if [[ "$prior_id" != "ABSENT" && ! "$prior_id" =~ ^[0-9]+:[0-9]+:[0-9]+:[0-9a-f]{64}$ ]]; then
    return 1
  fi
  if [[ ! "$staged_id" =~ ^[0-9]+:[0-9]+:[0-9]+:[0-9a-f]{64}$ ]]; then
    return 1
  fi
  printf 'prior=%s\nstaged=%s\n' "$prior_id" "$staged_id" >"$marker_path" || return 1
  [[ ! -L "$marker_path" && -f "$marker_path" && -r "$marker_path" && -s "$marker_path" ]] || return 1
  return 0
}

dl26_snapshot_published_overrides() {
  local snap_dir="${TMP_DIR}/dl26-override-snap"
  DL26_OVERRIDE_SNAP_READY=0
  DL26_FINAL_COMPOSE_PUBLISHED=0
  mkdir -p "$snap_dir" || return 1
  rm -f "${snap_dir}/final-compose.published" || return 1
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${FINAL_COMPOSE_FILE:-}" ]]; then
    dl26_acquire_compose_base_lock "${FINAL_COMPOSE_FILE}" exclusive 1 || return 1
    dl26_snapshot_published_file "${FINAL_COMPOSE_FILE}" "${snap_dir}/final-compose" || return 1
  fi
  dl26_snapshot_published_file "${OVERRIDE_FILE}" "${snap_dir}/override" || return 1
  dl26_snapshot_published_file "${GATEWAY_DIR}/scope-labels.yml" "${snap_dir}/scope-labels" || return 1
  dl26_snapshot_published_file "${GATEWAY_DIR}/dlwb-override.yml" "${snap_dir}/dlwb-override" || return 1
  if [[ -n "${OVERRIDE_FILE:-}" && "${OVERRIDE_FILE}" != "${GATEWAY_DIR}/override.yml" ]]; then
    dl26_snapshot_published_file "${GATEWAY_DIR}/override.yml" "${snap_dir}/override-alias" || return 1
  fi
  dl26_snapshot_published_file "${GATEWAY_DIR}/scope-override.yml" "${snap_dir}/scope-override" || return 1
  dl26_snapshot_published_file "${GATEWAY_DIR}/gateway.json" "${snap_dir}/gateway" || return 1
  DL26_OVERRIDE_SNAP_READY=1
  DL26_REQUIRE_SNAP_DIGEST=1
}

dl26_restore_published_overrides() {
  local snap_dir="${TMP_DIR}/dl26-override-snap"
  local rc=0 failed=""
  DL26_RETAINED_BACKUP_DIR=""
  [[ "${DL26_OVERRIDE_SNAP_READY:-0}" == 1 ]] || return 0
  if [[ -n "${DL26_PUBLISH_STAGE_TMP:-}" ]]; then
    rm -f "$DL26_PUBLISH_STAGE_TMP" 2>/dev/null || true
    DL26_PUBLISH_STAGE_TMP=""
  fi
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 && -n "${FINAL_COMPOSE_FILE:-}" ]]; then
    if [[ "${DL26_FINAL_COMPOSE_PUBLISHED:-0}" != 1 ]]; then
      : # Never armed for publication by this run; do not delete or overwrite FINAL_COMPOSE_FILE.
    else
      local pub_marker="${snap_dir}/final-compose.published"
      local marker_raw="" marker_line="" prior_id="" staged_id="" current_id="" marker_lines=0 marker_ok=1
      if [[ -L "$pub_marker" || ! -f "$pub_marker" || ! -r "$pub_marker" ]] || ! marker_raw=$(cat "$pub_marker" 2>/dev/null && printf x); then
        printf 'dl26 rollback error: missing or unreadable publication marker %s (preserving %s)\n' "$pub_marker" "${FINAL_COMPOSE_FILE}" >&2
        rc=1; failed="${failed:+${failed}, }${FINAL_COMPOSE_FILE}"
      else
        marker_raw="${marker_raw%x}"
        if [[ -z "$marker_raw" || "$marker_raw" != *$'\n' ]]; then
          marker_ok=0
        else
          while IFS= read -r marker_line || [[ -n "$marker_line" ]]; do
            marker_lines=$((marker_lines + 1))
            case "$marker_line" in
              prior=*)
                [[ -z "$prior_id" ]] || { marker_ok=0; break; }
                prior_id="${marker_line#prior=}"
                ;;
              staged=*)
                [[ -z "$staged_id" ]] || { marker_ok=0; break; }
                staged_id="${marker_line#staged=}"
                ;;
              *)
                marker_ok=0
                break
                ;;
            esac
          done <<< "${marker_raw%$'\n'}"
        fi
        if [[ "$marker_ok" != 1 || "$marker_lines" != 2 ]]; then
          marker_ok=0
        fi
        if [[ "$prior_id" != "ABSENT" && ! "$prior_id" =~ ^[0-9]+:[0-9]+:[0-9]+:[0-9a-f]{64}$ ]]; then
          marker_ok=0
        fi
        if [[ ! "$staged_id" =~ ^[0-9]+:[0-9]+:[0-9]+:[0-9a-f]{64}$ ]]; then
          marker_ok=0
        fi
        if [[ "$marker_ok" != 1 ]]; then
          printf 'dl26 rollback error: invalid publication marker %s (preserving %s)\n' "$pub_marker" "${FINAL_COMPOSE_FILE}" >&2
          rc=1; failed="${failed:+${failed}, }${FINAL_COMPOSE_FILE}"
        else
          if [[ ! -e "${FINAL_COMPOSE_FILE}" && ! -L "${FINAL_COMPOSE_FILE}" ]]; then
            current_id="ABSENT"
          else
            current_id=$(dl26_file_identity "${FINAL_COMPOSE_FILE}" 2>/dev/null || true)
          fi
          if [[ -n "$current_id" && "$current_id" == "$staged_id" ]]; then
            if ! dl26_restore_published_file "${FINAL_COMPOSE_FILE}" "${snap_dir}/final-compose"; then
              rc=1; failed="${failed:+${failed}, }${FINAL_COMPOSE_FILE}"
            fi
          elif [[ -n "$current_id" && "$current_id" == "$prior_id" ]]; then
            : # mv did not run yet (both ABSENT, or FINAL_COMPOSE_FILE still matches prior_id); clean no-op.
          else
            printf 'dl26 rollback warning: %s was modified out-of-band after publication; preserving newer file\n' "${FINAL_COMPOSE_FILE}" >&2
            rc=1; failed="${failed:+${failed}, }${FINAL_COMPOSE_FILE}"
          fi
        fi
      fi
    fi
  fi
  if ! dl26_restore_published_file "${OVERRIDE_FILE}" "${snap_dir}/override"; then
    rc=1; failed="${failed:+${failed}, }${OVERRIDE_FILE}"
  fi
  if ! dl26_restore_published_file "${GATEWAY_DIR}/scope-labels.yml" "${snap_dir}/scope-labels"; then
    rc=1; failed="${failed:+${failed}, }${GATEWAY_DIR}/scope-labels.yml"
  fi
  if ! dl26_restore_published_file "${GATEWAY_DIR}/dlwb-override.yml" "${snap_dir}/dlwb-override"; then
    rc=1; failed="${failed:+${failed}, }${GATEWAY_DIR}/dlwb-override.yml"
  fi
  if [[ -n "${OVERRIDE_FILE:-}" && "${OVERRIDE_FILE}" != "${GATEWAY_DIR}/override.yml" ]]; then
    if ! dl26_restore_published_file "${GATEWAY_DIR}/override.yml" "${snap_dir}/override-alias"; then
      rc=1; failed="${failed:+${failed}, }${GATEWAY_DIR}/override.yml"
    fi
  fi
  if ! dl26_restore_published_file "${GATEWAY_DIR}/scope-override.yml" "${snap_dir}/scope-override"; then
    rc=1; failed="${failed:+${failed}, }${GATEWAY_DIR}/scope-override.yml"
  fi
  if ! dl26_restore_published_file "${GATEWAY_DIR}/gateway.json" "${snap_dir}/gateway"; then
    rc=1; failed="${failed:+${failed}, }${GATEWAY_DIR}/gateway.json"
  fi
  if [[ "$rc" != 0 ]]; then
    local retained="" backup_dir="" cand="" tmp_owned="${DL_OWNED_TMP_DIR:-}"
    tmp_owned="${tmp_owned%/}"
    for cand in "${GATEWAY_DIR:-}" "${AUTHORITY_ROOT:-}" "${DEPLOY_DIR:-}" "${STATE_DIR:-}" "${SECURE_TMP_BASE:-${TMPDIR:-/tmp}}"; do
      cand="${cand%/}"
      [[ -n "$cand" && -d "$cand" && -w "$cand" ]] || continue
      if [[ -n "$tmp_owned" && ( "$cand" == "$tmp_owned" || "$cand" == "$tmp_owned/"* ) ]]; then
        continue
      fi
      if backup_dir=$(mktemp -d "${cand}/dl26-rollback-backup.XXXXXX" 2>/dev/null); then
        chmod 700 "$backup_dir" 2>/dev/null || true
        if cp -pR "${snap_dir}/." "${backup_dir}/" 2>/dev/null || python3 -I -B -c '
import os, shutil, sys
src, dst = sys.argv[1], sys.argv[2]
for name in os.listdir(src):
    s = os.path.join(src, name)
    d = os.path.join(dst, name)
    if os.path.isfile(s) and not os.path.islink(s):
        shutil.copy2(s, d)
        os.chmod(d, 0o600)
' "$snap_dir" "$backup_dir" 2>/dev/null; then
          retained="$backup_dir"
          break
        fi
        rm -rf "$backup_dir" 2>/dev/null || true
      fi
    done
    if [[ -z "$retained" && -d "$snap_dir" && ! -L "$snap_dir" ]]; then
      local snap_parent="" tmp_parent=""
      snap_parent="${TMP_DIR%/}"
      if [[ "$snap_parent" == */* ]]; then
        tmp_parent="${snap_parent%/*}"
        [[ -n "$tmp_parent" ]] || tmp_parent="/"
      fi
      for cand in "${GATEWAY_DIR:-}" "${AUTHORITY_ROOT:-}" "${DEPLOY_DIR:-}" "${STATE_DIR:-}" "${SECURE_TMP_BASE:-${TMPDIR:-/tmp}}" "$tmp_parent"; do
        [[ "$cand" == "/" ]] || cand="${cand%/}"
        [[ -n "$cand" && -d "$cand" && -w "$cand" ]] || continue
        if [[ -n "$tmp_owned" && ( "$cand" == "$tmp_owned" || "$cand" == "$tmp_owned/"* ) ]]; then
          continue
        fi
        if backup_dir=$(python3 -I -B -c '
import errno, os, secrets, sys
src, parent = sys.argv[1], sys.argv[2]
if not os.path.isdir(src) or os.path.islink(src):
    sys.exit(1)
os.chmod(src, 0o700)
for _ in range(16):
    dst = os.path.join(parent, "dl26-rollback-backup." + secrets.token_hex(8))
    if os.path.lexists(dst):
        continue
    try:
        os.rename(src, dst)
        os.chmod(dst, 0o700)
        print(dst)
        sys.exit(0)
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            continue
        break
sys.exit(1)
' "$snap_dir" "$cand" 2>/dev/null) && [[ -n "$backup_dir" && -d "$backup_dir" ]]; then
          retained="$backup_dir"
          break
        fi
      done
    fi
    if [[ -z "$retained" ]]; then
      retained="$snap_dir"
      chmod 700 "$snap_dir" 2>/dev/null || true
      if [[ -n "$tmp_owned" && ( "$snap_dir" == "$tmp_owned" || "$snap_dir" == "$tmp_owned/"* ) ]]; then
        # Protect the snapshot directory from EXIT cleanup when external backup and relocation both fail.
        DL_OWNED_TMP_DIR=""
      fi
    fi
    DL26_RETAINED_BACKUP_DIR="$retained"
    printf 'dl26 rollback incomplete for: %s; snapshot backup retained at: %s\n' "$failed" "$retained" >&2
    return 1
  fi
  return 0
}

dl26_die_after_override_restore() {
  local msg="$1" dl26_rc=0 dl07_rc=0
  trap '' INT TERM
  DL26_PUBLISH_PENDING=0
  DL26_PUBLISH_STAGE_TMP=""
  if [[ -n "${DL26_PUBLISH_SAVED_UMASK:-}" ]]; then
    umask "$DL26_PUBLISH_SAVED_UMASK" 2>/dev/null || true
    DL26_PUBLISH_SAVED_UMASK=""
  fi
  if ! dl26_restore_published_overrides; then
    dl26_rc=1
  fi
  DL26_OVERRIDE_SNAP_READY=0
  DL26_REQUIRE_SNAP_DIGEST=0
  if [[ ( "${DL07_BACKUP_ARMED:-0}" == 1 || "${DL07_PUBLICATION_BACKED_UP:-0}" == 1 ) && "${DL07_PUBLICATION_COMMITTED:-0}" != 1 ]]; then
    DL07_IN_TRAP_RESTORE=1 dl07_restore_publication || dl07_rc=$?
    DL07_BACKUP_ARMED=0
    DL07_PUBLICATION_BACKED_UP=0
  fi
  dl26_restore_publish_traps
  if [[ "$dl07_rc" != 0 ]]; then
    msg=$(ui_text "${msg} 发布回滚未完全成功。" "${msg} Publication rollback was incomplete.")
  fi
  if [[ "$dl26_rc" != 0 ]]; then
    die "$(ui_text "${msg} 回滚未完全成功，已保留快照备份：${DL26_RETAINED_BACKUP_DIR:-}" "${msg} Rollback was incomplete; snapshot backup retained at: ${DL26_RETAINED_BACKUP_DIR:-}")"
  fi
  die "$msg"
}

dl28_resolve_wizard_field() {
  local out_dl="$1" out_saved="$2" edited="${3:-0}" val="${4:-}"
  local caller_dl="${5:-}" direct_dl="${6:-}" seeded="${7:-}" saved="${8:-}" default_val="${9:-}"
  local eff="" eff_saved=""
  if [[ "$edited" == 1 ]]; then
    eff="$val"
  else
    if [[ "${DL28_FROM_APPLY:-0}" == 1 && "${DL26_BUILDER_ENV_RESET:-0}" == 1 ]]; then
      eff="$caller_dl"
    else
      eff="$direct_dl"
    fi
    if [[ -z "$eff" && -n "$val" && "$val" != "$default_val" && "$val" != "$seeded" ]]; then
      eff="$val"
    fi
    eff_saved="$saved"
  fi
  printf -v "$out_dl" '%s' "$eff"
  printf -v "$out_saved" '%s' "$eff_saved"
}

dl28_record_otp_meta() {
  local meta_file="$1" meta_tsv="" key_changed=0 post_exists=0 post_sha="" post_writer=""
  if [[ -L "$meta_file" || ! -f "$meta_file" ]]; then
    return 2
  fi
  meta_tsv=$(run_python_code 'import json,sys; d=json.load(open(sys.argv[1], encoding="utf-8")); print(1 if d.get("key_changed") else 0, 1 if d.get("post_exists") else 0, d.get("post_sha256","") or "-", d.get("post_writer_id","") or "-", sep="\t")' "$meta_file") || return 2
  IFS=$'\t' read -r key_changed post_exists post_sha post_writer <<< "$meta_tsv"
  [[ "$post_sha" == "-" ]] && post_sha=""
  [[ "$post_writer" == "-" ]] && post_writer=""
  if [[ "$key_changed" == 1 ]]; then
    DL28_OTP_POST_EXISTS="$post_exists"
    DL28_OTP_POST_SHA="$post_sha"
    DL28_OTP_POST_WRITER="$post_writer"
    DL28_OTP_POST_ARMED=1
  fi
  if [[ "${DL28_OTP_PREBAK_READY:-0}" == 1 || "${DL07_BACKUP_ARMED:-0}" == 1 ]]; then
    DL28_OTP_EXPECT_PRE_ARMED=1
    if [[ "$post_exists" == 1 ]]; then
      DL28_OTP_EXPECT_PRE_SHA="$post_sha"
    else
      DL28_OTP_EXPECT_PRE_SHA=""
    fi
  fi
  return 0
}

dlwb_prepare_override() {
  local state out from_apply=0 probe=1 images_only=0 base_json=""
  local -a state_args=() prep_args=() verify_args=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --from-apply-stack) from_apply=1; shift ;;
      --no-probe) probe=0; shift ;;
      --images-only) images_only=1; shift ;;
      --base-json)
        [[ $# -ge 2 ]] || {
          printf '%s\n' '{"error":{"code":"INVALID_VALUE","message":"missing flag argument"}}' >&2
          return 2
        }
        base_json="$2"
        shift 2
        ;;
      --base-json=*)
        base_json="${1#*=}"
        shift
        ;;
      --config|--state-json|--set|--unset)
        [[ $# -ge 2 ]] || {
          printf '%s\n' '{"error":{"code":"INVALID_VALUE","message":"missing flag argument"}}' >&2
          return 2
        }
        state_args+=("$1" "$2")
        shift 2
        ;;
      --config=*|--state-json=*|--set=*|--unset=*)
        state_args+=("${1%%=*}" "${1#*=}")
        shift
        ;;
      *)
        printf '%s\n' '{"error":{"code":"UNKNOWN_ARGUMENT","message":"unknown dlwb_prepare_override argument"}}' >&2
        return 2
        ;;
    esac
  done
  if [[ "$from_apply" == 1 && -z "$base_json" ]]; then
    images_only=1
  fi
  if [[ -n "${DL_RESTART_POLICY:-}" ]]; then
    dl26_validate_restart_policy "$DL_RESTART_POLICY" || return 2
  fi
  state="$(dlwb_state_file)"
  out="$TMP_DIR/dlwb-override.yml"
  if [[ -z "${PROJECT:-}" || -z "${AUTHORITY_ROOT:-}" || -z "${DEPLOY_DIR:-}" ]]; then
    dl06_resolve_scope || return 2
  fi
  local eff_mode="${DL_MODE:-${MODE:-}}"
  local eff_platform="${DL_PLATFORM:-${PLATFORM:-}}"
  local eff_project="${DL_PROJECT:-${PROJECT:-}}"
  local eff_deploy_dir="${DL_DEPLOY_DIR_CLI:-${DEPLOY_DIR:-${STATE_DIR:-}}}"
  local eff_access="${DL_ACCESS:-${ACCESS:-}}"
  if [[ "$from_apply" == 1 && -n "${ACCESS:-}" ]]; then
    eff_access="$ACCESS"
  fi
  local eff_bind_ip="${DL_BIND_IP:-${BIND_IP:-}}"
  local eff_domain="${DL_DOMAIN:-${DOMAIN:-}}"
  local eff_ssh_enabled="${DL_SSH_ENABLED:-${SSH_ENABLED:-}}"
  local eff_oci_enabled="" eff_artifacts_enabled="" eff_oci_max_upload=""
  if [[ "${DL44_WIZARD_OCI_ENABLED_EDITED:-0}" == 1 && -n "${OCI_ENABLED:-}" ]]; then
    eff_oci_enabled="$OCI_ENABLED"
  else
    if [[ "$from_apply" == 1 && "${DL26_BUILDER_ENV_RESET:-0}" == 1 ]]; then
      eff_oci_enabled="${DL44_CALLER_DL_OCI_ENABLED:-}"
    else
      eff_oci_enabled="${DL_OCI_ENABLED:-}"
    fi
    if [[ -z "$eff_oci_enabled" && -n "${OCI_ENABLED:-}" && "${OCI_ENABLED}" != "true" && "${OCI_ENABLED}" != "${DL44_WIZARD_SEEDED_OCI_ENABLED:-}" ]]; then
      eff_oci_enabled="$OCI_ENABLED"
    fi
  fi
  if [[ "${DL44_WIZARD_ARTIFACTS_ENABLED_EDITED:-0}" == 1 && -n "${ARTIFACTS_ENABLED:-}" ]]; then
    eff_artifacts_enabled="$ARTIFACTS_ENABLED"
  else
    if [[ "$from_apply" == 1 && "${DL26_BUILDER_ENV_RESET:-0}" == 1 ]]; then
      eff_artifacts_enabled="${DL44_CALLER_DL_ARTIFACTS_ENABLED:-}"
    else
      eff_artifacts_enabled="${DL_ARTIFACTS_ENABLED:-}"
    fi
    if [[ -z "$eff_artifacts_enabled" && -n "${ARTIFACTS_ENABLED:-}" && "${ARTIFACTS_ENABLED}" != "true" && "${ARTIFACTS_ENABLED}" != "${DL44_WIZARD_SEEDED_ARTIFACTS_ENABLED:-}" ]]; then
      eff_artifacts_enabled="$ARTIFACTS_ENABLED"
    fi
  fi
  if [[ "${DL44_WIZARD_OCI_MAX_UPLOAD_EDITED:-0}" == 1 && -n "${OCI_MAX_UPLOAD:-}" ]]; then
    eff_oci_max_upload="$OCI_MAX_UPLOAD"
  else
    if [[ "$from_apply" == 1 && "${DL26_BUILDER_ENV_RESET:-0}" == 1 ]]; then
      eff_oci_max_upload="${DL44_CALLER_DL_OCI_MAX_UPLOAD:-}"
    else
      eff_oci_max_upload="${DL_OCI_MAX_UPLOAD:-}"
    fi
    if [[ -z "$eff_oci_max_upload" && -n "${OCI_MAX_UPLOAD:-}" && "${DL44_OCI_MAX_UPLOAD_FROM_ENV:-0}" != 1 && "${OCI_MAX_UPLOAD}" != "1073741824" && "${OCI_MAX_UPLOAD}" != "${DL44_WIZARD_SEEDED_OCI_MAX_UPLOAD:-}" ]]; then
      eff_oci_max_upload="$OCI_MAX_UPLOAD"
    fi
  fi
  local eff_port_mega2=""
  local eff_port_web=""
  local eff_port_collab=""
  local eff_port_pg=""
  local eff_port_redis=""
  local eff_port_rustfs=""
  local eff_port_ssh=""
  local eff_gw_web=""
  local eff_gw_git=""
  local eff_gw_obj=""
  local eff_gw_ssh=""
  if [[ "$images_only" == 0 ]]; then
    eff_port_mega2="${DL_PORT_MEGA2:-${PORT_MEGA2:-}}"
    eff_port_web="${DL_PORT_WEB:-${PORT_WEB:-}}"
    eff_port_collab="${DL_PORT_COLLAB:-${PORT_COLLAB:-}}"
    eff_port_pg="${DL_PORT_POSTGRES:-${PORT_POSTGRES:-}}"
    eff_port_redis="${DL_PORT_REDIS:-${PORT_REDIS:-}}"
    eff_port_rustfs="${DL_PORT_RUSTFS:-${PORT_RUSTFS:-}}"
    eff_port_ssh="${DL_PORT_SSH:-${PORT_SSH:-}}"
    eff_gw_web="${DL_PORT_GW_WEB:-}"
    eff_gw_git="${DL_PORT_GW_GIT:-}"
    eff_gw_obj="${DL_PORT_GW_OBJECT:-}"
    eff_gw_ssh="${DL_PORT_GW_SSH:-}"
    if [[ "$eff_access" == external ]]; then
      eff_gw_web="${eff_gw_web:-${GW_WEB:-}}"
      eff_gw_git="${eff_gw_git:-${GW_GIT:-}}"
      eff_gw_obj="${eff_gw_obj:-${GW_S3:-}}"
      eff_gw_ssh="${eff_gw_ssh:-${GW_SSH:-}}"
    fi
  fi
  dl26_collect_wizard_image_env "$eff_mode" "$from_apply"
  local eff_img_mega2="$DL26_EFF_IMG_MEGA2" eff_img_web="$DL26_EFF_IMG_WEB"
  local eff_img_dbinit="$DL26_EFF_IMG_DBINIT" eff_img_collab="$DL26_EFF_IMG_COLLAB"
  local eff_img_nginx="$DL26_EFF_IMG_NGINX"
  local eff_pull_policy="${DL_PULL_POLICY:-}"
  if [[ "${DL26_WIZARD_PULL_EDITED:-0}" == 1 && -n "${DEPLOY_PULL_POLICY:-}" ]]; then
    eff_pull_policy="$DEPLOY_PULL_POLICY"
  fi
  if [[ -z "$eff_pull_policy" && -n "${DEPLOY_PULL_POLICY:-}" ]]; then
    if [[ "${DL26_WIZARD_PULL_EDITED:-0}" == 1 || ( "${DEPLOY_PULL_POLICY}" != "always" && "${DEPLOY_PULL_POLICY}" != "${DL26_WIZARD_SEEDED_PULL:-}" ) ]]; then
      eff_pull_policy="$DEPLOY_PULL_POLICY"
    fi
  fi
  local eff_site_name="" eff_saved_site_name=""
  local eff_email_provider="" eff_saved_email_provider=""
  local eff_email_from="" eff_saved_email_from=""
  local eff_admin_emails="" eff_saved_admin_emails=""
  local eff_smtp_host="" eff_saved_smtp_host=""
  local eff_smtp_port="" eff_saved_smtp_port=""
  local eff_smtp_user="" eff_saved_smtp_user=""
  local eff_smtp_pass="" eff_saved_smtp_pass=""
  local eff_resend_key="" eff_saved_resend_key=""
  local eff_google_id="" eff_saved_google_id=""
  local eff_google_secret="" eff_saved_google_secret=""
  local eff_github_id="" eff_saved_github_id=""
  local eff_github_secret="" eff_saved_github_secret=""
  local eff_ai_base="" eff_saved_ai_base=""
  local eff_ai_key="" eff_saved_ai_key=""
  local eff_ai_model="" eff_saved_ai_model=""
  DL28_FROM_APPLY="$from_apply"
  dl28_resolve_wizard_field eff_site_name eff_saved_site_name \
    "${DL28_WIZARD_SITE_NAME_EDITED:-0}" "${SITE_NAME:-}" "${DL28_CALLER_DL_SITE_NAME:-}" "${DL_SITE_NAME:-}" \
    "${DL28_WIZARD_SEEDED_SITE_NAME:-}" "${DL_SAVED_SITE_NAME:-${DL28_SAVED_SITE_NAME:-}}" "Mega"
  dl28_resolve_wizard_field eff_email_provider eff_saved_email_provider \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${EMAIL_PROVIDER:-}" "${DL28_CALLER_DL_EMAIL_PROVIDER:-}" "${DL_EMAIL_PROVIDER:-}" \
    "${DL28_WIZARD_SEEDED_EMAIL_PROVIDER:-}" "${DL_SAVED_EMAIL_PROVIDER:-${DL28_SAVED_EMAIL_PROVIDER:-}}" "test"
  dl28_resolve_wizard_field eff_email_from eff_saved_email_from \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${EMAIL_FROM:-}" "${DL28_CALLER_DL_EMAIL_FROM:-}" "${DL_EMAIL_FROM:-}" \
    "${DL28_WIZARD_SEEDED_EMAIL_FROM:-}" "${DL_SAVED_EMAIL_FROM:-${DL28_SAVED_EMAIL_FROM:-}}" "noreply@mega2-local.test"
  dl28_resolve_wizard_field eff_admin_emails eff_saved_admin_emails \
    "${DL28_WIZARD_ADMIN_EMAILS_EDITED:-0}" "${ADMIN_EMAILS:-}" "${DL28_CALLER_DL_ADMIN_EMAILS:-}" "${DL_ADMIN_EMAILS:-}" \
    "${DL28_WIZARD_SEEDED_ADMIN_EMAILS:-}" "${DL_SAVED_ADMIN_EMAILS:-${DL28_SAVED_ADMIN_EMAILS:-}}"
  dl28_resolve_wizard_field eff_smtp_host eff_saved_smtp_host \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${SMTP_HOST:-}" "${DL28_CALLER_DL_SMTP_HOST:-}" "${DL_SMTP_HOST:-}" \
    "${DL28_WIZARD_SEEDED_SMTP_HOST:-}" "${DL_SAVED_SMTP_HOST:-${DL28_SAVED_SMTP_HOST:-}}"
  dl28_resolve_wizard_field eff_smtp_port eff_saved_smtp_port \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${SMTP_PORT:-}" "${DL28_CALLER_DL_SMTP_PORT:-}" "${DL_SMTP_PORT:-}" \
    "${DL28_WIZARD_SEEDED_SMTP_PORT:-}" "${DL_SAVED_SMTP_PORT:-${DL28_SAVED_SMTP_PORT:-}}"
  dl28_resolve_wizard_field eff_smtp_user eff_saved_smtp_user \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${SMTP_USER:-}" "${DL28_CALLER_DL_SMTP_USER:-}" "${DL_SMTP_USER:-}" \
    "${DL28_WIZARD_SEEDED_SMTP_USER:-}" "${DL_SAVED_SMTP_USER:-${DL28_SAVED_SMTP_USER:-}}"
  dl28_resolve_wizard_field eff_smtp_pass eff_saved_smtp_pass \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${SMTP_PASS:-}" "${DL28_CALLER_DL_SMTP_PASS:-}" "${DL_SMTP_PASS:-}" \
    "${DL28_WIZARD_SEEDED_SMTP_PASS:-}" "${DL_SAVED_SMTP_PASS:-${DL28_SAVED_SMTP_PASS:-}}"
  dl28_resolve_wizard_field eff_resend_key eff_saved_resend_key \
    "${DL28_WIZARD_EMAIL_EDITED:-0}" "${RESEND_KEY:-}" "${DL28_CALLER_DL_RESEND_KEY:-}" "${DL_RESEND_KEY:-}" \
    "${DL28_WIZARD_SEEDED_RESEND_KEY:-}" "${DL_SAVED_RESEND_KEY:-${DL28_SAVED_RESEND_KEY:-}}"
  dl28_resolve_wizard_field eff_google_id eff_saved_google_id \
    "${DL28_WIZARD_GOOGLE_EDITED:-0}" "${GOOGLE_ID:-}" "${DL28_CALLER_DL_GOOGLE_ID:-}" "${DL_GOOGLE_ID:-}" \
    "${DL28_WIZARD_SEEDED_GOOGLE_ID:-}" "${DL_SAVED_GOOGLE_ID:-${DL28_SAVED_GOOGLE_ID:-}}"
  dl28_resolve_wizard_field eff_google_secret eff_saved_google_secret \
    "${DL28_WIZARD_GOOGLE_EDITED:-0}" "${GOOGLE_SECRET:-}" "${DL28_CALLER_DL_GOOGLE_SECRET:-}" "${DL_GOOGLE_SECRET:-}" \
    "${DL28_WIZARD_SEEDED_GOOGLE_SECRET:-}" "${DL_SAVED_GOOGLE_SECRET:-${DL28_SAVED_GOOGLE_SECRET:-}}"
  if [[ "${DL28_WIZARD_GOOGLE_EDITED:-0}" == 1 && -z "${eff_google_id// /}" ]]; then
    eff_google_id=""
    eff_google_secret=""
    eff_saved_google_id=""
    eff_saved_google_secret=""
  fi
  dl28_resolve_wizard_field eff_github_id eff_saved_github_id \
    "${DL28_WIZARD_GITHUB_EDITED:-0}" "${GITHUB_ID:-}" "${DL28_CALLER_DL_GITHUB_ID:-}" "${DL_GITHUB_ID:-}" \
    "${DL28_WIZARD_SEEDED_GITHUB_ID:-}" "${DL_SAVED_GITHUB_ID:-${DL28_SAVED_GITHUB_ID:-}}"
  dl28_resolve_wizard_field eff_github_secret eff_saved_github_secret \
    "${DL28_WIZARD_GITHUB_EDITED:-0}" "${GITHUB_SECRET:-}" "${DL28_CALLER_DL_GITHUB_SECRET:-}" "${DL_GITHUB_SECRET:-}" \
    "${DL28_WIZARD_SEEDED_GITHUB_SECRET:-}" "${DL_SAVED_GITHUB_SECRET:-${DL28_SAVED_GITHUB_SECRET:-}}"
  if [[ "${DL28_WIZARD_GITHUB_EDITED:-0}" == 1 && -z "${eff_github_id// /}" ]]; then
    eff_github_id=""
    eff_github_secret=""
    eff_saved_github_id=""
    eff_saved_github_secret=""
  fi
  dl28_resolve_wizard_field eff_ai_base eff_saved_ai_base \
    "${DL28_WIZARD_AI_EDITED:-0}" "${AI_BASE:-}" "${DL28_CALLER_DL_AI_BASE:-}" "${DL_AI_BASE:-}" \
    "${DL28_WIZARD_SEEDED_AI_BASE:-}" "${DL_SAVED_AI_BASE:-${DL28_SAVED_AI_BASE:-}}"
  dl28_resolve_wizard_field eff_ai_key eff_saved_ai_key \
    "${DL28_WIZARD_AI_EDITED:-0}" "${AI_KEY:-}" "${DL28_CALLER_DL_AI_KEY:-}" "${DL_AI_KEY:-}" \
    "${DL28_WIZARD_SEEDED_AI_KEY:-}" "${DL_SAVED_AI_KEY:-${DL28_SAVED_AI_KEY:-}}"
  dl28_resolve_wizard_field eff_ai_model eff_saved_ai_model \
    "${DL28_WIZARD_AI_EDITED:-0}" "${AI_MODEL:-}" "${DL28_CALLER_DL_AI_MODEL:-}" "${DL_AI_MODEL:-}" \
    "${DL28_WIZARD_SEEDED_AI_MODEL:-}" "${DL_SAVED_AI_MODEL:-${DL28_SAVED_AI_MODEL:-}}"
  if [[ "${DL28_WIZARD_AI_EDITED:-0}" == 1 && -z "${eff_ai_base// /}" ]]; then
    eff_ai_base=""
    eff_ai_key=""
    eff_ai_model=""
    eff_saved_ai_base=""
    eff_saved_ai_key=""
    eff_saved_ai_model=""
  fi
  if [[ "${DL28_WIZARD_EMAIL_EDITED:-0}" == 1 ]]; then
    case "$eff_email_provider" in
      test)
        eff_smtp_host=""
        eff_smtp_port=""
        eff_smtp_user=""
        eff_smtp_pass=""
        eff_resend_key=""
        ;;
      smtp)
        eff_resend_key=""
        if [[ -z "${eff_smtp_user// /}" ]]; then
          eff_smtp_user=""
          eff_smtp_pass=""
        fi
        ;;
      resend)
        eff_smtp_host=""
        eff_smtp_port=""
        eff_smtp_user=""
        eff_smtp_pass=""
        ;;
    esac
  fi
  (
    export \
      DL_MODE="$eff_mode" \
      DL_PLATFORM="$eff_platform" \
      DL_PROJECT="$eff_project" \
      DL_DEPLOY_DIR_CLI="$eff_deploy_dir" \
      DL_ACCESS="$eff_access" \
      DL_BIND_IP="$eff_bind_ip" \
      DL_DOMAIN="$eff_domain" \
      DL_SSH_ENABLED="$eff_ssh_enabled" \
      DL_OCI_ENABLED="$eff_oci_enabled" \
      DL_ARTIFACTS_ENABLED="$eff_artifacts_enabled" \
      DL_OCI_MAX_UPLOAD="$eff_oci_max_upload" \
      DL_PORT_MEGA2="$eff_port_mega2" \
      DL_PORT_WEB="$eff_port_web" \
      DL_PORT_COLLAB="$eff_port_collab" \
      DL_PORT_POSTGRES="$eff_port_pg" \
      DL_PORT_REDIS="$eff_port_redis" \
      DL_PORT_RUSTFS="$eff_port_rustfs" \
      DL_PORT_SSH="$eff_port_ssh" \
      DL_PORT_GW_WEB="$eff_gw_web" \
      DL_PORT_GW_GIT="$eff_gw_git" \
      DL_PORT_GW_OBJECT="$eff_gw_obj" \
      DL_PORT_GW_SSH="$eff_gw_ssh" \
      DL_IMAGE_MEGA2="$eff_img_mega2" \
      DL_IMAGE_WEB="$eff_img_web" \
      DL_IMAGE_DBINIT="$eff_img_dbinit" \
      DL_IMAGE_COLLAB="$eff_img_collab" \
      DL_IMAGE_NGINX="$eff_img_nginx" \
      DL_PULL_POLICY="$eff_pull_policy" \
      DL_SITE_NAME="$eff_site_name" \
      DL_ADMIN_EMAILS="$eff_admin_emails" \
      DL_EMAIL_PROVIDER="$eff_email_provider" \
      DL_EMAIL_FROM="$eff_email_from" \
      DL_SAVED_SITE_NAME="$eff_saved_site_name" \
      DL_SAVED_EMAIL_PROVIDER="$eff_saved_email_provider" \
      DL_SAVED_EMAIL_FROM="$eff_saved_email_from" \
      DL_SAVED_ADMIN_EMAILS="$eff_saved_admin_emails" \
      DL_SAVED_SMTP_HOST="$eff_saved_smtp_host" \
      DL_SAVED_SMTP_PORT="$eff_saved_smtp_port" \
      DL_SAVED_SMTP_USER="$eff_saved_smtp_user" \
      DL_SAVED_SMTP_PASS="$eff_saved_smtp_pass" \
      DL_SAVED_RESEND_KEY="$eff_saved_resend_key" \
      DL_SAVED_GOOGLE_ID="$eff_saved_google_id" \
      DL_SAVED_GOOGLE_SECRET="$eff_saved_google_secret" \
      DL_SAVED_GITHUB_ID="$eff_saved_github_id" \
      DL_SAVED_GITHUB_SECRET="$eff_saved_github_secret" \
      DL_SAVED_AI_BASE="$eff_saved_ai_base" \
      DL_SAVED_AI_KEY="$eff_saved_ai_key" \
      DL_SAVED_AI_MODEL="$eff_saved_ai_model" \
      DL_SMTP_HOST="$eff_smtp_host" \
      DL_SMTP_PORT="$eff_smtp_port" \
      DL_SMTP_USER="$eff_smtp_user" \
      DL_SMTP_PASS="$eff_smtp_pass" \
      DL_RESEND_KEY="$eff_resend_key" \
      DL_GOOGLE_ID="$eff_google_id" \
      DL_GOOGLE_SECRET="$eff_google_secret" \
      DL_GITHUB_ID="$eff_github_id" \
      DL_GITHUB_SECRET="$eff_github_secret" \
      DL_AI_BASE="$eff_ai_base" \
      DL_AI_KEY="$eff_ai_key" \
      DL_AI_MODEL="$eff_ai_model" \
      DL28_WIZARD_SITE_NAME_EDITED="${DL28_WIZARD_SITE_NAME_EDITED:-0}" \
      DL28_WIZARD_EMAIL_EDITED="${DL28_WIZARD_EMAIL_EDITED:-0}" \
      DL28_WIZARD_ADMIN_EMAILS_EDITED="${DL28_WIZARD_ADMIN_EMAILS_EDITED:-0}" \
      DL28_WIZARD_GOOGLE_EDITED="${DL28_WIZARD_GOOGLE_EDITED:-0}" \
      DL28_WIZARD_GITHUB_EDITED="${DL28_WIZARD_GITHUB_EDITED:-0}" \
      DL28_WIZARD_AI_EDITED="${DL28_WIZARD_AI_EDITED:-0}" \
      DL_FEISHU_ENABLED="${DL_FEISHU_ENABLED:-${DL28_FEISHU_OVERRIDE:-}}" \
      DL_FEISHU_APP_ID="${DL_FEISHU_APP_ID:-}" \
      DL_FEISHU_APP_SECRET="${DL_FEISHU_APP_SECRET:-}" \
      DL_FEISHU_OTP_KEY="${DL_FEISHU_OTP_KEY:-}" \
      DL_SAVED_FEISHU_APP_ID="${DL_SAVED_FEISHU_APP_ID:-${DL28_SAVED_FEISHU_APP_ID:-}}" \
      DL_SAVED_FEISHU_APP_SECRET="${DL_SAVED_FEISHU_APP_SECRET:-${DL28_SAVED_FEISHU_APP_SECRET:-}}" \
      DL_SAVED_FEISHU_OTP_KEY="${DL_SAVED_FEISHU_OTP_KEY:-${DL28_SAVED_FEISHU_OTP_KEY:-}}"
    dl06_run_compose_gen state-from-env "$state" ${state_args[@]+"${state_args[@]}"}
  ) || return 2
  dl28_cache_state_secrets "$state"
  if [[ "$probe" == 0 ]]; then
    prep_args+=(--no-probe)
  elif [[ "${RECREATE:-0}" == 1 && -n "${PROJECT:-}" ]]; then
    prep_args+=(--exempt-project "$PROJECT")
    [[ -n "${AUTHORITY_ROOT:-}" ]] && prep_args+=(--authority-root "$AUTHORITY_ROOT")
  fi
  if [[ -n "$base_json" ]]; then
    prep_args+=(--base-json "$base_json")
    verify_args+=(--base-json "$base_json")
  fi
  if [[ "$images_only" == 1 ]]; then
    prep_args+=(--images-only)
    verify_args+=(--images-only)
  fi
  prep_args+=(--ephemeral-dest)
  local dl28_otp_meta=""
  if [[ "${DL28_OTP_PREBAK_READY:-0}" == 1 || "${DL07_BACKUP_ARMED:-0}" == 1 ]]; then
    dl28_otp_meta="$TMP_DIR/dl28-otp-meta.json"
    rm -f "$dl28_otp_meta"
    prep_args+=(--otp-meta-out "$dl28_otp_meta")
    if [[ "${DL28_OTP_EXPECT_PRE_ARMED:-0}" == 1 ]]; then
      prep_args+=(--expect-pre-sha "${DL28_OTP_EXPECT_PRE_SHA:-}")
    fi
  else
    DL28_OTP_POST_EXISTS=""
    DL28_OTP_POST_SHA=""
    DL28_OTP_POST_WRITER=""
    DL28_OTP_POST_ARMED=0
  fi
  dl06_run_compose_gen prepare-state "$state" "$out" ${prep_args[@]+"${prep_args[@]}"} || return 2
  if [[ -n "$dl28_otp_meta" ]]; then
    dl28_record_otp_meta "$dl28_otp_meta" || return 2
  fi
  if [[ "$images_only" == 0 ]]; then
    local ports_frag=""
    ports_frag=$(dl25_emit_ports "$state") || return 2
    if [[ "$ports_frag" != "services:"$'\n' && "$ports_frag" != "services:" ]] && ! printf '%s\n' "$ports_frag" | grep -q 'ports: !override'; then
      printf '%s\n' '{"error":{"code":"WAVE1B_PORTS_FRAGMENT_MISSING","message":"The DL-25 ports fragment was not rendered."}}' >&2
      return 2
    fi
  fi
  dl06_run_compose_gen verify-override "$state" "$out" ${verify_args[@]+"${verify_args[@]}"} || return 2
  local resolved_pull=""
  resolved_pull=$(run_python_code 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["values"]["images.pull_policy"])' "$state") || return 2
  case "$resolved_pull" in
    always|missing|never) DEPLOY_PULL_POLICY="$resolved_pull" ;;
    *)
      printf '%s\n' '{"error":{"code":"INVALID_VALUE","message":"expected a pull policy"}}' >&2
      return 2
      ;;
  esac
  if [[ -L "$out" || ! -f "$out" ]]; then
    printf '%s\n' '{"error":{"code":"DLWB_OVERRIDE_MISSING","message":"expected staged dlwb-override file"}}' >&2
    return 2
  fi
  DLWB_OVERRIDE_FILE="$out"
  DLWB_OVERRIDE_IMAGES_ONLY="$images_only"
  DLWB_STATE_FILE="$state"
  if [[ -n "${COMPOSE_FILE:-}" && -f "${COMPOSE_FILE:-}" ]]; then
    ( DL_ACCESS="$eff_access" dl08_cedar_install_guard "$COMPOSE_FILE" "$state" ${EXTRA_COMPOSE_FILE:+"$EXTRA_COMPOSE_FILE"} ${ACTIVE_GATEWAY:+"$ACTIVE_GATEWAY"} "$out" ) || return 1
  else
    ( DL_ACCESS="$eff_access" dl08_cedar_install_guard "$out" "$state" ) || return 1
  fi
  return 0
}

dl06_write_scope_evidence() {
  dl06_build_bind_args write-scope
  dl06_run_compose_gen "${DL06_BIND_ARGS[@]}"
}

dl06_orb_probe_container() {
  local proj_hash=""
  proj_hash=$(python3 -I -B -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode("utf-8")).hexdigest()[:12])' "${PROJECT:-mega2}")
  printf 'mega2-orb-probe-%s-%s\n' "$proj_hash" "$$"
}

dl06_orb_host() {
  printf '%s.orb.local\n' "${1:-$(dl06_orb_probe_container)}"
}

dl06_orb_probe_source() {
  if [[ -n "${TMP_DIR:-}" && -f "${TMP_DIR}/final.json" ]]; then
    printf '%s\n' "${TMP_DIR}/final.json"
    return 0
  fi
  if [[ -n "${TMP_DIR:-}" && -f "${TMP_DIR}/config.json" ]]; then
    printf '%s\n' "${TMP_DIR}/config.json"
    return 0
  fi
  return 1
}

dl06_orb_probe_image() {
  if [[ -n "${DL06_PROBE_IMAGE:-}" ]]; then
    printf '%s\n' "$DL06_PROBE_IMAGE"
    return 0
  fi
  local src="" img=""
  src="$(dl06_orb_probe_source)" || src=""
  if [[ -n "$src" ]]; then
    img=$(python3 -I -B -c '
import json, sys
try:
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    print((cfg.get("services") or {}).get("redis", {}).get("image", ""))
except Exception:
    pass
' "$src" 2>/dev/null || true)
    if [[ -n "$img" ]]; then
      printf '%s\n' "$img"
      return 0
    fi
  fi
  printf '%s\n' "redis:8.10.1-alpine3.23"
}

dl06_orb_probe_pull_policy() {
  local src="" policy=""
  src="$(dl06_orb_probe_source)" || src=""
  if [[ -n "$src" ]]; then
    policy=$(python3 -I -B -c '
import json, sys
try:
    cfg = json.load(open(sys.argv[1], encoding="utf-8"))
    print((cfg.get("services") or {}).get("redis", {}).get("pull_policy", "") or "")
except Exception:
    pass
' "$src" 2>/dev/null || true)
  fi
  if [[ -z "$policy" ]]; then
    policy="${DEPLOY_PULL_POLICY:-missing}"
  fi
  case "$policy" in
    always|missing|never) printf '%s\n' "$policy" ;;
    *) printf '%s\n' "missing" ;;
  esac
}

dl06_orb_dns_probe() {
  [[ "${PLATFORM:-}" == macos ]] || return 0
  [[ "${RECREATE:-0}" != 1 ]] || return 0
  local project="${PROJECT:-mega2}"
  if [[ ! "$project" =~ ^[a-z0-9][a-z0-9_-]{0,62}$ ]]; then
    printf '%s\n' '{"error":{"code":"INVALID_VALUE","message":"expected a safe logical project name"}}' >&2
    return 2
  fi
  if ! command -v docker >/dev/null 2>&1; then
    printf '%s\n' '{"error":{"code":"ORB_DNS_PROBE_FAILED","message":"The macOS .orb.local probe needs a reachable Docker CLI."}}' >&2
    return 2
  fi
  local probe_name host probe_img pull_policy err_out="" redacted_err="" rc=0
  probe_name="$(dl06_orb_probe_container)"
  DL06_LAST_PROBE_NAME="$probe_name"
  host="$(dl06_orb_host "$probe_name")"
  probe_img="$(dl06_orb_probe_image)"
  pull_policy="$(dl06_orb_probe_pull_policy)"
  err_out=$(dl_docker run --rm --pull "$pull_policy" --name "$probe_name" --network bridge --entrypoint /bin/sh "$probe_img" -c 'i=0; while [ "$i" -lt 3 ]; do nslookup "$1" && exit 0; i=$((i+1)); [ "$i" -lt 3 ] && sleep 1; done; exit 1' _ "$host" 2>&1) || rc=$?
  if [[ -n "$err_out" ]]; then
    dl28_refresh_secret_cache
    redacted_err=$(printf '%s\n' "$err_out" | dl28_redact_stream) || redacted_err=""
    if [[ -n "$redacted_err" && -n "${TUI_LOG:-}" ]]; then
      dl28_append_log "$redacted_err"
    fi
  fi
  if [[ "$rc" -ne 0 ]]; then
    python3 -I -B -c '
import json, sys
host, detail = sys.argv[1], " ".join(sys.argv[2].split())[:240]
msg = f"macOS .orb.local DNS probe failed for {host}."
if detail:
    msg += f" Detail: {detail}"
print(json.dumps({"error": {"code": "ORB_DNS_PROBE_FAILED", "message": msg}}, ensure_ascii=False))
' "$host" "$redacted_err" >&2
    return 2
  fi
  return 0
}

_dl83_port_cli_args() {
  local subcmd="$1" p_mode="megaui" p_ssh="false"
  [[ "${MODE:-megaui}" == storage ]] && p_mode="storage-only"
  [[ "${SSH_ENABLED:-false}" == true ]] && p_ssh="true"
  DL83_PORT_CLI_ARGS=(
    "$subcmd"
    --quiet
    --platform "${PLATFORM:-linux}"
    --mode "$p_mode"
    --scope "${ACCESS:-local}"
    --ssh-enabled "$p_ssh"
  )
  if [[ "${ACCESS:-local}" == external && -n "${BIND_IP:-}" ]]; then
    DL83_PORT_CLI_ARGS+=(--bind-ip "$BIND_IP")
  fi
  [[ -z "${PORT_MEGA2:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.mega2_http=${PORT_MEGA2}")
  [[ -z "${PORT_WEB:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.web=${PORT_WEB}")
  [[ -z "${PORT_COLLAB:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.collab=${PORT_COLLAB}")
  [[ -z "${PORT_POSTGRES:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.postgres=${PORT_POSTGRES}")
  [[ -z "${PORT_REDIS:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.redis=${PORT_REDIS}")
  [[ -z "${PORT_RUSTFS:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.rustfs_api=${PORT_RUSTFS}")
  [[ -z "${PORT_SSH:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.mega2_ssh=${PORT_SSH}")
  if [[ "${ACCESS:-local}" == external ]]; then
    [[ -z "${GW_WEB:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.gateway_web=${GW_WEB}")
    [[ -z "${GW_GIT:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.gateway_git=${GW_GIT}")
    [[ -z "${GW_S3:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.gateway_object=${GW_S3}")
    [[ -z "${GW_SSH:-}" ]] || DL83_PORT_CLI_ARGS+=(--set "ports.gateway_ssh=${GW_SSH}")
  fi
}

dl25_validate_ports() {
  local -a DL83_PORT_CLI_ARGS=()
  local rk=""
  _dl83_port_cli_args validate-ports
  if [[ "${DL83_ACTIVE_PORT_ROLES_SET:-0}" == 1 || -n "${DL83_ACTIVE_PORT_ROLES:-}" ]]; then
    DL83_PORT_CLI_ARGS+=(--active-roles-explicit)
    for rk in ${DL83_ACTIVE_PORT_ROLES:-}; do
      [[ -z "$rk" ]] || DL83_PORT_CLI_ARGS+=(--active-role "$rk")
    done
    if [[ "${ACCESS:-local}" == external ]]; then
      [[ -z "${GW_WEB:-}" ]] || DL83_PORT_CLI_ARGS+=(--active-role "ports.gateway_web")
      [[ -z "${GW_GIT:-}" ]] || DL83_PORT_CLI_ARGS+=(--active-role "ports.gateway_git")
      [[ -z "${GW_S3:-}" ]] || DL83_PORT_CLI_ARGS+=(--active-role "ports.gateway_object")
      [[ -z "${GW_SSH:-}" ]] || DL83_PORT_CLI_ARGS+=(--active-role "ports.gateway_ssh")
    fi
  fi
  dl06_run_compose_gen "${DL83_PORT_CLI_ARGS[@]}"
}

dl83_probe_ports() {
  local has_base=0 arg=""
  local -a DL83_PORT_CLI_ARGS=()
  _dl83_port_cli_args probe-ports
  if [[ "${RECREATE:-0}" == 1 && -n "${PROJECT:-}" ]]; then
    DL83_PORT_CLI_ARGS+=(--exempt-project "$PROJECT")
    [[ -n "${AUTHORITY_ROOT:-}" ]] && DL83_PORT_CLI_ARGS+=(--authority-root "$AUTHORITY_ROOT")
  fi
  for arg in ${1+"$@"}; do
    [[ "$arg" == "--base-json" ]] && has_base=1
    DL83_PORT_CLI_ARGS+=("$arg")
  done
  if [[ "$has_base" == 0 && -n "${TMP_DIR:-}" && -f "$TMP_DIR/final.json" ]]; then
    DL83_PORT_CLI_ARGS+=(--base-json "$TMP_DIR/final.json")
  fi
  dl06_run_compose_gen "${DL83_PORT_CLI_ARGS[@]}"
}

dl83_check_port() {
  local bind_ip="${1:-127.0.0.1}" port="$2"
  local -a cmd=(check-port "$bind_ip" "$port")
  if [[ "${RECREATE:-0}" == 1 && -n "${PROJECT:-}" ]]; then
    cmd+=(--exempt-project "$PROJECT")
    [[ -n "${AUTHORITY_ROOT:-}" ]] && cmd+=(--authority-root "$AUTHORITY_ROOT")
  fi
  dl06_run_compose_gen "${cmd[@]}"
}

dl83_suggest_port() {
  local bind_ip start_port="$2" taken_entry="" entry_ip="" entry_port=""
  bind_ip=$(dl83_norm_bind_ip "${1:-127.0.0.1}")
  local -a cmd=(suggest-port "$bind_ip" "$start_port")
  for taken_entry in ${TAKEN_PORTS:-}; do
    [[ -n "$taken_entry" ]] || continue
    if [[ "$taken_entry" == *:* ]]; then
      entry_port=${taken_entry##*:}
      entry_ip=$(dl83_norm_bind_ip "${taken_entry%:*}")
    else
      entry_port=$taken_entry
      entry_ip="0.0.0.0"
    fi
    cmd+=(--reserve "${entry_ip}:${entry_port}")
  done
  dl06_run_compose_gen "${cmd[@]}"
}

# DL-07: project credentials and per-service env files.
dl_credentials() {
  dl_ensure_modules
  python3 -I -B -c 'import sys
sys.path.insert(0,sys.argv[1])
from deploy_local.py.secrets_mgr import main
sys.exit(main(sys.argv[2:]))' "$SCRIPT_RUNTIME_DIR" "$@"
}

# ---------------------------------------------------------------------------
# DL-08: the install gate accepts the Cedar modes validated by
# src/config/validate.rs (off, shadow, enforce) instead of forcing `off`.
# Merges base + overlay Compose YAML/JSON files, inspects every
# MEGA_CEDAR__ENFORCEMENT entry (block map, inline map, and list syntax),
# verifies monorepo.push_policy=review and git.push_auth compatibility on
# mega2, and validates any optional host policy file after decoding `$$` -> `$`.
# ---------------------------------------------------------------------------

dl08_unescape_compose_value() {
  local raw="${1:-}"
  printf '%s' "${raw//\$\$/\$}"
}

dl08_cedar_install_guard() {
  local base_only=0
  if [[ "${1:-}" == "--base-only" ]]; then
    base_only=1
    shift
  fi
  local compose_file="${1:-}"
  [[ -n "$compose_file" ]] || return 0
  shift
  local state_file="" state_arg_explicit=0
  local -a compose_files
  compose_files=("$compose_file")
  if [[ $# -gt 0 ]]; then
    local second="${1:-}"
    shift
    case "$second" in
      "") ;;
      *.yml|*.yaml)
        if [[ $# -eq 0 ]]; then
          compose_files+=("$second")
        else
          state_file="$second"
          state_arg_explicit=1
        fi
        ;;
      *)
        state_file="$second"
        state_arg_explicit=1
        ;;
    esac
    while [[ $# -gt 0 ]]; do
      [[ -n "${1:-}" ]] && compose_files+=("$1")
      shift
    done
  fi
  local candidate_state=""
  if [[ "$state_arg_explicit" == 1 ]]; then
    candidate_state=$state_file
  elif [[ "$base_only" != 1 ]]; then
    if [[ -n "${TMP_DIR:-}" && -f "${TMP_DIR}/dlwb-state.json" ]]; then
      candidate_state="${TMP_DIR}/dlwb-state.json"
    elif [[ -n "${STATE_DIR:-}" && -f "${STATE_DIR}/deploy-state.json" ]]; then
      candidate_state="${STATE_DIR}/deploy-state.json"
    elif [[ -n "${MEGA2_DEPLOY_DIR:-}" && -f "${MEGA2_DEPLOY_DIR}/deploy-state.json" ]]; then
      candidate_state="${MEGA2_DEPLOY_DIR}/deploy-state.json"
    fi
  fi
  local bash_mode="${DL_MODE:-${MODE:-}}"
  local bash_access="${DL_ACCESS:-${ACCESS:-}}"
  local compose_dir="${COMPOSE_DIR:-}"
  local guard_out="" guard_rc=0
  CEDAR_BAD=""
  guard_out=$(
    {
      cat <<'PY_A'
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import sys

state_path = sys.argv[1]
base_only = sys.argv[2] == "1"
state_arg_explicit = sys.argv[3] == "1"
bash_mode_raw = sys.argv[4].strip()
bash_access_raw = sys.argv[5].strip()
compose_dir_raw = sys.argv[6].strip()
compose_paths = [p for p in sys.argv[7:] if p]
project_dir = (
    Path(compose_dir_raw).resolve()
    if compose_dir_raw
    else (Path(compose_paths[0]).resolve().parent if compose_paths else Path.cwd())
)
CONTAINER_POLICY = "/run/mega2/cedar-policy.cedar"

class ComposeInterpolationError(Exception):
    pass

class MountedConfigTooLargeError(Exception):
    pass

class MountedConfigInvalidError(Exception):
    def __init__(self, code, path, detail):
        super().__init__(detail)
        self.code = code
        self.path = path
        self.detail = detail

def resolve_compose_vars(raw, environ=None):
    if raw is None:
        return None
    text = str(raw)
    if "$" not in text:
        return text
    env = os.environ if environ is None else environ
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch != "$":
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            out.append("$")
            i += 1
            continue
        nxt = text[i + 1]
        if nxt == "$":
            out.append("$")
            i += 2
            continue
        if nxt == "{":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if text[j] == "$" and j + 1 < n and text[j + 1] == "$":
                    j += 2
                    continue
                if text[j] == "$" and j + 1 < n and text[j + 1] == "{":
                    depth += 1
                    j += 2
                    continue
                if text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            if depth != 0:
                raise ComposeInterpolationError(f"unclosed variable substitution in {text!r}")
            expr = text[i + 2 : j]
            m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-+?])(.*))?$", expr, re.DOTALL)
            if not m:
                raise ComposeInterpolationError(f"invalid variable substitution ${{{expr}}}")
            var_name, op, word = m.group(1), m.group(2), m.group(3)
            has_var = var_name in env
            val = env.get(var_name, "")
            nonempty = has_var and val != ""
            if op is None:
                out.append(val)
            elif op == ":-":
                out.append(val if nonempty else resolve_compose_vars(word, env))
            elif op == "-":
                out.append(val if has_var else resolve_compose_vars(word, env))
            elif op == ":+":
                out.append(resolve_compose_vars(word, env) if nonempty else "")
            elif op == "+":
                out.append(resolve_compose_vars(word, env) if has_var else "")
            elif op == ":?":
                if not nonempty:
                    detail = resolve_compose_vars(word, env) or f"variable {var_name} is unset or empty"
                    raise ComposeInterpolationError(detail)
                out.append(val)
            elif op == "?":
                if not has_var:
                    detail = resolve_compose_vars(word, env) or f"variable {var_name} is unset"
                    raise ComposeInterpolationError(detail)
                out.append(val)
            i = j + 1
            continue
        m_var = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", text[i + 1 :])
        if m_var:
            var_name = m_var.group(1)
            out.append(env.get(var_name, ""))
            i += 1 + len(var_name)
            continue
        out.append("$")
        i += 1
    return "".join(out)

def strip_yaml_comment(line):
    q = ""
    out = []
    for i, ch in enumerate(line):
        if not q:
            if ch == "#" and (i == 0 or line[i - 1].isspace()):
                break
            if ch in ("'", '"'):
                q = ch
            out.append(ch)
        else:
            out.append(ch)
            if ch == q:
                if q == '"' and i > 0 and line[i - 1] == "\\":
                    pass
                else:
                    q = ""
    return "".join(out).rstrip()

def decode_scalar(raw, *, map_value=False):
    text = raw.strip()
    if map_value and text in ("", "null", "Null", "NULL", "~"):
        return None
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            val = json.loads(text)
            return str(val)
        except Exception:
            return text[1:-1]
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    return text

def split_top_level(text, sep=","):
    parts = []
    cur = []
    q = ""
    depth = 0
    for i, ch in enumerate(text):
        if q:
            cur.append(ch)
            if ch == q and not (q == '"' and i > 0 and text[i - 1] == "\\"):
                q = ""
        else:
            if ch in ("'", '"'):
                q = ch
                cur.append(ch)
            elif ch in ("{", "["):
                depth += 1
                cur.append(ch)
            elif ch in ("}", "]"):
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == sep and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts

def split_kv(text):
    q = ""
    for i, ch in enumerate(text):
        if q:
            if ch == q and not (q == '"' and i > 0 and text[i - 1] == "\\"):
                q = ""
        else:
            if ch in ("'", '"'):
                q = ch
            elif ch == ":":
                return text[:i].strip(), text[i + 1:].strip()
    return None, None

def parse_inline_map(raw):
    inner = raw.strip()
    if not (inner.startswith("{") and inner.endswith("}")):
        return []
    inner = inner[1:-1].strip()
    if not inner:
        return []
    items = []
    for entry in split_top_level(inner, ","):
        k_raw, v_raw = split_kv(entry)
        if k_raw is None:
            continue
        k = decode_scalar(k_raw, map_value=False)
        v = decode_scalar(v_raw, map_value=True)
        items.append((k, v))
    return items

def parse_inline_list(raw):
    inner = raw.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        return []
    inner = inner[1:-1].strip()
    if not inner:
        return []
    return split_top_level(inner, ",")

def parse_list_env_entry(entry_raw):
    text = entry_raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        text = decode_scalar(text, map_value=False)
    if "=" not in text:
        return None, None
    k, v = text.split("=", 1)
    k = k.strip()
    v_stripped = v.strip()
    if len(v_stripped) >= 2 and v_stripped[0] == v_stripped[-1] and v_stripped[0] in ("'", '"'):
        v = decode_scalar(v_stripped, map_value=False)
    else:
        v = v_stripped
    return k, v

def parse_volume_entry(entry_raw, resolve_vars=False):
    text = decode_scalar(entry_raw, map_value=False)
    if resolve_vars and text:
        text = resolve_compose_vars(text)
    if not text or CONTAINER_POLICY not in text:
        return None
    idx = text.find(":" + CONTAINER_POLICY)
    if idx < 0:
        return None
    return text[:idx].strip()

def parse_volume_mount_pair(entry_raw, resolve_vars=False):
    text = decode_scalar(entry_raw, map_value=False)
    if resolve_vars and text:
        text = resolve_compose_vars(text)
    if not text:
        return None, None, None
    if ":" not in text:
        tgt = text.strip()
        if not tgt.startswith("/"):
            return None, None, None
        return tgt, "", "volume"
    parts = text.split(":")
    if len(parts) < 2:
        return None, None, None
    src = parts[0].strip()
    tgt = parts[1].strip()
    if not tgt.startswith("/"):
        return None, None, None
    if not src:
        return tgt, "", "volume"
    return tgt, src, "short"

def parse_compose_file(path):
    raw_text = Path(path).read_text(encoding="utf-8")
    stripped_start = raw_text.lstrip()
    svc_envs = {}
    vol_src = None
    vol_mounts = {}
    vol_ro = {}
    private_files = {}
    top_vols = {}
    if stripped_start.startswith("{"):
        doc = json.loads(raw_text)
        raw_priv = doc.get("x-mega2-private")
        if isinstance(raw_priv, dict):
            private_files = {str(k): str(v) for k, v in raw_priv.items() if isinstance(v, str)}
        raw_tvols = doc.get("volumes")
        if isinstance(raw_tvols, dict):
            top_vols = {str(k): v for k, v in raw_tvols.items() if isinstance(v, dict)}
        services = doc.get("services") or {}
        if isinstance(services, dict):
            for svc, body in services.items():
                if not isinstance(body, dict):
                    continue
                env_map = {}
                raw_env = body.get("environment")
                if isinstance(raw_env, dict):
                    for k, v in raw_env.items():
                        env_map[str(k)] = None if v is None else str(v).replace("$$", "$")
                elif isinstance(raw_env, list):
                    for item in raw_env:
                        k, v = parse_list_env_entry(str(item))
                        if k is not None:
                            env_map[k] = v
                svc_envs[str(svc)] = env_map
                if svc == "mega2":
                    vols = body.get("volumes") or []
                    if isinstance(vols, list):
                        for v in vols:
                            if isinstance(v, dict):
                                vtype = v.get("type")
                                vsrc = v.get("source")
                                vtgt = v.get("target")
                                if vtgt and str(vtgt).startswith("/"):
                                    eff_type = str(vtype) if vtype is not None else ("bind" if vsrc else "volume")
                                    eff_src = "" if vsrc is None else str(vsrc).replace("$$", "$")
                                    vol_mounts[str(vtgt)] = (eff_type, eff_src)
                                    vol_ro[posixpath.normpath(str(vtgt))] = (v.get("read_only") is True)
                                if vtgt == CONTAINER_POLICY and vsrc and (vtype is None or vtype == "bind"):
                                    vol_src = str(vsrc).replace("$$", "$")
                            elif isinstance(v, str):
                                tgt, src, mtype = parse_volume_mount_pair(v)
                                if tgt:
                                    vol_mounts[tgt] = (mtype, src.replace("$$", "$"))
                                    parts_v = v.split(":")
                                    vol_ro[posixpath.normpath(tgt)] = (len(parts_v) >= 3 and "ro" in parts_v[2].split(","))
                                cand = parse_volume_entry(v)
                                if cand:
                                    vol_src = cand.replace("$$", "$")
        return svc_envs, vol_src, vol_mounts, True, vol_ro, private_files, top_vols

    lines = []
    for raw_line in raw_text.splitlines():
        cleaned = strip_yaml_comment(raw_line)
        if cleaned:
            lines.append(cleaned)

    in_services = False
    in_anchor = ""
    yaml_anchors = {}
    svc_indent = -1
    cur_svc = ""
    sec_indent = -1
    cur_sec = ""
    vol_item_indent = -1
    vol_obj_type = None
    vol_obj_src = None
    vol_obj_target = None

    def flush_vol_obj():
        nonlocal vol_src, vol_obj_type, vol_obj_src, vol_obj_target
        eff_tgt = resolve_compose_vars(vol_obj_target) if vol_obj_target else None
        if eff_tgt and str(eff_tgt).startswith("/"):
            eff_type_raw = resolve_compose_vars(vol_obj_type) if vol_obj_type else None
            eff_src = resolve_compose_vars(vol_obj_src) if vol_obj_src else ""
            eff_type = eff_type_raw or ("bind" if eff_src else "volume")
            vol_mounts[eff_tgt] = (eff_type, eff_src)
            if eff_tgt == CONTAINER_POLICY and eff_src and eff_type == "bind":
                vol_src = eff_src
        vol_obj_type = None
        vol_obj_src = None
        vol_obj_target = None

    i = 0
    while i < len(lines):
        line = lines[i]
        indent = len(line) - len(line.lstrip(" \t"))
        item = line.strip()
        if indent == 0:
            flush_vol_obj()
            in_services = (item == "services:")
            m_anc = re.match(r"^[A-Za-z0-9_.-]+:\s*&([A-Za-z0-9_.-]+)$", item)
            if m_anc and not in_services:
                in_anchor = m_anc.group(1)
                yaml_anchors.setdefault(in_anchor, {})
            else:
                in_anchor = ""
            svc_indent = -1
            cur_svc = ""
            sec_indent = -1
            cur_sec = ""
            i += 1
            continue
        if in_anchor:
            ek, ev_raw = split_kv(item)
            if ek is not None:
                ek = decode_scalar(ek, map_value=False)
                ev = decode_scalar(ev_raw, map_value=True)
                yaml_anchors[in_anchor][ek] = ev
            i += 1
            continue
        if not in_services:
            i += 1
            continue
        if svc_indent < 0 or indent <= svc_indent:
            flush_vol_obj()
            m = re.match(r"^([A-Za-z0-9_.-]+):$", item)
            if m:
                svc_indent = indent
                cur_svc = m.group(1)
                svc_envs.setdefault(cur_svc, {})
                sec_indent = -1
                cur_sec = ""
            i += 1
            continue
        if indent < sec_indent or ((sec_indent < 0 or indent == sec_indent) and not item.startswith("-")):
            flush_vol_obj()
            k_raw, rest = split_kv(item)
            if k_raw is not None and re.match(r"^[A-Za-z0-9_.-]+$", k_raw):
                sec_indent = indent
                key = k_raw
                if key == "environment":
                    cur_sec = "environment"
                    if rest:
                        inline_buf = rest
                        while (
                            (inline_buf.lstrip().startswith("{") and inline_buf.count("{") > inline_buf.count("}"))
                            or (inline_buf.lstrip().startswith("[") and inline_buf.count("[") > inline_buf.count("]"))
                        ) and i + 1 < len(lines):
                            i += 1
                            inline_buf += " " + lines[i].strip()
                        if inline_buf.lstrip().startswith("*"):
                            alias_name = inline_buf.lstrip()[1:].strip()
                            for ek, ev in yaml_anchors.get(alias_name, {}).items():
                                if ev is None:
                                    svc_envs.setdefault(cur_svc, {}).pop(ek, None)
                                else:
                                    svc_envs.setdefault(cur_svc, {})[ek] = ev
                            cur_sec = ""
                        elif inline_buf.lstrip().startswith("{"):
                            for ek, ev in parse_inline_map(inline_buf):
                                svc_envs.setdefault(cur_svc, {})[ek] = ev
                            cur_sec = ""
                        elif inline_buf.lstrip().startswith("["):
                            for entry in parse_inline_list(inline_buf):
                                ek, ev = parse_list_env_entry(entry)
                                if ek is not None:
                                    svc_envs.setdefault(cur_svc, {})[ek] = ev
                            cur_sec = ""
                elif key == "volumes":
                    cur_sec = "volumes"
                    vol_item_indent = -1
                    if rest and rest.lstrip().startswith("[") and cur_svc == "mega2":
                        for entry in parse_inline_list(rest):
                            tgt, src, mtype = parse_volume_mount_pair(entry, resolve_vars=True)
                            if tgt:
                                vol_mounts[tgt] = (mtype, src)
                            cand = parse_volume_entry(entry, resolve_vars=True)
                            if cand:
                                vol_src = cand
                        cur_sec = ""
                else:
                    cur_sec = ""
            elif indent < sec_indent:
                sec_indent = -1
                cur_sec = ""
            i += 1
            continue

        if cur_sec == "environment":
            if item.startswith("-"):
                raw_entry = item[1:].strip()
                ek, ev = parse_list_env_entry(raw_entry)
                if ek is not None:
                    svc_envs.setdefault(cur_svc, {})[ek] = ev
            else:
                ek, ev_raw = split_kv(item)
                if ek is not None:
                    ek = decode_scalar(ek, map_value=False)
                    ev = decode_scalar(ev_raw, map_value=True)
                    svc_envs.setdefault(cur_svc, {})[ek] = ev
        elif cur_sec == "volumes" and cur_svc == "mega2":
            if item.startswith("-"):
                flush_vol_obj()
                vol_item_indent = indent
                raw_entry = item[1:].strip()
                is_quoted_entry = raw_entry.startswith(("'", '"'))
                vk, vv = (None, None) if is_quoted_entry else split_kv(raw_entry)
                if vk in ("type", "source", "target", "read_only", "bind", "volume", "tmpfs", "consistency"):
                    if vk == "type":
                        vol_obj_type = decode_scalar(vv)
                    elif vk == "source":
                        vol_obj_src = decode_scalar(vv)
                    elif vk == "target":
                        vol_obj_target = decode_scalar(vv)
                else:
                    tgt, src, mtype = parse_volume_mount_pair(raw_entry, resolve_vars=True)
                    if tgt:
                        vol_mounts[tgt] = (mtype, src)
                    cand = parse_volume_entry(raw_entry, resolve_vars=True)
                    if cand:
                        vol_src = cand
            elif vol_item_indent >= 0 and indent > vol_item_indent:
                vk, vv = split_kv(item)
                if vk == "type":
                    vol_obj_type = decode_scalar(vv)
                elif vk == "source":
                    vol_obj_src = decode_scalar(vv)
                elif vk == "target":
                    vol_obj_target = decode_scalar(vv)
        i += 1
    flush_vol_obj()
    return svc_envs, vol_src, vol_mounts, False, vol_ro, private_files, top_vols

merged_envs = {}
mega2_vol_mounts = {}
mega2_vol_ro = {}
merged_private = {}
merged_top_vols = {}
compose_volume_source = ""
compose_volume_is_json = False
try:
    for cpath in compose_paths:
        svc_envs, vol_src, vol_mounts, is_json, vol_ro, priv_files, top_vols = parse_compose_file(cpath)
        for svc, env_map in svc_envs.items():
            dst = merged_envs.setdefault(svc, {})
            for k, v in env_map.items():
                if v is None:
                    dst.pop(k, None)
                else:
                    dst[k] = (is_json, v)
        for tgt, mount_pair in vol_mounts.items():
            mtype, src = mount_pair
            norm_tgt = posixpath.normpath(str(tgt))
            mega2_vol_mounts[norm_tgt] = (project_dir, mtype, src, True)
        for tgt_ro, is_ro_flag in vol_ro.items():
            mega2_vol_ro[tgt_ro] = is_ro_flag
        merged_private.update(priv_files)
        merged_top_vols.update(top_vols)
        if vol_src:
            compose_volume_source = vol_src
            compose_volume_is_json = True
except ComposeInterpolationError as exc:
    print(json.dumps({"err": "interpolation_error", "bad": str(exc)}))
    raise SystemExit(0)
except MountedConfigTooLargeError as exc:
    print(json.dumps({"err": "mounted_config_too_large", "path": str(exc)}))
    raise SystemExit(0)
except MountedConfigInvalidError as exc:
    safe_detail = str(exc.detail).replace("\x1f", " ").replace("\r", " ").replace("\n", " ")
    print(json.dumps({"err": "mounted_config_invalid", "bad": exc.code, "policy": safe_detail}))
    raise SystemExit(0)

def resolve_entry(entry, default=""):
    if entry is None:
        return default
    is_json, raw_val = entry
    return raw_val if is_json else resolve_compose_vars(raw_val)

try:
    import tomllib as _tomllib
except ImportError:
    _tomllib = None
PY_A
      cat <<'PY_B'
def is_valid_push_token_entry(entry):
    if not isinstance(entry, dict):
        return False
    name = entry.get("name")
    token = entry.get("token")
    if not isinstance(name, str) or not name.strip():
        return False
    if not isinstance(token, str) or not token.strip():
        return False
    return True

def _toml_bracket_delta(text):
    q = ""
    escaped = False
    delta = 0
    for ch in text:
        if q:
            if q == '"':
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    q = ""
            elif ch == "'":
                q = ""
        else:
            if ch in ("'", '"'):
                q = ch
            elif ch == "[":
                delta += 1
            elif ch == "]":
                delta -= 1
    return delta, bool(q)

def _split_toml_list_items(inner):
    items = []
    cur = []
    q = ""
    escaped = False
    depth = 0
    for ch in inner:
        if q:
            cur.append(ch)
            if q == '"':
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    q = ""
            elif ch == "'":
                q = ""
        else:
            if ch in ("'", '"'):
                q = ch
                cur.append(ch)
            elif ch in ("{", "["):
                depth += 1
                cur.append(ch)
            elif ch in ("}", "]"):
                depth -= 1
                if depth < 0:
                    return None
                cur.append(ch)
            elif ch == "," and depth == 0:
                seg = "".join(cur).strip()
                if not seg:
                    return None
                items.append(seg)
                cur = []
            else:
                cur.append(ch)
    if q or depth != 0:
        return None
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items

def _decode_toml_basic_string(inner, multiline=False):
    esc_map = {"\\": "\\", '"': '"', "n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
    buf = []
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\":
            i += 1
            if i >= n:
                return None
            nxt = inner[i]
            if multiline and (nxt in (" ", "\t", "\n") or inner[i : i + 2] == "\r\n"):
                saw_nl = False
                while i < n:
                    if inner[i : i + 2] == "\r\n":
                        saw_nl = True
                        i += 2
                    elif inner[i] == "\n":
                        saw_nl = True
                        i += 1
                    elif inner[i] in (" ", "\t"):
                        i += 1
                    else:
                        break
                if not saw_nl:
                    return None
                continue
            if nxt in esc_map:
                buf.append(esc_map[nxt])
                i += 1
                continue
            if nxt in ("u", "U"):
                width = 4 if nxt == "u" else 8
                hex_part = inner[i + 1 : i + 1 + width]
                if len(hex_part) != width or not re.fullmatch(r"[0-9a-fA-F]+", hex_part):
                    return None
                cp = int(hex_part, 16)
                if 0xD800 <= cp <= 0xDFFF or cp > 0x10FFFF:
                    return None
                buf.append(chr(cp))
                i += 1 + width
                continue
            return None
        if multiline and inner[i : i + 2] == "\r\n":
            buf.append("\n")
            i += 2
            continue
        code = ord(ch)
        if (code < 0x20 and ch != "\t" and not (multiline and ch == "\n")) or code == 0x7F:
            return None
        buf.append(ch)
        i += 1
    return "".join(buf)

def _parse_toml_scalar_str(raw):
    text = raw.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return _decode_toml_basic_string(text[1:-1], multiline=False)
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        inner = text[1:-1]
        if "'" in inner or any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7F for c in inner):
            return None
        return inner
    return None

_TOML_INVALID = object()

def _parse_toml_datetime(text):
    m = re.fullmatch(
        r"([0-9]{4})-([0-9]{2})-([0-9]{2})(?:[Tt ]([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?(?:([Zz])|([+-])([0-9]{2}):([0-9]{2}))?)?",
        text,
    )
    if m:
        import datetime as _dt
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if m.group(4) is None:
            try:
                return _dt.date(y, mo, d)
            except ValueError:
                return _TOML_INVALID
        hh, mm, ss = int(m.group(4)), int(m.group(5)), int(m.group(6))
        frac = m.group(7)
        us = int((frac + "000000")[:6]) if frac else 0
        tz = None
        if m.group(8):
            tz = _dt.timezone.utc
        elif m.group(9):
            oh, om = int(m.group(10)), int(m.group(11))
            if oh > 23 or om > 59:
                return _TOML_INVALID
            delta = _dt.timedelta(hours=oh, minutes=om)
            tz = _dt.timezone(-delta if m.group(9) == "-" else delta)
        try:
            return _dt.datetime(y, mo, d, hh, mm, ss, us, tzinfo=tz)
        except ValueError:
            return _TOML_INVALID
    m_t = re.fullmatch(r"([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]+))?", text)
    if m_t:
        import datetime as _dt
        frac = m_t.group(4)
        us = int((frac + "000000")[:6]) if frac else 0
        try:
            return _dt.time(int(m_t.group(1)), int(m_t.group(2)), int(m_t.group(3)), us)
        except ValueError:
            return _TOML_INVALID
    return _TOML_INVALID

def _parse_toml_value(raw):
    text = raw.strip()
    if not text:
        return _TOML_INVALID
    v_str = _parse_toml_scalar_str(text)
    if v_str is not None:
        return v_str
    if text == "true":
        return True
    if text == "false":
        return False
    if text in ("inf", "+inf", "-inf", "nan", "+nan", "-nan"):
        return float(text)
    if text.startswith("[") and text.endswith("]"):
        items = _split_toml_list_items(text[1:-1].strip())
        if items is None:
            return _TOML_INVALID
        parsed = []
        for item in items:
            val = _parse_toml_value(item)
            if val is _TOML_INVALID:
                return _TOML_INVALID
            parsed.append(val)
        return parsed
    if text.startswith("{") and text.endswith("}"):
        tbl = _parse_toml_inline_table(text)
        return _TOML_INVALID if tbl is None else tbl
    if re.fullmatch(r"[+-]?(?:0|[1-9][0-9]*(?:_[0-9]+)*)", text):
        return int(text.replace("_", ""), 10)
    if re.fullmatch(r"0x[0-9a-fA-F]+(?:_[0-9a-fA-F]+)*", text):
        return int(text.replace("_", ""), 16)
    if re.fullmatch(r"0o[0-7]+(?:_[0-7]+)*", text):
        return int(text.replace("_", ""), 8)
    if re.fullmatch(r"0b[01]+(?:_[01]+)*", text):
        return int(text.replace("_", ""), 2)
    if ("." in text or "e" in text or "E" in text) and re.fullmatch(
        r"[+-]?(?:0|[1-9][0-9]*(?:_[0-9]+)*)(?:\.[0-9]+(?:_[0-9]+)*)?(?:[eE][+-]?[0-9]+(?:_[0-9]+)*)?",
        text,
    ):
        return float(text.replace("_", ""))
    return _parse_toml_datetime(text)

def _split_toml_kv(raw_line):
    q_in = False
    esc = False
    for idx, ch in enumerate(raw_line):
        if q_in:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                q_in = False
        elif ch == '"':
            q_in = True
        elif ch == "=":
            return raw_line[:idx], raw_line[idx + 1:]
    return None

def _parse_toml_dotted_key(raw_key):
    s = raw_key.strip()
    if not s:
        return None
    parts = []
    i = 0
    n = len(s)
    while True:
        while i < n and s[i] in (" ", "\t"):
            i += 1
        if i >= n:
            return None
        if s[i] == '"':
            j = i + 1
            escaped = False
            closed = False
            while j < n:
                ch = s[j]
                j += 1
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    closed = True
                    break
            if not closed:
                return None
            seg = _parse_toml_scalar_str(s[i:j])
            if seg is None:
                return None
            parts.append(seg)
            i = j
        else:
            m = re.match(r"[A-Za-z0-9_-]+", s[i:])
            if not m:
                return None
            parts.append(m.group(0))
            i += m.end()
        while i < n and s[i] in (" ", "\t"):
            i += 1
        if i == n:
            return tuple(parts)
        if s[i] != ".":
            return None
        i += 1

def _parse_toml_key(raw_key):
    parts = _parse_toml_dotted_key(raw_key)
    if parts is None or len(parts) != 1:
        return None
    return parts[0]

def _assign_toml_dotted_key(target, key_parts, val):
    cur = target
    for seg in key_parts[:-1]:
        existing = cur.get(seg)
        if existing is None:
            nxt = {}
            cur[seg] = nxt
            cur = nxt
        elif isinstance(existing, dict):
            cur = existing
        else:
            return False
    leaf = key_parts[-1]
    if leaf in cur:
        return False
    cur[leaf] = val
    return True

def _parse_toml_inline_table(raw):
    text = raw.strip()
    if not (text.startswith("{") and text.endswith("}")):
        return None
    inner = text[1:-1].strip()
    if not inner:
        return {}
    if inner.endswith(","):
        return None
    items = _split_toml_list_items(inner)
    if items is None:
        return None
    out = {}
    for item in items:
        kv = _split_toml_kv(item)
        if kv is None:
            return None
        k_raw, v_raw = kv
        key_parts = _parse_toml_dotted_key(k_raw)
        if key_parts is None:
            return None
        val = _parse_toml_value(v_raw)
        if val is _TOML_INVALID:
            return None
        if not _assign_toml_dotted_key(out, key_parts, val):
            return None
    return out

def _preprocess_toml_lines(text):
    src = text.replace("\r\n", "\n")
    n = len(src)
    i = 0
    out = []
    while i < n:
        ch = src[i]
        if ch == "#":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if src[i : i + 3] in ("'''", '"""'):
            delim = src[i : i + 3]
            qchar = delim[0]
            i += 3
            if i < n and src[i] == "\n":
                i += 1
            raw_buf = []
            closed = False
            while i < n:
                if src[i : i + 3] == delim:
                    run = 0
                    while i + run < n and src[i + run] == qchar:
                        run += 1
                    if run >= 6:
                        return None
                    if run > 3:
                        raw_buf.append(qchar * (run - 3))
                    i += run
                    closed = True
                    break
                cur = src[i]
                if qchar == '"' and cur == "\\":
                    if i + 1 >= n:
                        return None
                    raw_buf.append(src[i : i + 2])
                    i += 2
                    continue
                raw_buf.append(cur)
                i += 1
            if not closed:
                return None
            raw_inner = "".join(raw_buf)
            if qchar == '"':
                decoded = _decode_toml_basic_string(raw_inner, multiline=True)
                if decoded is None:
                    return None
            else:
                if any((ord(c) < 0x20 and c not in ("\t", "\n")) or ord(c) == 0x7F for c in raw_inner):
                    return None
                decoded = raw_inner
            out.append(json.dumps(decoded, ensure_ascii=False))
            continue
        if ch == "'":
            i += 1
            buf = []
            closed = False
            while i < n:
                cur = src[i]
                if cur == "\n":
                    return None
                if cur == "'":
                    i += 1
                    closed = True
                    break
                if (ord(cur) < 0x20 and cur != "\t") or ord(cur) == 0x7F:
                    return None
                buf.append(cur)
                i += 1
            if not closed:
                return None
            out.append(json.dumps("".join(buf), ensure_ascii=False))
            continue
        if ch == '"':
            out.append(ch)
            i += 1
            escaped = False
            closed = False
            while i < n:
                cur = src[i]
                if cur == "\n":
                    return None
                out.append(cur)
                i += 1
                if escaped:
                    escaped = False
                elif cur == "\\":
                    escaped = True
                elif cur == '"':
                    closed = True
                    break
            if not closed:
                return None
            continue
        out.append(ch)
        i += 1
    return "".join(out).split("\n")

def _mark_toml_header_ancestors(path_kinds, parts):
    for i in range(1, len(parts)):
        prefix = parts[:i]
        existing = path_kinds.get(prefix)
        if existing is None:
            path_kinds[prefix] = "table_implicit"
        elif existing == "inline":
            return False
    return True


def _record_toml_kv_paths(path_kinds, section_parts, key_parts):
    for i in range(1, len(key_parts)):
        prefix = section_parts + key_parts[:i]
        existing = path_kinds.get(prefix)
        if existing is None:
            path_kinds[prefix] = "table_dotted"
        elif existing != "table_dotted":
            return False
    full_path = section_parts + key_parts
    if full_path in path_kinds:
        return False
    path_kinds[full_path] = "inline"
    return True


def _normalize_toml_git_field(field, val):
    if field == "push_auth":
        return val if isinstance(val, str) else ""
    if field in ("anonymous_access", "ssh_receive_pack"):
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, str):
            return val
    return ""

def _extract_toml_git_fields(git_tbl):
    fields = {"push_auth": "", "anonymous_access": "", "ssh_receive_pack": ""}
    if not isinstance(git_tbl, dict):
        return fields
    for field in ("push_auth", "anonymous_access", "ssh_receive_pack"):
        if field in git_tbl:
            fields[field] = _normalize_toml_git_field(field, git_tbl[field])
    return fields

def _normalize_toml_oci_field(val):
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, str):
        return val
    return ""

def _extract_toml_oci_fields(oci_tbl):
    fields = {"enabled": "", "accept_user_tokens": ""}
    if not isinstance(oci_tbl, dict):
        return fields
    for field in ("enabled", "accept_user_tokens"):
        if field in oci_tbl:
            fields[field] = _normalize_toml_oci_field(oci_tbl[field])
    return fields

def _fallback_parse_toml_fields(text, allow_bare_push_tokens=False):
    tokens = []
    monorepo_push_policy = ""
    git_fields = {"push_auth": "", "anonymous_access": "", "ssh_receive_pack": ""}
    oci_fields = {"enabled": "", "accept_user_tokens": ""}
    section_parts = ()
    cur_entry = None
    in_git_push_tokens = False
    saw_aot_tokens = False
    saw_inline_tokens = False
    saw_git_inline = False
    saw_git_table_member = False
    saw_git_array = False
    saw_git_inline_array = False
    path_kinds = {}
    raw_lines = _preprocess_toml_lines(text)
    if raw_lines is None:
        return None
    idx = 0
    n_lines = len(raw_lines)
    while idx < n_lines:
        line = raw_lines[idx].strip(" \t")
        idx += 1
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            if cur_entry is not None:
                tokens.append(cur_entry)
                cur_entry = None
            sec_parts = _parse_toml_dotted_key(line[2:-2])
            if sec_parts is None:
                return None
            if not _mark_toml_header_ancestors(path_kinds, sec_parts):
                return None
            existing_kind = path_kinds.get(sec_parts)
            if existing_kind is not None and existing_kind != "aot":
                return None
            path_kinds[sec_parts] = "aot"
            for stale_path in [
                p for p in path_kinds if len(p) > len(sec_parts) and p[:len(sec_parts)] == sec_parts
            ]:
                del path_kinds[stale_path]
            if sec_parts == ("git",):
                if (
                    saw_git_inline
                    or saw_git_inline_array
                    or saw_git_table_member
                    or saw_aot_tokens
                    or saw_inline_tokens
                ):
                    return None
                saw_git_array = True
            elif sec_parts and sec_parts[0] == "git":
                if saw_git_inline:
                    return None
                if not saw_git_array:
                    saw_git_table_member = True
            in_git_push_tokens = (sec_parts == ("git", "push_tokens")) and not saw_git_array
            section_parts = sec_parts
            if in_git_push_tokens:
                if saw_inline_tokens:
                    return None
                saw_aot_tokens = True
                cur_entry = {}
            continue
        if line.startswith("[") and line.endswith("]"):
            if cur_entry is not None:
                tokens.append(cur_entry)
                cur_entry = None
            sec_parts = _parse_toml_dotted_key(line[1:-1])
            if sec_parts is None:
                return None
            if not _mark_toml_header_ancestors(path_kinds, sec_parts):
                return None
            existing_kind = path_kinds.get(sec_parts)
            if existing_kind not in (None, "table_implicit"):
                return None
            path_kinds[sec_parts] = "table"
            if sec_parts and sec_parts[0] == "git":
                if saw_git_inline or (saw_git_array and sec_parts == ("git",)):
                    return None
                if not saw_git_array:
                    saw_git_table_member = True
            in_git_push_tokens = False
            section_parts = sec_parts
            continue
        kv = _split_toml_kv(line)
        if kv is None:
            return None
        k_raw, v_raw = kv
        val_raw = v_raw.strip()
        if val_raw.startswith("["):
            delta, open_q = _toml_bracket_delta(val_raw)
            if delta < 0 or open_q:
                return None
            while delta > 0:
                if idx >= n_lines:
                    return None
                nxt = raw_lines[idx].strip(" \t")
                idx += 1
                if not nxt:
                    continue
                val_raw = val_raw + " " + nxt
                delta, open_q = _toml_bracket_delta(val_raw)
                if delta < 0 or open_q:
                    return None
        key_parts = _parse_toml_dotted_key(k_raw)
        if key_parts is None:
            return None
        if not _record_toml_kv_paths(path_kinds, section_parts, key_parts):
            return None
        val = _parse_toml_value(val_raw)
        if val is _TOML_INVALID:
            return None
        if in_git_push_tokens:
            if not _assign_toml_dotted_key(cur_entry, key_parts, val):
                return None
        else:
            full_path = section_parts + key_parts
            if full_path == ("monorepo", "push_policy") and path_kinds.get(("monorepo",)) != "aot":
                if isinstance(val, str):
                    monorepo_push_policy = val.strip().lower()
            elif full_path == ("monorepo",) and isinstance(val, dict):
                raw_policy = val.get("push_policy")
                if isinstance(raw_policy, str):
                    monorepo_push_policy = raw_policy.strip().lower()
            if (
                len(full_path) == 2
                and full_path[0] == "oci"
                and full_path[1] in ("enabled", "accept_user_tokens")
                and path_kinds.get(("oci",)) != "aot"
            ):
                oci_fields[full_path[1]] = _normalize_toml_oci_field(val)
            elif full_path == ("oci",) and isinstance(val, dict):
                oci_fields = _extract_toml_oci_fields(val)
            if len(full_path) >= 2 and full_path[0] == "git":
                if saw_git_inline:
                    return None
                if not saw_git_array:
                    saw_git_table_member = True
                    if len(full_path) == 2 and full_path[1] in ("push_auth", "anonymous_access", "ssh_receive_pack"):
                        git_fields[full_path[1]] = _normalize_toml_git_field(full_path[1], val)
            is_target_inline = (
                (allow_bare_push_tokens and full_path == ("push_tokens",))
                or (full_path == ("git", "push_tokens") and not saw_git_array)
            )
            if is_target_inline:
                if saw_aot_tokens or saw_inline_tokens:
                    return None
                saw_inline_tokens = True
                if not isinstance(val, list):
                    return None
                tokens.extend(val)
            elif full_path == ("git",):
                if (
                    saw_aot_tokens
                    or saw_inline_tokens
                    or saw_git_inline
                    or saw_git_table_member
                    or saw_git_array
                ):
                    return None
                if isinstance(val, list):
                    saw_git_array = True
                    saw_git_inline_array = True
                    continue
                if not isinstance(val, dict):
                    return None
                saw_git_inline = True
                git_fields = _extract_toml_git_fields(val)
                if "push_tokens" in val:
                    saw_inline_tokens = True
                    parsed_arr = val["push_tokens"]
                    if not isinstance(parsed_arr, list):
                        return None
                    tokens.extend(parsed_arr)
    if cur_entry is not None:
        tokens.append(cur_entry)
    out_tokens = tokens if (saw_aot_tokens or saw_inline_tokens) else None
    return out_tokens, monorepo_push_policy, git_fields, oci_fields

def _fallback_parse_toml_push_tokens(text, allow_bare_push_tokens=False):
    parsed = _fallback_parse_toml_fields(text, allow_bare_push_tokens=allow_bare_push_tokens)
    return None if parsed is None else parsed[0]

def parse_toml_monorepo_push_policy(text):
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(text)
        except Exception:
            return None
        mono = doc.get("monorepo")
        if isinstance(mono, dict):
            val = mono.get("push_policy")
            if isinstance(val, str):
                return val.strip().lower()
        return ""
    parsed = _fallback_parse_toml_fields(text, allow_bare_push_tokens=False)
    return None if parsed is None else parsed[1]

def parse_toml_git_fields(text):
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(text)
        except Exception:
            return None
        return _extract_toml_git_fields(doc.get("git"))
    parsed = _fallback_parse_toml_fields(text, allow_bare_push_tokens=False)
    return None if parsed is None else parsed[2]

def parse_toml_oci_fields(text):
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(text)
        except Exception:
            return None
        return _extract_toml_oci_fields(doc.get("oci"))
    parsed = _fallback_parse_toml_fields(text, allow_bare_push_tokens=False)
    return None if parsed is None else parsed[3]

def parse_toml_mounted_config(text):
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(text)
        except Exception:
            return None
        mono = doc.get("monorepo")
        raw_policy = mono.get("push_policy") if isinstance(mono, dict) else None
        policy = raw_policy.strip().lower() if isinstance(raw_policy, str) else ""
        git_tbl = doc.get("git")
        tokens = git_tbl.get("push_tokens") if isinstance(git_tbl, dict) else None
        out_tokens = tokens if isinstance(tokens, list) else None
        return out_tokens, policy, _extract_toml_git_fields(git_tbl), _extract_toml_oci_fields(doc.get("oci"))
    return _fallback_parse_toml_fields(text, allow_bare_push_tokens=False)

def parse_toml_push_tokens(text, allow_bare_push_tokens=False):
    if _tomllib is not None:
        try:
            doc = _tomllib.loads(text)
        except Exception:
            return None
        if allow_bare_push_tokens and "push_tokens" in doc:
            tokens = doc.get("push_tokens")
        else:
            git_tbl = doc.get("git")
            tokens = git_tbl.get("push_tokens") if isinstance(git_tbl, dict) else None
        if not isinstance(tokens, list):
            return None
        return tokens
    return _fallback_parse_toml_push_tokens(text, allow_bare_push_tokens=allow_bare_push_tokens)

def parse_push_token_list_value(raw_val):
    text = raw_val.strip()
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except Exception:
        parsed = None
    if parsed is not None:
        return (
            isinstance(parsed, list)
            and len(parsed) > 0
            and all(is_valid_push_token_entry(item) for item in parsed)
        )
    if text.startswith("[") and not text.startswith("[["):
        tokens = parse_toml_push_tokens(f"push_tokens = {text}\n", allow_bare_push_tokens=True)
    else:
        tokens = parse_toml_push_tokens(text, allow_bare_push_tokens=False)
    return bool(tokens) and all(is_valid_push_token_entry(item) for item in tokens)

def evaluate_push_token_env(mega2_env):
    has_any_key = False
    has_main_key = "MEGA_GIT__PUSH_TOKENS" in mega2_env
    main_valid = False
    if has_main_key:
        has_any_key = True
        main_valid = parse_push_token_list_value(resolve_entry(mega2_env["MEGA_GIT__PUSH_TOKENS"], ""))
    whole_indexed_entries = {}
    field_indexed_entries = {}
    malformed_indexed = False
    for k, raw_entry in mega2_env.items():
        if not k.startswith("MEGA_GIT__PUSH_TOKENS__"):
            continue
        has_any_key = True
        suffix = k[len("MEGA_GIT__PUSH_TOKENS__"):]
        parts = suffix.split("__")
        idx = parts[0]
        if not idx or not idx.isascii() or not idx.isdigit() or (len(idx) > 1 and idx.startswith("0")):
            malformed_indexed = True
            continue
        val = resolve_entry(raw_entry, "").strip()
        if len(parts) == 1:
            try:
                obj = json.loads(val)
            except Exception:
                obj = None
            if not isinstance(obj, dict):
                malformed_indexed = True
            else:
                whole_indexed_entries[idx] = obj
        elif len(parts) == 2:
            field = parts[1].lower()
            if field in ("name", "token"):
                field_indexed_entries.setdefault(idx, {})[field] = val
            elif field == "paths":
                field_indexed_entries.setdefault(idx, {})["paths"] = val
            else:
                malformed_indexed = True
        elif len(parts) >= 3 and parts[1].lower() == "paths":
            field_indexed_entries.setdefault(idx, {})["paths"] = val
        else:
            malformed_indexed = True
    if not has_any_key:
        return False, False
    if has_main_key and not main_valid:
        return True, False
    if whole_indexed_entries or field_indexed_entries or malformed_indexed:
        if malformed_indexed:
            return True, False
        if set(whole_indexed_entries) & set(field_indexed_entries):
            return True, False
        indexed_entries = {}
        indexed_entries.update(whole_indexed_entries)
        indexed_entries.update(field_indexed_entries)
        if not indexed_entries:
            return True, False
        return True, all(is_valid_push_token_entry(item) for item in indexed_entries.values())
    return True, main_valid
PY_B
      cat <<'PY_C'
MAX_MOUNTED_CONFIG_BYTES = 1048576

def read_mounted_custom_mega_config(mega2_config, mega2_vol_mounts):
    if not mega2_config or not str(mega2_config).startswith("/"):
        return None
    norm_cfg = posixpath.normpath(str(mega2_config))
    best_tgt = None
    best_mount = None
    for raw_tgt, mount_info in mega2_vol_mounts.items():
        if not raw_tgt or not str(raw_tgt).startswith("/"):
            continue
        norm_tgt = posixpath.normpath(str(raw_tgt))
        if norm_cfg == norm_tgt or norm_tgt == "/" or norm_cfg.startswith(norm_tgt + "/"):
            if best_tgt is None or len(norm_tgt) > len(best_tgt):
                best_tgt = norm_tgt
                best_mount = mount_info
    if best_mount is None:
        return None
    cpath_dir, mtype, raw_src, src_is_json = best_mount
    if mtype not in ("bind", "short"):
        return None
    resolved_src = raw_src if src_is_json else resolve_compose_vars(raw_src)
    if not resolved_src:
        return None
    if mtype == "short" and not resolved_src.startswith(("/", ".", "~")):
        return None
    p_src = Path(os.path.expanduser(resolved_src)) if resolved_src == "~" or resolved_src.startswith("~/") else Path(resolved_src)
    mount_root = p_src if p_src.is_absolute() else (cpath_dir / p_src)
    if norm_cfg == best_tgt:
        rel_parts = ()
    elif best_tgt == "/":
        rel_parts = [p for p in norm_cfg[1:].split("/") if p]
    else:
        rel_parts = [p for p in norm_cfg[len(best_tgt) + 1:].split("/") if p]
    try:
        if mount_root.is_symlink():
            return None
        candidate_path = mount_root
        for part in rel_parts:
            candidate_path = candidate_path / part
            if candidate_path.is_symlink():
                return None
        try:
            st_mode = os.lstat(candidate_path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as exc:
            raise MountedConfigInvalidError(
                "CONFIG_READ_FAILED",
                str(candidate_path),
                f"Mounted Mega2 config file could not be inspected: {candidate_path}",
            ) from exc
        if stat.S_ISLNK(st_mode):
            return None
        if not stat.S_ISREG(st_mode):
            return None
        if not os.access(candidate_path, os.R_OK):
            raise MountedConfigInvalidError(
                "CONFIG_READ_FAILED",
                str(candidate_path),
                f"Mounted Mega2 config file is not readable: {candidate_path}",
            )
        with candidate_path.open("rb") as fh:
            st = os.fstat(fh.fileno())
            if st.st_size > MAX_MOUNTED_CONFIG_BYTES:
                raise MountedConfigTooLargeError(str(candidate_path))
            raw_bytes = fh.read(MAX_MOUNTED_CONFIG_BYTES + 1)
        if len(raw_bytes) > MAX_MOUNTED_CONFIG_BYTES:
            raise MountedConfigTooLargeError(str(candidate_path))
        return raw_bytes.decode("utf-8")
    except (MountedConfigTooLargeError, MountedConfigInvalidError):
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise MountedConfigInvalidError(
            "CONFIG_READ_FAILED",
            str(candidate_path),
            f"Mounted Mega2 config file could not be read as UTF-8: {candidate_path}",
        ) from exc

def verify_custom_mega_config_tokens(mega2_config, mega2_vol_mounts):
    raw_text = read_mounted_custom_mega_config(mega2_config, mega2_vol_mounts)
    if raw_text is None:
        return False
    parsed_mounted = parse_toml_mounted_config(raw_text)
    if parsed_mounted is None:
        raise MountedConfigInvalidError(
            "INVALID_CONFIG",
            str(mega2_config),
            f"Mounted Mega2 config file is not valid TOML: {mega2_config}",
        )
    tokens = parsed_mounted[0]
    return bool(tokens) and all(is_valid_push_token_entry(item) for item in tokens)

def _read_private_overlay_file(path_str, label_name):
    p = Path(path_str)
    try:
        if p.is_symlink():
            return None
        st_mode = os.lstat(p).st_mode
        if stat.S_ISLNK(st_mode) or not stat.S_ISREG(st_mode):
            return None
        if not os.access(p, os.R_OK):
            raise MountedConfigInvalidError("CONFIG_READ_FAILED", str(p), f"Mounted Mega2 config file is not readable: {p}")
        with p.open("rb") as fh:
            if os.fstat(fh.fileno()).st_size > MAX_MOUNTED_CONFIG_BYTES:
                raise MountedConfigTooLargeError(str(p))
            raw_bytes = fh.read(MAX_MOUNTED_CONFIG_BYTES + 1)
        if len(raw_bytes) > MAX_MOUNTED_CONFIG_BYTES:
            raise MountedConfigTooLargeError(str(p))
        return raw_bytes.decode("utf-8")
    except (MountedConfigTooLargeError, MountedConfigInvalidError):
        raise
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise MountedConfigInvalidError("CONFIG_READ_FAILED", str(p), f"Mounted Mega2 config file could not be read: {p}") from exc

def verify_private_gateway_volume_tokens(gateway_profile_path):
    if posixpath.normpath(gateway_profile_path or "") != "/etc/mega2/config.gateway.toml":
        return False
    cfg_m = mega2_vol_mounts.get("/etc/mega2")
    sec_m = mega2_vol_mounts.get("/run/secrets")
    if not (cfg_m and cfg_m[1] == "volume" and cfg_m[2] == "mega2-config" and mega2_vol_ro.get("/etc/mega2")):
        return False
    if not (sec_m and sec_m[1] == "volume" and sec_m[2] == "mega2-secrets" and mega2_vol_ro.get("/run/secrets")):
        return False
    v_cfg = merged_top_vols.get("mega2-config")
    v_sec = merged_top_vols.get("mega2-secrets")
    if not (isinstance(v_cfg, dict) and v_cfg.get("external") is True and re.fullmatch(r"mega2-config-[0-9a-f]{32}", str(v_cfg.get("name") or ""))):
        return False
    if not (isinstance(v_sec, dict) and v_sec.get("external") is True and re.fullmatch(r"mega2-secrets-[0-9a-f]{32}", str(v_sec.get("name") or ""))):
        return False
    priv = dict(merged_private)
    if "config.gateway.toml" not in priv:
        for base_dir_env in ("DL08_TMP_DIR", "DL08_GATEWAY_DIR"):
            d_raw = os.environ.get(base_dir_env, "").strip()
            if not d_raw:
                continue
            gw_json = Path(d_raw) / "gateway.json"
            try:
                if gw_json.is_file() and not gw_json.is_symlink():
                    gw_doc = json.loads(gw_json.read_text(encoding="utf-8"))
                    gw_vols = gw_doc.get("volumes") if isinstance(gw_doc, dict) else None
                    if (
                        isinstance(gw_vols, dict)
                        and (gw_vols.get("mega2-config") or {}).get("name") == v_cfg.get("name")
                        and (gw_vols.get("mega2-secrets") or {}).get("name") == v_sec.get("name")
                        and isinstance(gw_doc.get("x-mega2-private"), dict)
                    ):
                        priv = {str(k): str(v) for k, v in gw_doc["x-mega2-private"].items() if isinstance(v, str)}
                        break
            except Exception:
                continue
    cfg_host = priv.get("config.gateway.toml")
    if not cfg_host:
        return False
    raw_text = _read_private_overlay_file(cfg_host, gateway_profile_path)
    if raw_text is None:
        return False
    parsed_mounted = parse_toml_mounted_config(raw_text)
    if parsed_mounted is None:
        raise MountedConfigInvalidError("INVALID_CONFIG", str(gateway_profile_path), f"Mounted Mega2 config file is not valid TOML: {gateway_profile_path}")
    tokens = parsed_mounted[0]
    return bool(tokens) and all(is_valid_push_token_entry(item) for item in tokens)

try:
    for svc, env_map in merged_envs.items():
        if "MEGA_CEDAR__ENFORCEMENT" in env_map:
            val = resolve_entry(env_map["MEGA_CEDAR__ENFORCEMENT"])
            if val not in ("off", "shadow", "enforce"):
                print(json.dumps({"err": "bad_mode", "bad": val or "<empty>"}))
                raise SystemExit(0)

    state_policy_path = ""
    state_mode = ""
    state_access = ""
    state_db_mode = ""
    if state_arg_explicit or state_path:
        sp_doc = Path(state_path) if state_path else None
        if sp_doc is None or not sp_doc.is_file() or not os.access(sp_doc, os.R_OK):
            print(json.dumps({"err": "invalid_state", "path": state_path or "<empty>"}))
            raise SystemExit(0)
        try:
            doc = json.loads(sp_doc.read_text(encoding="utf-8"))
        except Exception:
            print(json.dumps({"err": "invalid_state", "path": state_path}))
            raise SystemExit(0)
        if not isinstance(doc, dict):
            print(json.dumps({"err": "invalid_state", "path": state_path}))
            raise SystemExit(0)
        vals = doc.get("values")
        if vals is None:
            vals = {}
        elif not isinstance(vals, dict):
            print(json.dumps({"err": "invalid_state", "path": state_path}))
            raise SystemExit(0)
        state_policy_path = vals.get("cedar.policy_path") or ""
        state_mode = vals.get("deployment.mode") or ""
        state_access = vals.get("access.scope") or ""
        state_db_mode = vals.get("database.mode") or ""
        if not all(isinstance(v, str) for v in (state_policy_path, state_mode, state_access, state_db_mode)):
            print(json.dumps({"err": "invalid_state", "path": state_path}))
            raise SystemExit(0)

    eff_mode = "storage-only" if bash_mode_raw == "storage" else (bash_mode_raw or (state_mode if state_arg_explicit else ""))
    eff_access = bash_access_raw or (state_access if state_arg_explicit else "")
    external_megaui = (not base_only) and eff_mode == "megaui" and eff_access == "external" and state_db_mode != "external"

    mega2_env = merged_envs.get("mega2", {})
    mega2_enf = resolve_entry(mega2_env.get("MEGA_CEDAR__ENFORCEMENT"), "")
    active_mode = mega2_enf if mega2_enf in ("shadow", "enforce") else ""
    compose_push_policy = resolve_entry(mega2_env.get("MEGA_MONOREPO__PUSH_POLICY"), "")
    compose_policy_path = resolve_entry(mega2_env.get("MEGA_CEDAR__POLICY_PATH"), "")
    compose_push_auth = resolve_entry(mega2_env.get("MEGA_GIT__PUSH_AUTH"), "")
    compose_anon_access = resolve_entry(mega2_env.get("MEGA_GIT__ANONYMOUS_ACCESS"), "")
    compose_ssh_receive_pack = resolve_entry(mega2_env.get("MEGA_GIT__SSH_RECEIVE_PACK"), "")
    mega2_config = resolve_entry(mega2_env.get("MEGA_CONFIG"), "")
    mega2_profile = resolve_entry(mega2_env.get("MEGA_PROFILE"), "").strip()
    has_mega2_base_env = "MEGA_BASE_DIR" in mega2_env
    mega2_config_norm = (
        posixpath.normpath(mega2_config)
        if mega2_config.startswith("/")
        else mega2_config
    )
    default_mode_config = (
        "/etc/mega2/config-review.toml" if eff_mode == "megaui" else "/etc/mega2/config.toml"
    )
    effective_mega_config = mega2_config_norm or default_mode_config
    is_builtin_review_or_default = mega2_config_norm in (
        "",
        "/etc/mega2/config.toml",
        "/etc/mega2/config-review.toml",
    )
    # Resolve covering bind mounts for the effective container config path (including built-in
    # paths and unset MEGA_CONFIG mode defaults) before applying any built-in defaults.
    custom_config_text = read_mounted_custom_mega_config(effective_mega_config, mega2_vol_mounts)
    has_mounted_config = custom_config_text is not None
    is_default_mega_config = is_builtin_review_or_default and not has_mounted_config
    custom_push_policy = ""
    custom_push_auth = ""
    custom_anon_access = ""
    custom_ssh_receive_pack = ""
    custom_oci_enabled = ""
    custom_oci_accept_user_tokens = ""
    custom_config_has_push_tokens = False
    if custom_config_text is not None:
        parsed_mounted = parse_toml_mounted_config(custom_config_text)
        if parsed_mounted is None:
            raise MountedConfigInvalidError(
                "INVALID_CONFIG",
                effective_mega_config,
                f"Mounted Mega2 config file is not valid TOML: {effective_mega_config}",
            )
        custom_tokens, custom_push_policy, parsed_custom_git, parsed_custom_oci = parsed_mounted
        custom_push_auth = parsed_custom_git.get("push_auth", "")
        custom_anon_access = parsed_custom_git.get("anonymous_access", "")
        custom_ssh_receive_pack = parsed_custom_git.get("ssh_receive_pack", "")
        custom_oci_enabled = parsed_custom_oci.get("enabled", "")
        custom_oci_accept_user_tokens = parsed_custom_oci.get("accept_user_tokens", "")
        custom_config_has_push_tokens = bool(custom_tokens) and all(
            is_valid_push_token_entry(item) for item in custom_tokens
        )
    effective_push_policy = (
        compose_push_policy
        or custom_push_policy
        or ("review" if effective_mega_config == "/etc/mega2/config-review.toml" else "")
        or ("review" if (eff_mode == "megaui" and is_default_mega_config) else "")
    )
    effective_push_auth = compose_push_auth or custom_push_auth
    effective_push_auth_norm = effective_push_auth.strip().lower()
    effective_anon_access = compose_anon_access or custom_anon_access
    effective_ssh_receive_pack = compose_ssh_receive_pack or custom_ssh_receive_pack
    effective_ssh_receive_pack_true = effective_ssh_receive_pack.strip().lower() in ("true", "1", "yes", "on")
    push_token_env_present, has_valid_push_token_env = evaluate_push_token_env(mega2_env)
    gateway_profile_path = (
        posixpath.join(posixpath.dirname(effective_mega_config), f"config.{mega2_profile}.toml")
        if mega2_profile
        else ""
    )
    gateway_profile_has_push_tokens = (
        mega2_profile == "gateway"
        and eff_mode != "megaui"
        and eff_access != "local"
        and (
            verify_custom_mega_config_tokens(gateway_profile_path, mega2_vol_mounts)
            or verify_private_gateway_volume_tokens(gateway_profile_path)
        )
    )
    if push_token_env_present:
        # An explicit MEGA_GIT__PUSH_TOKENS* setting (including "[]") takes precedence over
        # profile/config provisioning in the final merged model.
        has_provisioned_push_tokens = has_valid_push_token_env
    else:
        # All installer call sites (apply_stack, dlwb_prepare_override) set eff_mode/eff_access and
        # require verified custom_config_has_push_tokens or verified gateway profile mounts. The
        # unmounted fallback only applies to context-free direct guard calls (e.g. DL-08's
        # test_dl08_base_only_guard_defers_pairing_and_allows_custom_mega_config in
        # test_traces_cedar_schema.py) that pass an unmounted custom MEGA_CONFIG without MODE/ACCESS.
        has_provisioned_push_tokens = (
            custom_config_has_push_tokens
            or gateway_profile_has_push_tokens
            or (not eff_mode and not eff_access and not is_default_mega_config and not has_mounted_config)
        )
    compose_oci_enabled = resolve_entry(mega2_env.get("MEGA_OCI__ENABLED"), "")
    compose_oci_accept_user_tokens = resolve_entry(mega2_env.get("MEGA_OCI__ACCEPT_USER_TOKENS"), "")
    effective_oci_enabled = (compose_oci_enabled or custom_oci_enabled).strip().lower()
    effective_oci_accept_user_tokens = (compose_oci_accept_user_tokens or custom_oci_accept_user_tokens).strip().lower()
    oci_effectively_disabled = effective_oci_enabled in ("", "false", "0", "no", "off")
    oci_user_tokens_true = effective_oci_accept_user_tokens in ("true", "1", "yes", "on")
    storage_only_implicit_none = (
        not has_mounted_config
        and effective_push_auth == ""
        and (
            state_mode == "storage-only"
            or mega2_config_norm == "/etc/mega2/config.toml"
            or (has_mega2_base_env and mega2_config == "")
        )
    )
    effective_push_is_none = (
        effective_push_auth_norm == "none"
        or (not base_only and storage_only_implicit_none)
    )

    if effective_push_auth != "" and effective_push_auth_norm not in ("token", "none"):
        print(json.dumps({"err": "invalid_push_auth", "bad": effective_push_auth}))
        raise SystemExit(0)

    if effective_push_policy == "review" and effective_push_is_none:
        print(json.dumps({"err": "review_push_auth_none"}))
        raise SystemExit(0)

    if not base_only:
        if effective_push_policy == "review" and effective_push_auth_norm == "token":
            print(json.dumps({"err": "git_push_auth_review_token"}))
            raise SystemExit(0)
        if (effective_push_auth_norm == "token" or effective_push_is_none) and effective_ssh_receive_pack_true:
            print(json.dumps({"err": "git_push_auth_receive_pack"}))
            raise SystemExit(0)
        if effective_push_is_none and effective_anon_access.strip().lower() == "false":
            print(json.dumps({"err": "git_push_auth_none_anon_false"}))
            raise SystemExit(0)
        if (
            effective_push_policy != "review"
            and effective_push_auth_norm == "token"
            and not has_provisioned_push_tokens
        ):
            print(json.dumps({"err": "git_push_auth_trunk_token_unprovisioned"}))
            raise SystemExit(0)
        if oci_effectively_disabled and oci_user_tokens_true:
            print(json.dumps({"err": "oci_flag_conflict"}))
            raise SystemExit(0)

    if external_megaui and mega2_enf != "enforce":
        print(json.dumps({"err": "external_megaui_requires_enforce", "actual": mega2_enf or "unset"}))
        raise SystemExit(0)

    if not active_mode:
        if (
            effective_push_policy == "trunk"
            and effective_push_auth == ""
            and not storage_only_implicit_none
            and (not base_only or is_default_mega_config)
        ):
            print(json.dumps({"err": "trunk_push_auth_missing"}))
            raise SystemExit(0)
        print(json.dumps({"err": ""}))
        raise SystemExit(0)

    if not base_only and compose_push_policy != "review":
        print(json.dumps({"err": "needs_review", "active": active_mode, "policy": compose_push_policy or "unset"}))
        raise SystemExit(0)

    if effective_push_is_none:
        if base_only and compose_push_policy == "trunk":
            print(json.dumps({"err": "needs_review", "active": active_mode, "policy": compose_push_policy}))
            raise SystemExit(0)
        print(json.dumps({"err": "review_push_auth_none"}))
        raise SystemExit(0)

    resolved_volume_source = (
        compose_volume_source
        if (compose_volume_is_json or not compose_volume_source)
        else resolve_compose_vars(compose_volume_source)
    )
    if resolved_volume_source:
        effective_policy_path = resolved_volume_source
    elif compose_policy_path == CONTAINER_POLICY:
        effective_policy_path = state_policy_path
    else:
        effective_policy_path = compose_policy_path or state_policy_path

    if state_policy_path:
        sp = Path(state_policy_path)
        if not sp.is_file() or not os.access(sp, os.R_OK):
            print(json.dumps({"err": "missing_policy", "path": state_policy_path}))
            raise SystemExit(0)

    if effective_policy_path:
        if effective_policy_path != state_policy_path:
            p = Path(effective_policy_path)
            if not p.is_file() or not os.access(p, os.R_OK):
                print(json.dumps({"err": "missing_policy", "path": effective_policy_path}))
                raise SystemExit(0)
        if resolved_volume_source and state_policy_path and resolved_volume_source != state_policy_path:
            print(json.dumps({"err": "mismatch_policy", "vol": resolved_volume_source, "state": state_policy_path}))
            raise SystemExit(0)
except ComposeInterpolationError as exc:
    print(json.dumps({"err": "interpolation_error", "bad": str(exc)}))
    raise SystemExit(0)
except MountedConfigTooLargeError as exc:
    print(json.dumps({"err": "mounted_config_too_large", "path": str(exc)}))
    raise SystemExit(0)
except MountedConfigInvalidError as exc:
    safe_detail = str(exc.detail).replace("\x1f", " ").replace("\r", " ").replace("\n", " ")
    print(json.dumps({"err": "mounted_config_invalid", "bad": exc.code, "policy": safe_detail}))
    raise SystemExit(0)

print(json.dumps({"err": ""}))
PY_C
    } | DL08_GATEWAY_DIR="${GATEWAY_DIR:-}" DL08_TMP_DIR="${TMP_DIR:-}" python3 -I -B - "$candidate_state" "$base_only" "$state_arg_explicit" "$bash_mode" "$bash_access" "$compose_dir" "${compose_files[@]}"
  ) || guard_rc=$?
  if [[ "$guard_rc" -ne 0 ]]; then
    die "$(ui_text "无法校验 Cedar / 推送策略配置。" "Failed to validate Cedar / push policy configuration.")"
  fi
  local decode_out="" decode_rc=0
  local err_kind="" err_arg1="" err_arg2=""
  decode_out=$(python3 -I -B -c 'import json,sys
d=json.loads(sys.argv[1])
if not isinstance(d, dict) or not isinstance(d.get("err"), str) or d["err"] == "OK":
    raise SystemExit(1)
err = "OK" if d["err"] == "" else d["err"]
print(err, d.get("bad", d.get("actual", d.get("active", d.get("path", d.get("vol",""))))), d.get("policy", d.get("state","")), sep="\x1f")' "$guard_out") || decode_rc=$?
  if [[ "$decode_rc" -ne 0 || -z "$decode_out" ]]; then
    die "$(ui_text "无法解析 Cedar / 推送策略校验结果。" "Failed to decode Cedar / push policy validation result.")"
  fi
  if ! IFS=$'\x1f' read -r err_kind err_arg1 err_arg2 <<< "$decode_out"; then
    die "$(ui_text "无法读取 Cedar / 推送策略校验结果。" "Failed to read Cedar / push policy validation result.")"
  fi
  case "$err_kind" in
    OK) return 0 ;;
    bad_mode)
      CEDAR_BAD=$err_arg1
      die "$(ui_text "这个 Compose 文件把 MEGA_CEDAR__ENFORCEMENT 设成了 ${CEDAR_BAD}。本机安装只接受 off、shadow 或 enforce。" "The Compose file sets MEGA_CEDAR__ENFORCEMENT to ${CEDAR_BAD}. Local installation accepts off, shadow, or enforce.")"
      ;;
    interpolation_error)
      die "$(ui_text "Compose 变量替换校验失败：${err_arg1}" "Invalid Compose variable interpolation: ${err_arg1}")"
      ;;
    mounted_config_too_large)
      printf '%s\n' '{"error":{"code":"CONFIG_TOO_LARGE","message":"Mounted Mega2 config file exceeds the 1 MiB size limit."}}' >&2
      die "$(ui_text "挂载的 Mega2 配置文件超过 1 MiB 大小限制：${err_arg1}" "Mounted Mega2 config file exceeds the 1 MiB size limit: ${err_arg1}")"
      ;;
    mounted_config_invalid)
      python3 -I -B -c 'import json,sys; sys.stderr.write(json.dumps({"error":{"code":sys.argv[1],"key":"mega.config","message":sys.argv[2]}}, ensure_ascii=False) + "\n")' "$err_arg1" "$err_arg2"
      die "$(ui_text "挂载的 Mega2 配置文件无法读取或不是有效的 TOML：${err_arg2}" "Mounted Mega2 config file could not be read or is not valid TOML: ${err_arg2}")"
      ;;
    external_megaui_requires_enforce)
      die "$(ui_text "外部访问（ACCESS=external）的 MegaUI 部署要求最终 MEGA_CEDAR__ENFORCEMENT 为 enforce（当前为 ${err_arg1}）。" "External-access MegaUI deployments require final MEGA_CEDAR__ENFORCEMENT=enforce (got ${err_arg1}).")"
      ;;
    invalid_push_auth)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"Effective MEGA_GIT__PUSH_AUTH must be token or none."}}' >&2
      die "$(ui_text "GIT_PUSH_AUTH_CONFLICT：有效 MEGA_GIT__PUSH_AUTH 必须为 token 或 none（当前为 ${err_arg1}）。" "GIT_PUSH_AUTH_CONFLICT: effective MEGA_GIT__PUSH_AUTH must be token or none (got ${err_arg1}).")"
      ;;
    review_push_auth_none)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"The Compose configuration sets monorepo.push_policy=review while effective git.push_auth is none (validate.rs requires monorepo.push_policy=trunk when push_auth=none; use megaui mode)."}}' >&2
      die "$(ui_text "Compose 配置将 monorepo.push_policy 设为 review，但有效 git.push_auth 为 none（validate.rs 要求 push_auth=none 仅用于 trunk；请改用 megaui 模式）。" "The Compose configuration sets monorepo.push_policy=review while effective git.push_auth is none (validate.rs requires monorepo.push_policy=trunk when push_auth=none; use megaui mode).")"
      ;;
    git_push_auth_review_token)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"Effective MEGA_GIT__PUSH_AUTH=token cannot be combined with monorepo.push_policy=review (validate.rs requires monorepo.push_policy=trunk when git.push_auth is set)."}}' >&2
      die "$(ui_text "GIT_PUSH_AUTH_CONFLICT：Compose 配置将 monorepo.push_policy 设为 review，但有效 git.push_auth 为 token（validate.rs 要求设置 git.push_auth 时必须使用 monorepo.push_policy=trunk）。" "GIT_PUSH_AUTH_CONFLICT: Compose sets monorepo.push_policy=review while effective git.push_auth is token (validate.rs requires monorepo.push_policy=trunk when git.push_auth is set).")"
      ;;
    git_push_auth_receive_pack)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"Effective MEGA_GIT__PUSH_AUTH cannot be combined with MEGA_GIT__SSH_RECEIVE_PACK=true (validate.rs requires git.ssh_receive_pack=false when git.push_auth is set)."}}' >&2
      die "$(ui_text "GIT_PUSH_AUTH_CONFLICT：有效 MEGA_GIT__PUSH_AUTH 不能与 MEGA_GIT__SSH_RECEIVE_PACK=true 同时启用（validate.rs 要求设置 git.push_auth 时必须保持 git.ssh_receive_pack=false）。" "GIT_PUSH_AUTH_CONFLICT: effective MEGA_GIT__PUSH_AUTH cannot be combined with MEGA_GIT__SSH_RECEIVE_PACK=true (validate.rs requires git.ssh_receive_pack=false when git.push_auth is set).")"
      ;;
    git_push_auth_none_anon_false)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"Effective MEGA_GIT__PUSH_AUTH=none cannot be combined with MEGA_GIT__ANONYMOUS_ACCESS=false (installer policy: git.push_auth=none allows anonymous writes while git.anonymous_access=false closes reads)."}}' >&2
      die "$(ui_text "GIT_PUSH_AUTH_CONFLICT：有效 MEGA_GIT__PUSH_AUTH=none 不能与 MEGA_GIT__ANONYMOUS_ACCESS=false 同时使用（安装器策略：git.push_auth=none 允许匿名写入，而 git.anonymous_access=false 关闭匿名读取）。" "GIT_PUSH_AUTH_CONFLICT: effective MEGA_GIT__PUSH_AUTH=none cannot be combined with MEGA_GIT__ANONYMOUS_ACCESS=false (installer policy: git.push_auth=none allows anonymous writes while git.anonymous_access=false closes reads).")"
      ;;
    git_push_auth_trunk_token_unprovisioned)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"Effective MEGA_GIT__PUSH_AUTH=token in trunk mode requires provisioned [[git.push_tokens]] (only external storage-only gateway or a custom config provisions push tokens)."}}' >&2
      die "$(ui_text "GIT_PUSH_AUTH_CONFLICT：trunk 模式下启用 MEGA_GIT__PUSH_AUTH=token 需要已预置的 [[git.push_tokens]]（仅外部访问 storage-only 网关或自定义配置会预置推送令牌）。" "GIT_PUSH_AUTH_CONFLICT: effective MEGA_GIT__PUSH_AUTH=token in trunk mode requires provisioned [[git.push_tokens]] (only external storage-only gateway or a custom config provisions push tokens).")"
      ;;
    oci_flag_conflict)
      printf '%s\n' '{"error":{"code":"OCI_FLAG_CONFLICT","key":"oci.accept_user_tokens","message":"Effective MEGA_OCI__ACCEPT_USER_TOKENS=true cannot be combined with disabled OCI (MEGA_OCI__ENABLED=false). Pass --set oci.accept_user_tokens=false or enable OCI."}}' >&2
      die "$(ui_text "OCI_FLAG_CONFLICT：关闭 OCI（MEGA_OCI__ENABLED=false）时不能启用 MEGA_OCI__ACCEPT_USER_TOKENS=true；请显式传入 --set oci.accept_user_tokens=false 或启用 OCI。" "OCI_FLAG_CONFLICT: MEGA_OCI__ACCEPT_USER_TOKENS=true cannot be combined with disabled OCI (MEGA_OCI__ENABLED=false); pass --set oci.accept_user_tokens=false or enable OCI.")"
      ;;
    trunk_push_auth_missing)
      printf '%s\n' '{"error":{"code":"GIT_PUSH_AUTH_CONFLICT","key":"git.push_auth","message":"The Compose configuration sets monorepo.push_policy=trunk without an explicit MEGA_GIT__PUSH_AUTH (validate.rs requires explicit git.push_auth=token or none for trunk)."}}' >&2
      die "$(ui_text "Compose 配置将 monorepo.push_policy 设为 trunk，但缺少显式 MEGA_GIT__PUSH_AUTH（validate.rs 要求 trunk 显式配置 git.push_auth=token 或 none）。" "The Compose configuration sets monorepo.push_policy=trunk without an explicit MEGA_GIT__PUSH_AUTH (validate.rs requires explicit git.push_auth=token or none for trunk).")"
      ;;
    needs_review)
      die "$(ui_text "Compose 文件启用了 Cedar ${err_arg1}，但 monorepo.push_policy=${err_arg2}（需要 review）。" "The Compose file enables Cedar ${err_arg1} with monorepo.push_policy=${err_arg2} (requires review).")"
      ;;
    missing_policy)
      die "$(ui_text "Cedar 策略文件不存在、不可读或不是普通文件：${err_arg1}" "Cedar policy file does not exist, is unreadable, or is not a regular file: ${err_arg1}")"
      ;;
    mismatch_policy)
      die "$(ui_text "Cedar 策略挂载源与状态路径不一致：${err_arg1} != ${err_arg2}" "Cedar policy bind source does not match resolved state path: ${err_arg1} != ${err_arg2}")"
      ;;
    invalid_state)
      die "$(ui_text "Cedar / 部署状态文件缺失、不可读或 JSON 无效：${err_arg1}" "Cedar / deployment state file is missing, unreadable, or invalid JSON: ${err_arg1}")"
      ;;
    *)
      die "$(ui_text "Cedar / 推送策略校验失败。" "Cedar / push policy validation failed.")"
      ;;
  esac
}

# DL-28: restore Feishu credentials (and canonical inherited OTP HMAC key) from saved megaui-next config / env_file.
dl28_load_saved_feishu_creds() {
  local settings_json="${1:-}" env_file="${2:-}" k="" v=""
  local priv_key="" tmp_creds=""
  DL28_SAVED_FEISHU_APP_ID=""
  DL28_SAVED_FEISHU_APP_SECRET=""
  DL28_SAVED_FEISHU_OTP_KEY=""
  if [[ -n "${GATEWAY_DIR:-}" ]]; then
    priv_key="${GATEWAY_DIR}/private/ENTERPRISE_OTP_HMAC_KEY"
  fi
  tmp_creds=$(umask 077; mktemp "${TMP_DIR:-${TMPDIR:-/tmp}}/dl28-feishu-creds.XXXXXX") || return 1
  if ! run_python_code 'import base64, json, os, re, stat, sys
from pathlib import Path

settings_path, env_path, priv_key_path = sys.argv[1], sys.argv[2], sys.argv[3]
keys = ("FEISHU_APP_ID", "FEISHU_APP_SECRET", "ENTERPRISE_OTP_HMAC_KEY")
found = {}
if settings_path and os.path.isfile(settings_path):
    try:
        doc = json.loads(Path(settings_path).read_text(encoding="utf-8"))
        env = ((doc.get("services") or {}).get("megaui-next") or {}).get("environment")
        if isinstance(env, dict):
            for k in keys:
                val = env.get(k)
                if val is not None and str(val) != "":
                    found[k] = str(val).replace("$$", "$")
        elif isinstance(env, list):
            for item in env:
                if isinstance(item, str) and "=" in item:
                    k, v = item.split("=", 1)
                    if k in keys and v != "":
                        found[k] = v.replace("$$", "$")
    except Exception:
        pass
if env_path and os.path.lexists(env_path):
    if os.path.islink(env_path) or not os.path.isfile(env_path):
        sys.stderr.write("UNSAFE_CREDENTIAL_FILE: megaui-next.env is not a regular file.\n")
        sys.exit(2)
    st = os.lstat(env_path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        sys.stderr.write("UNSAFE_CREDENTIAL_FILE: megaui-next.env has unsafe ownership or type.\n")
        sys.exit(2)
    if any(not found.get(k) for k in keys):
        for raw in Path(env_path).read_text(encoding="utf-8").splitlines():
            if "=" in raw:
                k, v = raw.split("=", 1)
                if k in keys and v != "" and k not in found:
                    found[k] = v
has_live_otp_file = bool(priv_key_path and os.path.lexists(priv_key_path))
if has_live_otp_file:
    if os.path.islink(priv_key_path):
        sys.stderr.write("UNSAFE_CREDENTIAL_FILE: ENTERPRISE_OTP_HMAC_KEY file must not be a symlink.\n")
        sys.exit(2)
    found.pop("ENTERPRISE_OTP_HMAC_KEY", None)
elif "ENTERPRISE_OTP_HMAC_KEY" in found:
    raw_k = found["ENTERPRISE_OTP_HMAC_KEY"]
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", raw_k) or "=" in raw_k:
        sys.stderr.write("INVALID_OTP_HMAC_KEY: inherited ENTERPRISE_OTP_HMAC_KEY must be an unpadded base64url encoding of 32 bytes.\n")
        sys.exit(2)
    try:
        decoded = base64.urlsafe_b64decode(raw_k + "=")
    except Exception:
        sys.stderr.write("INVALID_OTP_HMAC_KEY: inherited ENTERPRISE_OTP_HMAC_KEY is invalid.\n")
        sys.exit(2)
    if len(decoded) != 32 or base64.urlsafe_b64encode(decoded).rstrip(b"=").decode("ascii") != raw_k:
        sys.stderr.write("INVALID_OTP_HMAC_KEY: inherited ENTERPRISE_OTP_HMAC_KEY is non-canonical.\n")
        sys.exit(2)
for k in keys:
    if found.get(k):
        sys.stdout.write(f"{k}\0{found[k]}\0")
' "$settings_json" "$env_file" "$priv_key" >"$tmp_creds"; then
    rm -f "$tmp_creds"
    return 1
  fi
  while IFS= read -r -d '' k && IFS= read -r -d '' v; do
    case "$k" in
      FEISHU_APP_ID) DL28_SAVED_FEISHU_APP_ID="$v" ;;
      FEISHU_APP_SECRET) DL28_SAVED_FEISHU_APP_SECRET="$v" ;;
      ENTERPRISE_OTP_HMAC_KEY) DL28_SAVED_FEISHU_OTP_KEY="$v" ;;
    esac
  done <"$tmp_creds"
  rm -f "$tmp_creds"
}

dl28_cache_state_secrets() {
  local state_file="${1:-}" val=""
  [[ -n "$state_file" && -f "$state_file" && ! -L "$state_file" ]] || return 0
  DL28_STATE_SECRETS=()
  while IFS= read -r -d '' val; do
    [[ -n "$val" ]] && DL28_STATE_SECRETS+=("$val")
  done < <(run_python_code 'import json, sys
from pathlib import Path
doc = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
vals = doc.get("values") or {}
seen = []
for k in (
    "megaui.feishu.app_id", "megaui.feishu.app_secret", "megaui.feishu.otp_hmac_key",
    "megaui.smtp_password", "megaui.resend_key", "megaui.google_secret",
    "megaui.github_secret", "megaui.sms.auth_token", "ai.api_key",
):
    v = vals.get(k)
    if isinstance(v, str) and v and v != "<redacted>" and v not in seen:
        seen.append(v)
for v in sorted(seen, key=len, reverse=True):
    sys.stdout.write(v + "\0")
' "$state_file" 2>/dev/null || true)
}

dl28_refresh_secret_cache() {
  local p k="" _line=""
  DL28_RUNTIME_OTP_KEY=""
  for p in "${AUTHORITY_ROOT:-}/private/ENTERPRISE_OTP_HMAC_KEY" "${GATEWAY_DIR:-}/private/ENTERPRISE_OTP_HMAC_KEY"; do
    if [[ -n "$p" && -f "$p" && ! -L "$p" ]]; then
      k=""
      while IFS= read -r _line || [[ -n "$_line" ]]; do
        _line="${_line#"${_line%%[![:space:]]*}"}"
        _line="${_line%"${_line##*[![:space:]]}"}"
        if [[ -n "$_line" ]]; then
          k="$_line"
          break
        fi
      done <"$p" 2>/dev/null
      if [[ -n "$k" ]]; then
        DL28_RUNTIME_OTP_KEY="$k"
        break
      fi
    fi
  done
}

dl28_collect_secret_values() {
  local val=""
  for val in \
      "${FEISHU_APP_ID:-}" "${MEGA2_FEISHU_APP_ID:-}" "${DL_FEISHU_APP_ID:-}" "${DL_SAVED_FEISHU_APP_ID:-}" "${DL28_SAVED_FEISHU_APP_ID:-}" \
      "${FEISHU_APP_SECRET:-}" "${MEGA2_FEISHU_APP_SECRET:-}" "${DL_FEISHU_APP_SECRET:-}" "${DL_SAVED_FEISHU_APP_SECRET:-}" "${DL28_SAVED_FEISHU_APP_SECRET:-}" \
      "${ENTERPRISE_OTP_HMAC_KEY:-}" "${MEGA2_ENTERPRISE_OTP_HMAC_KEY:-}" "${DL_FEISHU_OTP_KEY:-}" "${DL_SAVED_FEISHU_OTP_KEY:-}" "${DL28_SAVED_FEISHU_OTP_KEY:-}" "${DL28_RUNTIME_OTP_KEY:-}" \
      "${SMTP_PASS:-}" "${MEGA2_SMTP_PASS:-}" "${DL_SMTP_PASS:-}" "${DL_SAVED_SMTP_PASS:-}" "${DL28_SAVED_SMTP_PASS:-}" \
      "${RESEND_KEY:-}" "${MEGA2_RESEND_API_KEY:-}" "${DL_RESEND_KEY:-}" "${DL_SAVED_RESEND_KEY:-}" "${DL28_SAVED_RESEND_KEY:-}" \
      "${GOOGLE_SECRET:-}" "${MEGA2_GOOGLE_CLIENT_SECRET:-}" "${DL_GOOGLE_SECRET:-}" "${DL_SAVED_GOOGLE_SECRET:-}" "${DL28_SAVED_GOOGLE_SECRET:-}" \
      "${GITHUB_SECRET:-}" "${MEGA2_GITHUB_CLIENT_SECRET:-}" "${DL_GITHUB_SECRET:-}" "${DL_SAVED_GITHUB_SECRET:-}" "${DL28_SAVED_GITHUB_SECRET:-}" \
      "${SMS_AUTH_TOKEN:-}" "${MEGA2_SMS_AUTH_TOKEN:-}" "${DL_SMS_AUTH_TOKEN:-}" \
      "${AI_KEY:-}" "${MEGA2_AI_API_KEY:-}" "${DL_AI_KEY:-}" "${DL_SAVED_AI_KEY:-}" "${DL28_SAVED_AI_KEY:-}" \
      ${DL28_STATE_SECRETS[@]+"${DL28_STATE_SECRETS[@]}"}; do
    if [[ -n "$val" && "$val" != "<redacted>" ]]; then
      printf '%s\0' "$val"
    fi
  done
}

# DL-28: redact Feishu and MegaUI secrets in a single pass against the original line
# (merging overlapping spans and longest-first values before replacement).
dl28_redact_stream() {
  if [[ -z "${DL28_RUNTIME_OTP_KEY:-}" ]]; then
    dl28_refresh_secret_cache
  fi
  PYTHONUNBUFFERED=1 python3 -I -B -c '
import json, os, re, sys

with os.fdopen(6, "rb") as fd:
    raw = fd.read()
raw_secrets = {
    s for s in raw.decode("utf-8", errors="replace").split("\0") if s and s != "<redacted>"
}
variants = set()
for s in raw_secrets:
    variants.add(s)
    if "$" in s:
        variants.add(s.replace("$", "$$"))
for v in list(variants):
    for esc in (json.dumps(v)[1:-1], json.dumps(v, ensure_ascii=False)[1:-1]):
        if esc:
            variants.add(esc)
secrets = sorted(variants, key=len, reverse=True)
keys = (
    r"FEISHU_APP_ID|FEISHU_APP_SECRET|ENTERPRISE_OTP_HMAC_KEY|SMTP_PASS|RESEND_API_KEY|"
    r"GOOGLE_CLIENT_SECRET|GITHUB_CLIENT_SECRET|SMS_AUTH_TOKEN|AI_API_KEY|"
    r"megaui\.feishu\.app_id|megaui\.feishu\.app_secret|megaui\.feishu\.otp_hmac_key|"
    r"megaui\.sms\.auth_token|megaui\.smtp_password|megaui\.resend_key|"
    r"megaui\.google_secret|megaui\.github_secret|ai\.api_key"
)
key_re = re.compile(
    "(?:\"?(?:" + keys + ")\"?(?:\\s*:\\s*|=))"
    "(\"(?:[^\"\\\\]|\\\\.)*\"|\x27[^\x27]*\x27|[^\\]\\s,}]+)"
)

def redact_text(line):
    spans = [(m.start(1), m.end(1)) for m in key_re.finditer(line)]
    for s in secrets:
        start = 0
        while True:
            idx = line.find(s, start)
            if idx < 0:
                break
            spans.append((idx, idx + len(s)))
            start = idx + 1
    if not spans:
        return line
    spans.sort(key=lambda item: (item[0], -item[1]))
    merged = []
    for s_idx, e_idx in spans:
        if merged and s_idx <= merged[-1][1]:
            if e_idx > merged[-1][1]:
                merged[-1] = (merged[-1][0], e_idx)
        else:
            merged.append((s_idx, e_idx))
    out = []
    pos = 0
    for s_idx, e_idx in merged:
        out.append(line[pos:s_idx])
        out.append("<redacted>")
        pos = e_idx
    out.append(line[pos:])
    return "".join(out)

while True:
    raw_line = sys.stdin.readline()
    if not raw_line:
        break
    line = raw_line[:-1] if raw_line.endswith("\n") else raw_line
    sys.stdout.write(redact_text(line) + "\n")
    sys.stdout.flush()
' 6< <(dl28_collect_secret_values)
}

dl28_redact_line() {
  if [[ -z "${DL28_RUNTIME_OTP_KEY:-}" ]]; then
    dl28_refresh_secret_cache
  fi
  printf '%s\n' "${1:-}" | dl28_redact_stream
}

dl28_append_log() {
  local text="${1:-}"
  [[ -n "$text" && -n "${TUI_LOG:-}" && "${TUI_LOG:-}" != "/dev/null" ]] || return 0
  dl28_refresh_secret_cache
  printf '%s\n' "$text" | dl28_redact_stream >>"$TUI_LOG" 2>/dev/null || true
}

# Pipe-based log redaction wrappers run "$@" on the left side of a pipeline
# (in a subshell); callers must not rely on shell-variable mutations from "$@".
dl28_run_stderr_to_log() {
  local fallback_stderr=0
  if [[ "${1:-}" == "--fallback-stderr" ]]; then
    fallback_stderr=1
    shift
  fi
  if [[ -z "${TUI_LOG:-}" || "${TUI_LOG:-}" == "/dev/null" ]]; then
    if [[ "$fallback_stderr" == 1 ]]; then
      dl28_refresh_secret_cache
      local -a ps
      { "$@" 2>&1 1>&5 5>&- | dl28_redact_stream >&2; } 5>&1 && ps=("${PIPESTATUS[@]}") || ps=("${PIPESTATUS[@]}")
      return "${ps[0]:-1}"
    fi
    "$@" 2>/dev/null
    return $?
  fi
  if [[ "${1:-}" == run_py || "${1:-}" == dl_credentials ]]; then
    make_py_runtime
  fi
  dl28_refresh_secret_cache
  local -a ps
  { "$@" 2>&1 1>&5 5>&- | dl28_redact_stream >>"$TUI_LOG"; } 5>&1 && ps=("${PIPESTATUS[@]}") || ps=("${PIPESTATUS[@]}")
  return "${ps[0]:-1}"
}

dl28_run_all_to_log() {
  if [[ -z "${TUI_LOG:-}" || "${TUI_LOG:-}" == "/dev/null" ]]; then
    "$@" >/dev/null 2>&1
    return $?
  fi
  if [[ "${1:-}" == run_py || "${1:-}" == dl_credentials ]]; then
    make_py_runtime
  fi
  dl28_refresh_secret_cache
  local -a ps
  "$@" 2>&1 | dl28_redact_stream >>"$TUI_LOG" && ps=("${PIPESTATUS[@]}") || ps=("${PIPESTATUS[@]}")
  return "${ps[0]:-1}"
}

dl29_tls_gateway_py() {
  local runtime_py checkout_py wizard_src wizard_dir
  runtime_py="${SCRIPT_RUNTIME_DIR:-}/deploy_local/py/tls_gateway.py"
  if [[ -n "${SCRIPT_RUNTIME_DIR:-}" && -f "$runtime_py" && ! -L "$runtime_py" ]]; then
    printf '%s\n' "$runtime_py"
    return 0
  fi
  # Modular sources leave the payload marker empty, so fall back to the
  # checkout module beside sh_10_wizard.sh only when modularly sourced.
  wizard_src="${BASH_SOURCE[0]:-}"
  case "$wizard_src" in
    sh_10_wizard.sh|*/sh_10_wizard.sh) ;;
    *) return 1 ;;
  esac
  wizard_dir=$(CDPATH='' cd -- "$(dirname -- "$wizard_src")" && pwd) || return 1
  checkout_py="$wizard_dir/py/tls_gateway.py"
  if [[ -f "$checkout_py" && ! -L "$checkout_py" ]]; then
    printf '%s\n' "$checkout_py"
    return 0
  fi
  return 1
}

dl29_run_tls_gateway() {
  local gateway_py
  dl_ensure_modules
  gateway_py=$(dl29_tls_gateway_py) || return 2
  if [[ "${DL_IN_INSTALL_LOCK:-0}" == 1 ]]; then
    python3 -I -B "$gateway_py" "$@" 8>&8
  else
    python3 -I -B "$gateway_py" "$@"
  fi
}

dl29_resolve_tls() {
  local raw
  local -a resolve_args=(resolve-tls)
  local cfg="${DL_CONFIG_FILE:-${MEGA2_CONFIG:-}}"
  [[ -z "$cfg" ]] || resolve_args+=(--config "$cfg")
  raw=$(dl29_run_tls_gateway "${resolve_args[@]}") || return $?
  {
    IFS= read -r -d '' DL29_TLS_MODE
    IFS= read -r -d '' DL29_TLS_CERT_FILE
    IFS= read -r -d '' DL29_TLS_KEY_FILE
    IFS= read -r -d '' DL29_TLS_CA_FILE
  } < <(
    run_python_code 'import json, sys
doc = json.loads(sys.argv[1])
for k in ("mode", "cert_file", "key_file", "ca_file"):
    sys.stdout.buffer.write((doc.get(k) or "").encode("utf-8") + b"\0")' "$raw"
  ) || return 2
  return 0
}

dl29_preview_tls_mode() {
  if [[ -z "${DL29_TLS_MODE:-}" ]]; then
    dl29_resolve_tls >/dev/null 2>&1 || true
  fi
  printf '%s' "${DL29_TLS_MODE:-${MEGA2_TLS_MODE:-auto-ca}}"
}

dl29_tls_preflight() {
  local gateway_dir="$1" bind_ip="$2" domain="${3:-}"
  dl29_resolve_tls || return $?
  [[ "${DL29_TLS_MODE:-auto-ca}" == "custom" ]] || return 0
  local -a args=(
    custom-preflight
    --cert "${DL29_TLS_CERT_FILE:-}"
    --key "${DL29_TLS_KEY_FILE:-}"
    --bind "$bind_ip"
  )
  [[ -z "$domain" ]] || args+=(--domain "$domain")
  [[ -z "${DL29_TLS_CA_FILE:-}" ]] || args+=(--ca "${DL29_TLS_CA_FILE}")
  [[ -z "$gateway_dir" ]] || args+=(--gateway-dir "$gateway_dir")
  dl29_run_tls_gateway "${args[@]}"
}

dl29_log_tls_summary() {
  local payload="${1:-}" line=""
  [[ -n "$payload" ]] || return 0
  line=$(run_python_code 'import json, sys
try:
    doc = json.loads(sys.argv[1])
except ValueError:
    sys.exit(0)
parts = []
if doc.get("fingerprint_sha256"):
    parts.append("tls_leaf_sha256=" + str(doc["fingerprint_sha256"]))
if doc.get("not_before") or doc.get("not_after"):
    parts.append("validity=" + str(doc.get("not_before") or "") + ".." + str(doc.get("not_after") or ""))
if doc.get("ca_fingerprint_sha256"):
    parts.append("tls_ca_sha256=" + str(doc["ca_fingerprint_sha256"]))
if parts:
    print(" ".join(parts))' "$payload" 2>/dev/null || true)
  [[ -z "$line" ]] || dl28_append_log "$line"
}

# ---------------------------------------------------------------------------
# DL-86: private CA lifecycle gate before the gateway step.
# ---------------------------------------------------------------------------

_dl86_is_truthy() {
  case "${1:-}" in
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]|[Oo][Nn]) return 0 ;;
    *) return 1 ;;
  esac
}

_dl86_tls_mode() {
  if [[ -z "${DL29_TLS_MODE:-}" ]]; then
    dl29_resolve_tls >/dev/null 2>&1 || true
  fi
  printf '%s' "${DL29_TLS_MODE:-${MEGA2_TLS_MODE:-auto-ca}}"
}

dl86_auto_ca() {
  local gateway_dir="${1:-}" bind_ip="${2:-}" domain="${3:-}" dry="${4:-}"
  [[ "$(_dl86_tls_mode)" == "custom" ]] && return 0
  if _dl86_is_truthy "$dry"; then
    dl29_run_tls_gateway auto-ca \
      --root "$gateway_dir" --bind "$bind_ip" --domain "$domain" --dry-run
  else
    local -a auto_ca_args=(auto-ca --root "$gateway_dir" --bind "$bind_ip" --domain "$domain")
    if [[ "${DL_IN_INSTALL_LOCK:-0}" == 1 ]]; then
      auto_ca_args+=(--install-lock "${GATEWAY_DIR:-$gateway_dir}/install.lock" --in-install-lock --install-lock-fd 8)
    fi
    dl29_run_tls_gateway "${auto_ca_args[@]}"
  fi
}

_dl86_run_gateway_overlay() {
  if [[ "${DL_IN_INSTALL_LOCK:-0}" == 1 ]]; then
    DL86_INSTALL_LOCK="${GATEWAY_DIR}/install.lock" \
    DL86_IN_INSTALL_LOCK=1 \
    DL86_INSTALL_LOCK_FD=8 \
    dl28_run_all_to_log run_py gateway "$@" 8>&8
  else
    dl28_run_all_to_log run_py gateway "$@"
  fi
}

_dl86_die_gate_error() {
  local err_file="$1" work_dir="$2" msg=""
  msg=$(run_python_code 'import json, sys
lines = [ln.strip() for ln in open(sys.argv[1], encoding="utf-8", errors="replace") if ln.strip()]
warn = err = None
for ln in lines:
    try:
        obj = json.loads(ln)
    except Exception:
        continue
    if "warning" in obj:
        warn = obj["warning"]
    if "error" in obj:
        err = obj["error"]
parts = []
if warn and warn.get("code") == "TLS_CA_EXPIRY_WARNING":
    remaining_days = warn.get("remaining_days")
    required_days = warn.get("required_days")
    parts.append("TLS_CA_EXPIRY_WARNING remaining_days=%s required_days=%s" % (remaining_days, required_days))
if err and err.get("code"):
    parts.append(err["code"])
print("; ".join(parts))' "$err_file")
  if [[ -s "$err_file" ]]; then
    cat "$err_file" >&2
  fi
  if [[ -n "${out_file:-}" && -s "${out_file:-}" ]] && ! _dl86_is_truthy "${dry:-}"; then
    run_python_code 'import json, sys
from pathlib import Path
try:
    doc = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace"))
except Exception:
    doc = None
if isinstance(doc, dict):
    for w in (doc.get("warnings") or []):
        if not isinstance(w, dict):
            continue
        code = w.get("code")
        if not isinstance(code, str) or not code:
            continue
        out = {"code": code}
        rec = w.get("recovery_command")
        if isinstance(rec, str) and rec:
            out["recovery_command"] = rec
        sys.stdout.write(json.dumps({"warning": out}, sort_keys=True) + "\n")
' "$out_file" 1>&2 2>/dev/null || true
  fi
  rm -rf "$work_dir"
  if [[ "$msg" == *TLS_CA_EXPIRY_WARNING* || "$msg" == *TLS_CA_RENEWAL_BLOCKED* ]]; then
    die "$(ui_text "私有 CA 剩余有效期不足 398 天（${msg}），已阻断自动续签。未启动，也未删除数据卷。" "Private CA has less than 398 days remaining (${msg}); automatic renewal blocked. Services were not started and volumes were preserved.")"
  fi
  if [[ "$msg" == *TLS_CA_KEY_PERMISSIONS* ]]; then
    local dl86_ca_key_path="${GATEWAY_DIR:+$GATEWAY_DIR/}ca/key.pem"
    die "$(ui_text "私有 CA 私钥权限不是 0600（${msg}）。该密钥可能已经暴露。确认未泄露后执行 chmod 600 ${dl86_ca_key_path}，或轮换 CA。未启动，也未删除数据卷。" "Private CA key is not mode 0600 (${msg}). The key may have been exposed. After checking for exposure, run chmod 600 ${dl86_ca_key_path}, or rotate the CA. Services were not started and volumes were preserved.")"
  fi
  if [[ "$msg" == *TLS_CA_KEY_CONFLICT* ]]; then
    die "$(ui_text "检测到冲突的 ca/ca.key 条目（${msg}）。未启动，也未改动任何状态。" "Conflicting ca/ca.key entry detected (${msg}). Services were not started and no state was modified.")"
  fi
  if [[ "$msg" == *TLS_LEAF_CREATE_FAILED* ]]; then
    die "$(ui_text "网关叶证书创建或发布失败（${msg}）。未启动，也未删除数据卷。" "Gateway TLS leaf creation or publication failed (${msg}). Services were not started and volumes were preserved.")"
  fi
  if [[ "$msg" == *TLS_CA_CREATE_FAILED* ]]; then
    die "$(ui_text "私有 CA 创建失败（${msg}）。未启动，也未删除数据卷。" "Private CA creation failed (${msg}). Services were not started and volumes were preserved.")"
  fi
  die "$(ui_text "网关 TLS 校验失败（${msg:-TLS_CA_INVALID}）。未启动，也未删除数据卷。" "Gateway TLS validation failed (${msg:-TLS_CA_INVALID}). Services were not started and volumes were preserved.")"
}

_dl86_log_sanitized_json() {
  local out_file="${1:-}" err_file="${2:-}" log_target="${3:-}"
  [[ -n "$log_target" && "$log_target" != "/dev/null" ]] || return 0
  local sanitized=""
  sanitized=$(run_python_code 'import json, os, subprocess, sys
from pathlib import Path
out_p = sys.argv[1]
if os.path.isfile(out_p) and os.path.getsize(out_p) > 0:
    raw = Path(out_p).read_text(encoding="utf-8", errors="replace").strip()
    if raw:
        try:
            doc = json.loads(raw)
        except ValueError:
            doc = None
        if isinstance(doc, dict):
            entry = {}
            leaf_cert = doc.get("leaf_cert")
            if isinstance(leaf_cert, str) and os.path.isfile(leaf_cert):
                fp = subprocess.run(
                    ["openssl", "x509", "-in", leaf_cert, "-noout", "-sha256", "-fingerprint"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                )
                if fp.returncode == 0 and "=" in fp.stdout:
                    entry["fingerprint"] = fp.stdout.split("=", 1)[1].strip()
                dt = subprocess.run(
                    ["openssl", "x509", "-in", leaf_cert, "-noout", "-enddate"],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                )
                if dt.returncode == 0 and "notAfter=" in dt.stdout:
                    entry["expiry"] = dt.stdout.split("notAfter=", 1)[1].strip()
            if entry:
                sys.stdout.write(json.dumps(entry, sort_keys=True) + "\n")
' "$out_file" 2>/dev/null || true)
  if [[ -n "$sanitized" ]]; then
    dl28_append_log "$sanitized"
  fi
}

_dl86_gate_scratch_parent() {
  local gateway_dir="${1:-}"
  python3 -I -B -c '
import os, stat, sys

protected = []
for raw in sys.argv[1:5]:
    if raw:
        protected.append(os.path.realpath(os.path.abspath(raw)))

uid = os.getuid()
for raw in sys.argv[5:]:
    if not raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        continue
    cand = raw.rstrip("/") or "/"
    try:
        real = os.path.realpath(cand)
        st = os.stat(real)
    except OSError:
        continue
    if not stat.S_ISDIR(st.st_mode):
        continue
    if st.st_uid not in (uid, 0):
        continue
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0 and (mode & 0o1000) == 0:
        continue
    if real == "/":
        continue
    overlaps = False
    for p in protected:
        if real == p or p == "/" or real.startswith(p + "/"):
            overlaps = True
            break
    if not overlaps:
        sys.stdout.write(real)
        sys.exit(0)
sys.exit(1)
' "$gateway_dir" "${DEPLOY_DIR:-}" "${STATE_DIR:-}" "${SECRETS_DIR:-}" "${TMP_DIR:-}" "${TMPDIR:-}" "/tmp"
}

_dl86_check_conflict_prelock() {
  local gateway_dir="${1:-}"
  [[ -n "$gateway_dir" ]] || return 0
  local scratch_parent work_dir out_file err_file log_target="${TUI_LOG:-/dev/null}" rc=0
  scratch_parent=$(_dl86_gate_scratch_parent "$gateway_dir") \
    || die "$(ui_text "无法分配位于持久状态目录之外的安全临时目录。未启动，也未改动任何状态。" "Cannot allocate a safe scratch directory outside persistent state. Services were not started and no state was modified.")"
  local TMPDIR="$scratch_parent"
  [[ "$(_dl86_tls_mode)" == "custom" ]] && return 0
  work_dir=$(umask 077; mktemp -d "${scratch_parent}/dl86-prelock.XXXXXX") || return 2
  out_file="$work_dir/out"
  err_file="$work_dir/err"
  dl29_run_tls_gateway check-auto-ca-conflict --root "$gateway_dir" >"$out_file" 2>"$err_file" || rc=$?
  _dl86_log_sanitized_json "$out_file" "$err_file" "$log_target"
  if [[ "$rc" -ne 0 ]]; then
    _dl86_die_gate_error "$err_file" "$work_dir"
  fi
  rm -rf "$work_dir"
  return 0
}

_dl86_record_tx_creation_evidence() {
  local gateway_dir="${1:-}" payload="${2:-}"
  [[ -n "$gateway_dir" && -n "$payload" ]] || return 0
  local parsed=""
  parsed=$(run_python_code 'import json, os, sys
gw_dir, raw = sys.argv[1], sys.argv[2]
try:
    doc = json.loads(raw)
except Exception:
    sys.exit(0)
if not isinstance(doc, dict):
    sys.exit(0)
def valid_sha(v):
    return isinstance(v, str) and len(v) == 64 and all(c in "0123456789abcdef" for c in v)
ca_owned, ca_dir, ca_cert, ca_key = "0", "-", "-", "-"
if doc.get("ca_created") is True:
    c_dir = doc.get("ca_dir_real")
    c_dig = doc.get("ca_digests")
    if (
        isinstance(c_dir, str)
        and c_dir
        and c_dir == os.path.realpath(os.path.join(gw_dir, "ca"))
        and isinstance(c_dig, dict)
        and set(c_dig.keys()) == {"ca.crt", "key.pem"}
        and valid_sha(c_dig.get("ca.crt"))
        and valid_sha(c_dig.get("key.pem"))
    ):
        ca_owned = "1"
        ca_dir = c_dir
        ca_cert = c_dig["ca.crt"]
        ca_key = c_dig["key.pem"]
tls_owned, tls_dir, tls_digests = "0", "-", "-"
if doc.get("tls_created") is True:
    t_dir = doc.get("tls_dir_real")
    t_dig = doc.get("tls_digests")
    if (
        isinstance(t_dir, str)
        and t_dir
        and t_dir == os.path.realpath(os.path.join(gw_dir, "tls"))
        and isinstance(t_dig, dict)
        and {"server.crt", "key.pem"}.issubset(t_dig.keys())
        and set(t_dig.keys()).issubset({"server.crt", "key.pem", "ca.crt"})
        and all(valid_sha(v) for v in t_dig.values())
    ):
        tls_owned = "1"
        tls_dir = t_dir
        tls_digests = json.dumps(t_dig, sort_keys=True)
print(ca_owned, ca_dir, ca_cert, ca_key, tls_owned, tls_dir, tls_digests, sep="\x1f")
' "$gateway_dir" "$payload" 2>/dev/null || true)
  [[ -n "$parsed" ]] || return 0
  local ca_owned="" ca_dir="" ca_cert="" ca_key="" tls_owned="" tls_dir="" tls_digests=""
  IFS=$'\x1f' read -r ca_owned ca_dir ca_cert ca_key tls_owned tls_dir tls_digests <<< "$parsed"
  if [[ "$ca_owned" == 1 && "$ca_dir" != "-" && "$ca_cert" != "-" && "$ca_key" != "-" ]]; then
    DL86_TX_CA_OWNED=1
    DL86_TX_CA_DIR="$ca_dir"
    DL86_TX_CA_CERT_SHA="$ca_cert"
    DL86_TX_CA_KEY_SHA="$ca_key"
  fi
  if [[ "$tls_owned" == 1 && "$tls_dir" != "-" && "$tls_digests" != "-" ]]; then
    DL86_TX_TLS_OWNED=1
    DL86_TX_TLS_DIR="$tls_dir"
    DL86_TX_TLS_DIGESTS="$tls_digests"
  fi
}

_dl86_run_auto_ca_gate() {
  local gateway_dir="${1:-}" bind_ip="${2:-}" domain="${3:-}" dry="${4:-}"
  local scratch_parent work_dir out_file err_file log_target="${TUI_LOG:-/dev/null}" rc=0
  scratch_parent=$(_dl86_gate_scratch_parent "$gateway_dir") \
    || die "$(ui_text "无法分配位于持久状态目录之外的安全临时目录。未启动，也未改动任何状态。" "Cannot allocate a safe scratch directory outside persistent state. Services were not started and no state was modified.")"
  local TMPDIR="$scratch_parent"
  [[ "$(_dl86_tls_mode)" == "custom" ]] && return 0
  work_dir=$(umask 077; mktemp -d "${scratch_parent}/dl86-gate.XXXXXX") || return 2
  out_file="$work_dir/out"
  err_file="$work_dir/err"
  dl86_auto_ca "$gateway_dir" "$bind_ip" "$domain" "$dry" >"$out_file" 2>"$err_file" || rc=$?
  _dl86_log_sanitized_json "$out_file" "$err_file" "$log_target"
  if [[ -s "$out_file" ]] && _dl86_is_truthy "$dry"; then
    cat "$out_file"
  fi
  if [[ "$rc" -ne 0 ]]; then
    _dl86_die_gate_error "$err_file" "$work_dir"
  fi
  if [[ -s "$err_file" ]]; then
    cat "$err_file" >&2
  fi
  if [[ -s "$out_file" ]] && ! _dl86_is_truthy "$dry"; then
    _dl86_record_tx_creation_evidence "$gateway_dir" "$(cat "$out_file")"
    run_python_code 'import json, sys
from pathlib import Path
try:
    doc = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace"))
except Exception:
    doc = None
if isinstance(doc, dict):
    for w in (doc.get("warnings") or []):
        if not isinstance(w, dict):
            continue
        code = w.get("code")
        if not isinstance(code, str) or not code:
            continue
        out = {"code": code}
        rec = w.get("recovery_command")
        if isinstance(rec, str) and rec:
            out["recovery_command"] = rec
        sys.stdout.write(json.dumps({"warning": out}, sort_keys=True) + "\n")
' "$out_file" 1>&2 2>/dev/null || true
  fi
  rm -rf "$work_dir"
  return 0
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]:-}" == "$0" ]]; then
  if [[ "${1:-}" == "--skip-post-test" ]]; then
    SKIP_POST_TEST=1
    export SKIP_POST_TEST
    shift
  fi
  case "${1:-}" in
    -h|--help)
      usage
      exit 0
      ;;
    --self-test-gateway)
      [[ $# == 1 ]] || exit 2
      gateway_self_test "$(cd "$(dirname "$0")" && pwd)"
      ;;
    --self-test)
      if [[ $# -eq 2 && "${2:-}" == --strict-engine ]]; then
        self_test 1
      elif [[ $# -eq 1 ]]; then
        self_test
      else
        usage >&2
        exit 2
      fi
      ;;
    "")
      main ""
      ;;
    -*)
      usage >&2
      exit 2
      ;;
    *)
      if [[ $# -ne 1 ]]; then
        usage >&2
        exit 2
      fi
      main "$1"
      ;;
  esac
fi
