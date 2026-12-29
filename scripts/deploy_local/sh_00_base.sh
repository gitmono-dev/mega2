#!/usr/bin/env bash
# Interactive installer for the mega2 and MegaUI compose stacks.
# Bash 3.2 compatible (macOS /bin/bash). Supports downloading official Compose files
# on demand (including `curl -fsSL ... | bash`) or using a local Compose file.
# Bash reads a pipe one byte at a time. For piped configuration exports,
# buffer the remaining script in an unlinked file, preserving inherited secret
# descriptors and bash -s semantics without passing the payload through argv.
if [[ -z "${BASH_SOURCE[0]:-}" && -p /dev/stdin && "$-" == *s* && -d "${TMPDIR:-/tmp}" ]] && command -v python3 >/dev/null 2>&1; then
  for dl_arg in "$@"; do
    if [[ "$dl_arg" == --print-config ]]; then
      exec python3 -I -B -c '
import os, shutil, sys, tempfile
with tempfile.TemporaryFile(dir=sys.argv[2]) as script:
    shutil.copyfileobj(sys.stdin.buffer, script)
    script.seek(0)
    os.dup2(script.fileno(), 0)
    os.execv(sys.argv[1], [sys.argv[1], "-s", "--", *sys.argv[3:]])
' "$BASH" "${TMPDIR:-/tmp}" "$@"
    fi
  done
  unset dl_arg
fi
set -euo pipefail


# Keep translations beside the original text. Only the selected string is printed.
ui_text() {
  if [[ "${MEGA2_DEPLOY_LANG:-zh}" == en ]]; then printf '%s' "$2"; else printf '%s' "$1"; fi
}

ui_line() {
  ui_text "$@"
  printf '\n'
}

# Terminal UI. tui_init picks rich mode for an interactive terminal of at least 60
# columns (TERM other than dumb, and NO_COLOR unset): menus, prompts and progress
# redraw in place on a left rail. Everything else gets plain mode with the same
# structure, line by line, and no cursor or erase controls. Until tui_init runs,
# output goes to stderr.
TUI_FD=2
TUI_RICH=0
TUI_COLOR=0
TUI_TICK=1
TUI_PACE_FILE=""
TUI_LAST_LINES=0
TUI_LOG=""
TUI_LOG_KEPT=0
TUI_SPIN_PID=""
TUI_TASK_LABEL=""
TUI_TASK_START=0
TMP_DIR=""
SCRIPT_RUNTIME_DIR=""
TEST_SRV_PID=""
LAST_PY_BG_PID=""
DL_OWNED_TMP_DIR=""
DL_OWNED_RUNTIME_DIR=""
DL_RUNTIME_OWNER_PID=""
DL_MODULES_READY=""
SECURE_TMP_BASE=""
DL45_PREVIEW_DIR=""
DL45_PREVIEW_PARENT=""
DL45_PREVIEW_OWNER_PID=""
DL_VERIFY_BATCH=0
DL_VERIFY_FILES=()
DL_VERIFY_WANTS=()
_DL_CACHED_UID=""

dl_uid() {
  if [[ -z "${_DL_UID_INIT:-}" || -z "${_DL_CACHED_UID:-}" ]]; then
    if [[ -n "${EUID:-}" ]]; then
      _DL_CACHED_UID="$EUID"
    else
      _DL_CACHED_UID=$(id -u)
    fi
    _DL_UID_INIT=1
  fi
  printf '%s' "$_DL_CACHED_UID"
}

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
  CLEAN_PRIVATE=0
  DL_VERIFY_BATCH=0
  DL_VERIFY_FILES=()
  DL_VERIFY_WANTS=()
}
TUI_TASK_OFFSET=0
TUI_CARD_SHOWN=""
PROMPT_ERROR=""
T_RESET="" T_BOLD="" T_DIM="" T_GRAY="" T_CYAN="" T_GREEN="" T_YELLOW="" T_RED="" T_BADGE=""

tui_cols() {
  local size cols=""
  if size=$(stty size 2>/dev/null <&3); then cols=${size#* }; fi
  [[ "$cols" =~ ^[0-9]+$ && "$cols" -gt 0 ]] || cols=${COLUMNS:-80}
  printf '%s' "$cols"
}

tui_init() {
  TUI_FD=4
  TUI_RICH=0
  TUI_COLOR=0
  if [[ -t 4 && -n "${TERM:-}" && "${TERM:-}" != dumb && -z "${NO_COLOR:-}" && "$(tui_cols)" -ge 60 ]]; then TUI_RICH=1; fi
  if [[ "$TUI_RICH" == 1 && -z "${NO_COLOR:-}" ]]; then
    TUI_COLOR=1
    T_RESET=$'\033[0m' T_BOLD=$'\033[1m' T_DIM=$'\033[2m' T_GRAY=$'\033[90m' T_CYAN=$'\033[36m'
    T_GREEN=$'\033[32m' T_YELLOW=$'\033[33m' T_RED=$'\033[31m' T_BADGE=$'\033[1;30;46m'
  fi
  # 100 ms pacing keeps real spinner redraws at or below 10 Hz.
  TUI_TICK=1
  if sleep 0.01 2>/dev/null; then TUI_TICK=0.10; fi
  MEGA2_TUI_MODE=plain
  [[ "$TUI_RICH" != 1 ]] || MEGA2_TUI_MODE=rich
  MEGA2_TUI_COLOR=$TUI_COLOR
  export MEGA2_TUI_MODE MEGA2_TUI_COLOR
}

tui_bar() {
  printf '%s│%s' "$T_GRAY" "$T_RESET"
}

# Strip CSI/OSC escapes and wrap one log line to the terminal display width.
tui_plain_wrap() {
  local width="$1"
  PYTHONDONTWRITEBYTECODE=1 python3 -I -B -c '
import re, sys, unicodedata
width = max(int(sys.argv[1]), 1)
text = sys.stdin.read()
ansi = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[PX^_][^\x1b]*(?:\x1b\\)?|\x1b[ -/]+[0-~]|\x1b[@-_]|\x9b[0-?]*[ -/]*[@-~]|[\x80-\x9f]")
text = ansi.sub("", text).replace("\r", "")
def char_width(ch):
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1
for paragraph in text.split("\n"):
    current = []
    used = 0
    if paragraph == "":
        sys.stdout.write("\n")
        continue
    # A tab advances to the next 8-column stop from its starting display
    # column; it is expanded before folding so no line keeps a raw tab.
    expanded = []
    column = 0
    for ch in paragraph:
        if ch == "\t":
            step = 8 - (column % 8)
            expanded.extend(" " * step)
            column += step
            continue
        expanded.append(ch)
        column += char_width(ch)
    for ch in expanded:
        needed = char_width(ch)
        if needed > width and not current:
            sys.stdout.write(ch + "\n")
            continue
        if current and used + needed > width:
            sys.stdout.write("".join(current) + "\n")
            current = [ch]
            used = needed
        else:
            current.append(ch)
            used += needed
    if current:
        sys.stdout.write("".join(current) + "\n")
' "$width"
}

# A validation message waits for the next prompt, which redraws itself in place
# with the message. Any other output prints it first as a warning line.
tui_flush() {
  local message=$PROMPT_ERROR
  PROMPT_ERROR=""
  TUI_LAST_LINES=0
  if [[ -n "$message" ]]; then
    printf '%s▲%s  %s\n' "$T_YELLOW" "$T_RESET" "$message" >&"$TUI_FD"
  fi
}

tui_say() {
  tui_flush
  printf '%s\n%s%s%s  %s\n' "$(tui_bar)" "$1" "$2" "$T_RESET" "$3" >&"$TUI_FD"
}

ui_info() { tui_say "$T_CYAN" "●" "$(ui_text "$1" "$2")"; }
ui_ok() { tui_say "$T_GREEN" "◇" "$(ui_text "$1" "$2")"; }
ui_warn() { tui_say "$T_YELLOW" "▲" "$(ui_text "$1" "$2")"; }

ui_note() {
  tui_flush
  printf '%s  %s%s%s\n' "$(tui_bar)" "$T_DIM" "$(ui_text "$1" "$2")" "$T_RESET" >&"$TUI_FD"
}

prompt_invalid() {
  local message
  message=$(ui_text "$1" "$2")
  if [[ "$TUI_RICH" == 1 && "$TUI_LAST_LINES" -gt 0 ]]; then
    PROMPT_ERROR=$message
    return
  fi
  tui_flush
  printf '%s▲%s  %s\n' "$T_YELLOW" "$T_RESET" "$message" >&"$TUI_FD"
}

tui_intro() {
  printf '%s┌%s  %s Mega %s  %smega2 · MegaUI%s\n' "$T_GRAY" "$T_RESET" "$T_BADGE" "$T_RESET" "$T_DIM" "$T_RESET" >&"$TUI_FD"
}

# Step 1-3 of the wizard, or 4 once installation starts.
tui_stepper() {
  local current="$1" i=1 label line="" badge
  for label in "$(ui_text "部署内容" "Deployment")" "$(ui_text "访问方式" "Access")" "$(ui_text "确认安装" "Confirm")"; do
    [[ -z "$line" ]] || line="${line}${T_GRAY} ── ${T_RESET}"
    if [[ "$i" -lt "$current" ]]; then line="${line}${T_GREEN}✔ ${label}${T_RESET}"
    elif [[ "$i" == "$current" ]]; then line="${line}${T_CYAN}${T_BOLD}● ${label}${T_RESET}"
    else line="${line}${T_DIM}○ ${label}${T_RESET}"; fi
    i=$((i + 1))
  done
  TUI_CARD_SHOWN=""
  badge="${current} / 3"
  [[ "$current" -le 3 ]] || badge=$(ui_text "安装" "Install")
  tui_flush
  printf '%s\n%s├─%s %s %s %s  %s\n' "$(tui_bar)" "$T_GRAY" "$T_RESET" "$T_BADGE" "$badge" "$T_RESET" "$line" >&"$TUI_FD"
}

tui_panel() {
  tui_flush
  run_py panel "$@" >&"$TUI_FD"
}

# state_cell <true|false> <text>: a panel value with an on/off marker.
state_cell() {
  if [[ "$1" == true || "$1" == 1 ]]; then printf 'on:%s' "$2"; else printf 'off:%s' "$2"; fi
}

configured_cell() {
  if [[ -n "$1" ]]; then state_cell true "$(ui_text "已设置" "configured")"; else state_cell false "$(ui_text "未设置" "not configured")"; fi
}

tui_elapsed() {
  if [[ "$1" -lt 60 ]]; then printf '%ss' "$1"; else printf '%dm %02ds' $(($1 / 60)) $(($1 % 60)); fi
}

tui_log_size() {
  local size=0
  [[ -z "$TUI_LOG" || ! -f "$TUI_LOG" ]] || size=$(wc -c <"$TUI_LOG" | tr -d '[:space:]')
  printf '%s' "${size:-0}"
}

# Runs a command for the current task. Its output goes to the install log; the
# spinner shows the latest line and a failure shows the tail.
tui_run() {
  "$@" </dev/null >>"${TUI_LOG:-/dev/null}" 2>&1
}

tui_pace_cleanup() {
  if [[ -n "$TUI_PACE_FILE" ]]; then
    rm -f -- "$TUI_PACE_FILE"
    TUI_PACE_FILE=""
  fi
}

# The parent and spinner draw serially. Share the first-draw marker so
# switching processes never resets the delay. Without scratch space always wait.
tui_pace_draw() {
  if [[ -n "$TUI_PACE_FILE" && ! -s "$TUI_PACE_FILE" ]]; then
    printf . > "$TUI_PACE_FILE"
  else
    sleep "$TUI_TICK"
  fi
}

tui_spinner() {
  trap - EXIT INT TERM
  set +e +o pipefail
  local label="$1" offset="$2" start=$SECONDS i=0 tick=0 cols width room line latest="" elapsed
  local -a frames
  frames=("⠋" "⠙" "⠹" "⠸" "⠼" "⠴" "⠦" "⠧" "⠇" "⠏")
  cols=$(tui_cols)
  # Byte length over-counts CJK and symbols, so the line never wraps.
  width=$(printf '%s' "$label" | LC_ALL=C wc -c | tr -d '[:space:]')
  while :; do
    if [[ $((tick % 4)) == 0 && -n "$TUI_LOG" ]]; then
      latest=$(tail -c +$((offset + 1)) "$TUI_LOG" 2>/dev/null | tail -n 1 | LC_ALL=C tr -c '\040-\176' ' ')
      latest=$(trim "$latest")
    fi
    elapsed=$(tui_elapsed $((SECONDS - start)))
    line="${T_CYAN}${frames[$i]}${T_RESET}  ${label}  ${T_DIM}${elapsed}${T_RESET}"
    room=$((cols - width - ${#elapsed} - 10))
    if [[ "$room" -gt 12 && -n "$latest" ]]; then
      [[ ${#latest} -le $room ]] || latest="${latest:0:$((room - 1))}…"
      line="${line}  ${T_DIM}${latest}${T_RESET}"
    fi
    tui_pace_draw
    printf '\r\033[K%s' "$line" >&"$TUI_FD"
    i=$(((i + 1) % 10))
    tick=$((tick + 1))
  done
}

tui_task_start() {
  tui_stop_spinner
  tui_flush
  TUI_TASK_LABEL=$1
  TUI_TASK_START=$SECONDS
  TUI_TASK_OFFSET=$(tui_log_size)
  printf '%s\n' "$(tui_bar)" >&"$TUI_FD"
  if [[ "$TUI_RICH" == 1 ]]; then
    if [[ -z "$TUI_PACE_FILE" ]]; then
      TUI_PACE_FILE=$(mktemp "${TMPDIR:-/tmp}/dl-tui-pace.XXXXXXXX" 2>/dev/null) || TUI_PACE_FILE=""
      if [[ -z "$(trap -p EXIT)" ]]; then trap tui_pace_cleanup EXIT; fi
    fi
    tui_pace_draw
    printf '\033[?25l' >&"$TUI_FD"
    tui_spinner "$1" "$TUI_TASK_OFFSET" &
    TUI_SPIN_PID=$!
  else
    printf '◆  %s …' "$1" | tui_plain_wrap "$(tui_cols)" >&"$TUI_FD"
  fi
}

tui_stop_spinner() {
  [[ -n "$TUI_SPIN_PID" ]] || return 0
  kill "$TUI_SPIN_PID" 2>/dev/null || true
  wait "$TUI_SPIN_PID" 2>/dev/null || true
  TUI_SPIN_PID=""
  tui_pace_draw
  printf '\r\033[K\033[?25h' >&"$TUI_FD"
}

# tui_task_end ok|warn|fail [detail]
tui_task_end() {
  local status="$1" detail="${2:-}" elapsed color glyph line
  [[ -n "$TUI_TASK_LABEL" ]] || return 0
  tui_stop_spinner
  elapsed=$((SECONDS - TUI_TASK_START))
  case "$status" in
    ok) color=$T_GREEN glyph="◇" ;;
    warn) color=$T_YELLOW glyph="▲" ;;
    *) color=$T_RED glyph="■" ;;
  esac
  line="${color}${glyph}${T_RESET}  ${TUI_TASK_LABEL}"
  [[ -z "$detail" ]] || line="${line}  ${T_DIM}${detail}${T_RESET}"
  [[ "$elapsed" -lt 1 ]] || line="${line}  ${T_DIM}$(tui_elapsed "$elapsed")${T_RESET}"
  if [[ "$TUI_RICH" == 1 ]]; then
    tui_pace_draw
    printf '%s\n' "$line" >&"$TUI_FD"
  else
    printf '%s' "$line" | tui_plain_wrap "$(tui_cols)" >&"$TUI_FD"
  fi
  TUI_TASK_LABEL=""
  if [[ "$status" == fail && -n "$TUI_LOG" && -f "$TUI_LOG" ]]; then
    local cols room wrapped
    cols=$(tui_cols)
    room=$((cols - 3))
    [[ "$room" -ge 1 ]] || room=1
    while IFS= read -r line || [[ -n "$line" ]]; do
      while IFS= read -r piece || [[ -n "$piece" ]]; do
        printf '%s  %s%s%s\n' "$(tui_bar)" "$T_DIM" "$piece" "$T_RESET" >&"$TUI_FD"
      done < <(printf '%s' "$line" | tui_plain_wrap "$room")
    done < <(tail -c +$((TUI_TASK_OFFSET + 1)) "$TUI_LOG" | tail -n 12)
  fi
}

# Moves the session log next to the deployment so it outlives the temp directory.
tui_keep_log() {
  local kept
  [[ "$TUI_LOG_KEPT" != 1 ]] || return 0
  (umask 077; mkdir -p "$STATE_DIR/logs")
  kept="$STATE_DIR/logs/deploy-local-$(date +%Y%m%d-%H%M%S).log"
  (umask 077; cat "$TUI_LOG" >"$kept" 2>/dev/null || : >"$kept")
  TUI_LOG=$kept
  TUI_LOG_KEPT=1
}

tui_interrupted() {
  local spinning=$TUI_SPIN_PID task=$TUI_TASK_LABEL
  tui_stop_spinner
  # The terminal's ^C echo can wrap the spinner line onto a second row.
  [[ -z "$spinning" ]] || printf '\033[1A\033[K' >&"$TUI_FD"
  if [[ -n "$task" ]]; then printf '%s\n%s■%s  %s\n' "$(tui_bar)" "$T_RED" "$T_RESET" "$task" >&"$TUI_FD"; fi
  printf '%s\n%s└%s  %s\n' "$(tui_bar)" "$T_RED" "$T_RESET" "$(ui_text "已中断安装。" "Installation interrupted.")" >&"$TUI_FD"
  exit 130
}

usage() {
  if [[ "${MEGA2_DEPLOY_LANG:-}" != zh ]]; then
    cat <<'EN_HELP'
Usage: ./deploy-local.sh [megaui | storage-only | compose.yml | URL]
  Choose Simplified Chinese or English, configure the deployment, select access and confirm.
  --self-test          Run the built-in installer tests
  --self-test --strict-engine  Require Docker Compose and run every engine-backed test
  --self-test-gateway  Check Compose and TLS for all four stacks without an engine
  platform snapshot|check  Pin the Docker engine and re-verify a saved snapshot
  platform volumes         Probe writable binds and return SELinux or read-only labels
  platform compose         Pin the Docker engine and check the Compose version and --pull support
  platform-preflight       Check RAM, disk, Compose and optional image digests
  --regenerate-secrets --non-interactive  Regenerate 32-byte secrets for empty disposable volumes
  --print-config        Print the resolved configuration with secrets redacted, then exit
  --dry-run             Preview a non-interactive run in a private directory; nothing is changed
  --events              Emit NDJSON progress events to stdout and the private deploy log; a live deploy is still refused
  --json                Write NDJSON progress events to stdout instead of human text
  -h, --help           Show help
  MEGA2_DEPLOY_LANG    Preselect en or zh to skip the language menu
  MEGA2_COMPOSE_REF, MEGA2_COMPOSE_BASE_URL   Select the Compose download source
  MEGA2_DEPLOY_DIR     Deployment directory (default: ~/.mega2)
  MEGA2_DEPLOY_RECOVER_THROUGH_MS   Audited recovery bound in milliseconds after stopping all writers
  MEGA2_DEPLOY_JOIN_GENERATION      Join a recovered generation with the same bound
  MEGA2_DEPLOY_PULL_POLICY   always (default), missing, or never
  MEGA2_DATA_DIR       Host root directory for data volumes (rustfs/postgres/redis/mega2)
  MEGA2_RUSTFS_DIR     Custom host directory for the RustFS volume (/data)
  MEGA2_POSTGRES_DIR   Custom host directory for the PostgreSQL volume (/var/lib/postgresql)
  MEGA2_REDIS_DIR      Custom host directory for the Redis volume (/data)
  MEGA2_MEGA2_DATA_DIR Custom host directory for the mega2-data volume (/var/lib/mega2)
  MEGA2_TEST_ACCOUNT   Create default non-Feishu test account with /project push (true/false)
  MEGA2_TEST_USER      Test account username (default: tester)
  MEGA2_TEST_EMAIL     Test account email (default: tester@mega2.local)
  MEGA2_TEST_PASSWORD  Test account password (>= 8 chars; auto-generated if empty)
  MEGA2_TEST_SSH_PUBKEY Optional SSH public key path or string for the test account
  MEGA2_SSH_ENABLED    Expose Mega2 SSH port via service multi (true/false)
  MEGA2_SSH_PORT       External/local Mega2 SSH port (1024-65535, default: 2222)
  MEGA2_OCI_MAX_LAYER_SIZE  Largest pushable OCI image layer, e.g. 512M or 4G (default 1G)
  NO_COLOR             Plain line-by-line output with no cursor controls (also TERM=dumb or under 60 columns)

EN_HELP
  fi
  [[ "${MEGA2_DEPLOY_LANG:-}" != en ]] || return 0
  cat <<'EOF'
用法：
  ./deploy-local.sh                      交互选择模式，自动按系统从网络下载对应 Compose 文件
  ./deploy-local.sh megaui|storage-only  按当前系统从网络下载指定模式的官方 Compose 文件
  ./deploy-local.sh <compose.yml|URL>    使用本地 Compose 文件，或从指定 http(s):// URL 下载
  ./deploy-local.sh --self-test          运行内置自测
  ./deploy-local.sh --self-test --strict-engine  强制要求 Docker Compose，禁止跳过引擎自测
  ./deploy-local.sh --self-test-gateway  校验四套网络配置与 TLS（无需 Docker daemon）
  ./deploy-local.sh platform snapshot|check  固定 Docker 引擎并复核已保存的快照
  ./deploy-local.sh platform volumes  探测可写绑定并返回 SELinux 或只读标签
  ./deploy-local.sh platform compose  固定 Docker 引擎并检查 Compose 版本与 --pull 支持
  ./deploy-local.sh platform-preflight  检查内存、磁盘、Compose 与可选镜像摘要
  ./deploy-local.sh --regenerate-secrets --non-interactive  仅为可重建空卷重新生成 32 字节凭据
  ./deploy-local.sh --print-config  打印已解析配置（机密已脱敏）后退出
  ./deploy-local.sh --dry-run  在私有目录中预览非交互运行，不做任何变更
  ./deploy-local.sh --events  将 NDJSON 进度事件输出到 stdout 与私有部署日志；仍拒绝实际部署
  ./deploy-local.sh --json  将 NDJSON 进度事件写入 stdout，替代人类可读文本
  ./deploy-local.sh -h                   显示帮助

说明：
  - 第 1 步选择部署内容、镜像与数据，第 2 步设置访问方式，第 3 步核对并确认安装。
  - 支持直接通过管道执行：curl -fsSL https://raw.githubusercontent.com/gitmono-dev/mega2/main/deploy-local.sh | bash
  - 从网络下载的 Compose 文件保存到 $HOME/.mega2/<compose>.yml，覆盖文件保存到 $HOME/.mega2/secrets/<项目名>/deploy-local.compose.yml。
  - 可选环境变量：
      MEGA2_DEPLOY_LANG       预选 zh 或 en，跳过语言菜单
      MEGA2_COMPOSE_REF       官方仓库分支或标签（默认 main）
      MEGA2_COMPOSE_BASE_URL  自定义下载基地址（默认 https://raw.githubusercontent.com/gitmono-dev/mega2/<ref>）
      MEGA2_DEPLOY_DIR        自定义配置保存目录（默认 $HOME/.mega2）
      MEGA2_DEPLOY_RECOVER_THROUGH_MS   停止全部写入后审计得到的恢复毫秒上界
      MEGA2_DEPLOY_JOIN_GENERATION      以相同上界加入已恢复的代际
      MEGA2_DEPLOY_PULL_POLICY 镜像拉取策略 always（默认）、missing 或 never
      MEGA2_DATA_DIR          数据卷宿主机根目录（自动划分 rustfs/postgres/redis/mega2）
      MEGA2_RUSTFS_DIR        自定义 RustFS 卷宿主机目录（挂载到 /data）
      MEGA2_POSTGRES_DIR      自定义 PostgreSQL 卷宿主机目录（挂载到 /var/lib/postgresql）
      MEGA2_REDIS_DIR         自定义 Redis 卷宿主机目录（挂载到 /data）
      MEGA2_MEGA2_DATA_DIR    自定义 mega2-data 卷宿主机目录（挂载到 /var/lib/mega2）
      MEGA2_TEST_ACCOUNT      非飞书模式下默认创建带 /project push 权限的测试账号（true/false）
      MEGA2_TEST_USER         测试账号用户名（默认 tester）
      MEGA2_TEST_EMAIL        测试账号邮箱（默认 tester@mega2.local）
      MEGA2_TEST_PASSWORD     测试账号密码（至少 8 位；留空自动生成）
      MEGA2_TEST_SSH_PUBKEY   可选：为测试账号绑定的 SSH 公钥文件路径或公钥内容
      MEGA2_SSH_ENABLED       启用并暴露 Mega2 SSH 端口（true/false）
      MEGA2_SSH_PORT          对外/本机 Mega2 SSH 端口（1024–65535，默认 2222）
      MEGA2_OCI_MAX_LAYER_SIZE 可推送的 OCI 单层镜像上限，如 512M、4G（默认 1G）
      NO_COLOR                纯文本逐行输出且不发送光标控制（TERM=dumb 或不足 60 列时同样如此）
  - macOS 安装带 .orb.local 的 OrbStack 栈，Linux 安装带 network_mode: host 的栈。
  - 默认仅本机访问。允许外部访问时仅发布 Nginx HTTPS，使用 IP 或指定域名及自动生成的私有 CA 证书。
EOF
}

die() {
  tui_task_end fail
  tui_flush
  printf '%s\n%s■%s  %s\n' "$(tui_bar)" "$T_RED" "$T_RESET" "$(ui_text "错误：$1" "Error: $1")" >&2
  if [[ "$TUI_LOG_KEPT" == 1 ]]; then
    printf '%s  %s%s%s\n' "$(tui_bar)" "$T_DIM" "$(ui_text "完整日志：${TUI_LOG}" "Full log: ${TUI_LOG}")" "$T_RESET" >&2
  fi
  exit 1
}

fail() {
  echo "not ok: $1" >&2
  exit 1
}

ok() {
  echo "ok $1"
}

quit_clean() {
  tui_stop_spinner
  printf '%s\n└  %s\n' "│" "$1"
  exit 0
}

cleanup_tmp() {
  local -a rm_targets=()
  local p_base="${DL45_PREVIEW_PARENT:-}" s_base="${SECURE_TMP_BASE:-}" p_tail="" t_tail="" r_tail=""
  trap '' INT TERM
  p_base="${p_base%/}"
  s_base="${s_base%/}"
  if [[ -n "${DL45_PREVIEW_DIR:-}" && "${DL45_PREVIEW_OWNER_PID:-}" == "$$" && -n "${DL45_PREVIEW_PARENT:-}" && -d "$DL45_PREVIEW_DIR" && ! -L "$DL45_PREVIEW_DIR" ]]; then
    p_tail="${DL45_PREVIEW_DIR#"${p_base}/"}"
    if [[ "$DL45_PREVIEW_DIR" == "${p_base}/mega2-preview."* && "$p_tail" == mega2-preview.??????* && "$p_tail" != */* ]]; then
      case "$p_tail" in
        *[[:cntrl:]]*) ;;
        *) rm_targets+=("$DL45_PREVIEW_DIR") ;;
      esac
    fi
  fi
  DL45_PREVIEW_DIR=""
  tui_stop_spinner
  tui_pace_cleanup
  if [[ "$TUI_RICH" == 1 ]]; then printf '\033[?25h' >&"$TUI_FD"; fi
  if [[ -n "${TEST_SRV_PID:-}" ]]; then
    kill "$TEST_SRV_PID" 2>/dev/null || true
    wait "$TEST_SRV_PID" 2>/dev/null || true
    TEST_SRV_PID=""
  fi
  if [[ -n "${DL_OWNED_TMP_DIR:-}" && ( -d "${DL_OWNED_TMP_DIR}" || -L "${DL_OWNED_TMP_DIR}" ) ]]; then
    case "$DL_OWNED_TMP_DIR" in
      *[[:cntrl:]]*) ;;
      *)
        if [[ -z "${SECURE_TMP_BASE:-}" ]]; then
          rm_targets+=("$DL_OWNED_TMP_DIR")
        else
          t_tail="${DL_OWNED_TMP_DIR#"${s_base}/"}"
          if [[ "$DL_OWNED_TMP_DIR" == "${s_base}/deploy-local."* && "$t_tail" == deploy-local.??????* && "$t_tail" != */* ]]; then
            rm_targets+=("$DL_OWNED_TMP_DIR")
          fi
        fi
        ;;
    esac
  fi
  if [[ -n "${DL_OWNED_RUNTIME_DIR:-}" && ( -d "${DL_OWNED_RUNTIME_DIR}" || -L "${DL_OWNED_RUNTIME_DIR}" ) ]]; then
    case "$DL_OWNED_RUNTIME_DIR" in
      *[[:cntrl:]]*) ;;
      *)
        if [[ -z "${SECURE_TMP_BASE:-}" ]]; then
          rm_targets+=("$DL_OWNED_RUNTIME_DIR")
        else
          r_tail="${DL_OWNED_RUNTIME_DIR#"${s_base}/"}"
          if [[ "$DL_OWNED_RUNTIME_DIR" == "${s_base}/deploy-local-py."* && "$r_tail" == deploy-local-py.??????* && "$r_tail" != */* ]]; then
            rm_targets+=("$DL_OWNED_RUNTIME_DIR")
          fi
        fi
        ;;
    esac
  fi
  if [[ "${CLEAN_PRIVATE:-0}" == 1 ]]; then
    run_py retire-private "$PROJECT" "$GATEWAY_DIR/gateway.json" || true
  fi
  if [[ ${#rm_targets[@]} -gt 0 ]]; then
    rm -rf -- "${rm_targets[@]}"
  fi
  reset_runtime_state
}

path_mode() {
  local value
  value=$(stat -f '%Mp%Lp' "$1" 2>/dev/null) && [[ "$value" =~ ^[0-7]+$ ]] && { printf '%o\n' "$((8#$value))"; return; }
  stat -c '%a' "$1"
}

path_owner() {
  local value
  value=$(stat -f '%u' "$1" 2>/dev/null) && [[ "$value" =~ ^[0-9]+$ ]] && { printf '%s\n' "$value"; return; }
  stat -c '%u' "$1"
}

dl_path_uid_mode() {
  local raw
  if raw=$(stat -f '%u:%Mp%Lp' "$1" 2>/dev/null) && [[ "$raw" =~ ^[0-9]+:[0-7]+$ ]]; then
    printf '%s:%o\n' "${raw%%:*}" "$((8#${raw#*:}))"
    return 0
  fi
  raw=$(stat -c '%u:%a' "$1" 2>/dev/null) || return 1
  printf '%s\n' "$raw"
}

secure_tmp_base() {
  local base="${TMPDIR:-/tmp}" um owner mode bits me
  case "$base" in
    *[[:cntrl:]]*) fail "unsafe TMPDIR: control characters are not accepted" ;;
  esac
  base=${base%/}
  base=${base:-/tmp}
  if ! SECURE_TMP_BASE=$(CDPATH='' cd -P "$base" 2>/dev/null && pwd -P && printf x); then
    fail "unsafe TMPDIR: directory is unavailable"
  fi
  SECURE_TMP_BASE="${SECURE_TMP_BASE%$'\n'x}"
  case "$SECURE_TMP_BASE" in
    *[[:cntrl:]]*) fail "unsafe TMPDIR: control characters are not accepted" ;;
  esac
  um=$(dl_path_uid_mode "$SECURE_TMP_BASE") || fail "unsafe TMPDIR: cannot inspect permissions"
  owner="${um%%:*}"
  mode="${um#*:}"
  case "$mode" in ''|*[!0-7]*) fail "unsafe TMPDIR: invalid permissions" ;; esac
  bits=$((8#$mode))
  if (( (bits & 0022) != 0 && (bits & 01000) == 0 )); then
    fail "unsafe TMPDIR: group or world writable without the sticky bit"
  fi
  me="${EUID:-}"
  [[ -n "$me" ]] || me=$(dl_uid)
  if [[ "$owner" != "$me" && "$owner" != 0 ]]; then
    fail "unsafe TMPDIR: owner is neither the current user nor root"
  fi
}

check_py_runtime() {
  local um mode owner me
  if [[ -z "${SCRIPT_RUNTIME_DIR:-}" || ! -d "$SCRIPT_RUNTIME_DIR" || -L "$SCRIPT_RUNTIME_DIR" ]]; then
    fail "unsafe Python runtime directory"
  fi
  um=$(dl_path_uid_mode "$SCRIPT_RUNTIME_DIR") || fail "unsafe Python runtime permissions"
  owner="${um%%:*}"
  mode="${um#*:}"
  me="${EUID:-}"
  [[ -n "$me" ]] || me=$(dl_uid)
  if [[ "$mode" != 700 || "$owner" != "$me" ]]; then
    fail "unsafe Python runtime directory: expected private current-user ownership"
  fi
}

dl_alloc_mktemp_dir() {
  local parent="$1" prefix="$2" kind="$3" created="" line="" acc="" full="" eof_n=0 base_p="${1%/}" tail=""
  case "$1" in
    ''|*[[:cntrl:]]*) return 1 ;;
  esac
  DL_DEFERRED_SIG=""
  trap 'DL_DEFERRED_SIG=INT' INT
  trap 'DL_DEFERRED_SIG=TERM' TERM
  if [[ -z "$DL_DEFERRED_SIG" ]]; then
    if [[ "${BASH_VERSINFO[0]:-3}" -lt 4 ]]; then
      full=$(trap '' INT TERM; umask 077; mktemp -d "${base_p}/${prefix}XXXXXX") || full=""
      case "$full" in
        "${base_p}/${prefix}"*)
          tail="${full#"${base_p}/"}"
          if [[ "$tail" == "${prefix}"??????* && "$tail" != */* ]]; then
            case "$tail" in
              *[[:cntrl:]]*) ;;
              *) created="$full" ;;
            esac
          fi
          ;;
      esac
    else
      while :; do
        line=""
        if IFS= read -r line; then
          full="${acc}${line}"
          acc=""
          case "$full" in
            ERR) created=""; break ;;
            "${base_p}/${prefix}"*)
              tail="${full#"${base_p}/"}"
              if [[ "$tail" == "${prefix}"??????* && "$tail" != */* ]]; then
                case "$tail" in
                  *[[:cntrl:]]*) ;;
                  *) created="$full"; break ;;
                esac
              fi
              ;;
          esac
        else
          acc="${acc}${line}"
          eof_n=$((eof_n + 1))
          [[ "$eof_n" -lt 64 ]] || break
        fi
      done < <(trap '' INT TERM; umask 077; mktemp -d "${base_p}/${prefix}XXXXXX" || printf 'ERR\n')
    fi
  fi
  if [[ -n "$created" ]]; then
    if [[ "$kind" == preview ]]; then
      DL45_PREVIEW_DIR="$created"
    else
      DL_OWNED_RUNTIME_DIR="$created"
      DL_RUNTIME_OWNER_PID="$$"
      SCRIPT_RUNTIME_DIR="$created"
    fi
  fi
  trap 'cleanup_tmp; exit 130' INT
  trap 'cleanup_tmp; exit 143' TERM
  if [[ -n "$DL_DEFERRED_SIG" ]]; then
    if [[ "$DL_DEFERRED_SIG" == INT ]]; then
      cleanup_tmp
      exit 130
    fi
    cleanup_tmp
    exit 143
  fi
  [[ -n "$created" ]]
}

make_py_runtime() {
  if [[ -n "${SCRIPT_RUNTIME_DIR:-}" && "${DL_RUNTIME_OWNER_PID:-}" == "$$" && "${DL_OWNED_RUNTIME_DIR:-}" == "$SCRIPT_RUNTIME_DIR" ]]; then
    check_py_runtime
    return
  fi
  dl_arm_runtime_cleanup
  if [[ -z "${SECURE_TMP_BASE:-}" ]]; then
    secure_tmp_base
  fi
  dl_alloc_mktemp_dir "$SECURE_TMP_BASE" "deploy-local-py." runtime || fail "cannot allocate private Python runtime directory"
  chmod 700 "$DL_OWNED_RUNTIME_DIR"
  check_py_runtime
}

write_py_code() {
  local destination="$1" code="$2"
  check_py_runtime
  if [[ -L "$destination" ]]; then
    fail "unsafe Python script path"
  fi
  (umask 077; printf '%s' "$code" >"$destination") || fail "cannot write private Python script"
  if [[ -L "$destination" ]]; then
    fail "unsafe Python script path"
  fi
}

run_python_code() {
  local code="$1" script
  shift
  make_py_runtime
  script="$SCRIPT_RUNTIME_DIR/snippet.$$.${RANDOM}.${RANDOM}.py"
  write_py_code "$script" "$code"
  python3 -I -B "$script" "$@"
}

run_python_stdin() {
  local code="" line
  while IFS= read -r line || [[ -n "$line" ]]; do
    code="${code}${line}"$'\n'
  done
  run_python_code "$code" "$@"
}

start_python_stdin() {
  local code="" line script
  while IFS= read -r line || [[ -n "$line" ]]; do
    code="${code}${line}"$'\n'
  done
  make_py_runtime
  script="$SCRIPT_RUNTIME_DIR/snippet.$$.${RANDOM}.${RANDOM}.py"
  write_py_code "$script" "$code"
  python3 -I -B "$script" "$@" </dev/null >/dev/null 2>&1 &
  LAST_PY_BG_PID=$!
}

make_tmp() {
  secure_tmp_base
  DL_OWNED_TMP_DIR=$(umask 077; mktemp -d "$SECURE_TMP_BASE/deploy-local.XXXXXX")
  TMP_DIR="$DL_OWNED_TMP_DIR"
  chmod 700 "$DL_OWNED_TMP_DIR"
  TUI_LOG="$TMP_DIR/install.log"
  (umask 077; : >"$TUI_LOG")
  make_py_runtime
}

dl_write_payload() {
  local root="$1" old_umask
  if [[ -z "$root" || -L "$root" || ! -d "$root" ]]; then
    fail "unsafe Python runtime directory"
  fi
  old_umask=$(umask)
  umask 077
  mkdir -p "$root/deploy_local/py" || { umask "$old_umask"; fail "unsafe Python runtime directory"; }
  if [[ -L "$root/deploy_local" || -L "$root/deploy_local/py" ]]; then
    umask "$old_umask"
    fail "unsafe Python runtime directory"
  fi
  DL_VERIFY_BATCH=1
  DL_VERIFY_FILES=()
  DL_VERIFY_WANTS=()
  # @@DL_PAYLOAD@@
  DL_VERIFY_BATCH=0
  dl_flush_verify_sha256
  umask "$old_umask"
}

dl_flush_verify_sha256() {
  [[ ${#DL_VERIFY_FILES[@]} -gt 0 ]] || return 0
  local count=${#DL_VERIFY_FILES[@]} i got_lines idx hex
  if command -v openssl >/dev/null 2>&1; then
    if got_lines=$(openssl dgst -sha256 -r "${DL_VERIFY_FILES[@]}" 2>/dev/null); then
      idx=0
      while read -r hex _; do
        if [[ -z "$hex" || "$idx" -ge "$count" || "$hex" != "${DL_VERIFY_WANTS[$idx]}" ]]; then
          DL_VERIFY_FILES=()
          DL_VERIFY_WANTS=()
          fail "unpacked module checksum mismatch"
        fi
        idx=$((idx + 1))
      done <<< "$got_lines"
      if [[ "$idx" -eq "$count" ]]; then
        DL_VERIFY_FILES=()
        DL_VERIFY_WANTS=()
        return 0
      fi
    fi
  elif command -v sha256sum >/dev/null 2>&1; then
    if got_lines=$(sha256sum "${DL_VERIFY_FILES[@]}" 2>/dev/null); then
      idx=0
      while read -r hex _; do
        if [[ -z "$hex" || "$idx" -ge "$count" || "$hex" != "${DL_VERIFY_WANTS[$idx]}" ]]; then
          DL_VERIFY_FILES=()
          DL_VERIFY_WANTS=()
          fail "unpacked module checksum mismatch"
        fi
        idx=$((idx + 1))
      done <<< "$got_lines"
      if [[ "$idx" -eq "$count" ]]; then
        DL_VERIFY_FILES=()
        DL_VERIFY_WANTS=()
        return 0
      fi
    fi
  fi
  local pairs=()
  for ((i = 0; i < count; i++)); do
    pairs+=("${DL_VERIFY_FILES[$i]}" "${DL_VERIFY_WANTS[$i]}")
  done
  DL_VERIFY_FILES=()
  DL_VERIFY_WANTS=()
  if ! python3 -I -B -c '
import hashlib, os, stat, sys
args = sys.argv[1:]
for idx in range(0, len(args), 2):
    path, want = args[idx], args[idx + 1]
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        sys.exit(1)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            sys.exit(1)
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            h.update(chunk)
    finally:
        os.close(fd)
    if h.hexdigest() != want:
        sys.exit(1)
' "${pairs[@]}"; then
    fail "unpacked module checksum mismatch"
  fi
}

dl_verify_sha256() {
  local file="$1" want="$2" got
  if [[ -L "$file" || ! -f "$file" ]]; then
    fail "unsafe Python runtime directory"
  fi
  if [[ "${DL_VERIFY_BATCH:-0}" == 1 ]]; then
    DL_VERIFY_FILES+=("$file")
    DL_VERIFY_WANTS+=("$want")
    return 0
  fi
  got=$(python3 -I -B -c 'import hashlib,pathlib,sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$file")
  if [[ "$got" != "$want" ]]; then
    fail "unpacked module checksum mismatch"
  fi
}

dl_arm_runtime_cleanup() {
  # Command substitutions reset inherited traps, then run EXIT on the way out.
  # Arming cleanup there deletes the caller's temp directory.
  [[ "${BASH_SUBSHELL:-0}" -eq 0 ]] || return 0
  if [[ "${DL_TRAPS_ARMED:-0}" == 1 ]]; then
    return 0
  fi
  if ! trap -p EXIT | grep -q cleanup_tmp; then
    trap cleanup_tmp EXIT
  fi
  if [[ -z "$(trap -p INT)" ]]; then
    trap 'cleanup_tmp; exit 130' INT
  fi
  if [[ -z "$(trap -p TERM)" ]]; then
    trap 'cleanup_tmp; exit 143' TERM
  fi
  DL_TRAPS_ARMED=1
}

dl_ensure_modules() {
  dl_arm_runtime_cleanup
  make_py_runtime
  if [[ "${DL_MODULES_READY:-}" == 1 && "${DL_RUNTIME_OWNER_PID:-}" == "$$" && "${DL_OWNED_RUNTIME_DIR:-}" == "$SCRIPT_RUNTIME_DIR" && -f "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" && ! -L "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" ]]; then
    return 0
  fi
  dl_write_payload "$SCRIPT_RUNTIME_DIR"
  DL_MODULES_READY=1
}

dl_check_build_sync() {
  local root="$1"
  if [[ ! -f "$root/scripts/deploy_local/build.py" ]]; then
    if [[ -d "$root/scripts/deploy_local" || ( -f "$root/Cargo.toml" && -f "$root/AGENTS.md" ) ]]; then
      fail "scripts/deploy_local/build.py is missing in checkout"
    fi
    return 0
  fi
  if ! ( CDPATH='' cd "$root" && python3 -I -B scripts/deploy_local/build.py --check ); then
    fail "deploy-local.sh is out of sync with scripts/deploy_local"
  fi
}

dl_migrate_refuse() {
  printf '{"error": {"code": "%s", "message": "%s"}}\n' "$1" "$2" >&2
  exit 2
}

dl_prepare_migrate_export_args() {
  # Reject malformed passphrase forms before any Python child, including the
  # events dispatcher. The shell never reads the secret and never exports it.
  # A path or fd number is handed to Python in the environment; the tokens are
  # removed from argv.
  DL_PREPARED_ARGS=()
  local argc=$#
  local index=0
  local cmd_index=0
  local arg value
  local saw_file=0
  local saw_fd=0
  local -a raw
  raw=("$@")
  if [[ "$argc" -eq 0 ]]; then
    return 0
  fi
  if [[ "${raw[0]}" == "--non-interactive" ]]; then
    cmd_index=1
  fi
  if [[ "${raw[$cmd_index]:-}" != "migrate" || "${raw[$((cmd_index + 1))]:-}" != "export" ]]; then
    DL_PREPARED_ARGS=("$@")
    return 0
  fi
  unset MEGA2_MIGRATE_PASSPHRASE || true
  unset MEGA2_MIGRATE_PASSPHRASE_FILE || true
  unset MEGA2_MIGRATE_PASSPHRASE_FD || true
  while [[ "$index" -lt "$argc" ]]; do
    arg="${raw[$index]}"
    case "$arg" in
      --unencrypted|--unencrypted=*)
        dl_migrate_refuse "UNENCRYPTED_REMOVED" "migrate export no longer accepts --unencrypted"
        ;;
      --passphrase|--passphrase=*)
        dl_migrate_refuse "UNKNOWN_ARGUMENT" "The argument is not registered."
        ;;
      --passphrase-file|--passphrase-fd)
        if [[ $((index + 1)) -ge "$argc" || "${raw[$((index + 1))]}" == -* || -z "${raw[$((index + 1))]}" ]]; then
          dl_migrate_refuse "UNKNOWN_ARGUMENT" "The option requires a value."
        fi
        value="${raw[$((index + 1))]}"
        if [[ "$arg" == "--passphrase-file" ]]; then
          if [[ "$saw_file" -eq 1 || "$saw_fd" -eq 1 ]]; then
            dl_migrate_refuse "PASSPHRASE_SOURCE_CONFLICT" "use one passphrase source"
          fi
          saw_file=1
          MEGA2_MIGRATE_PASSPHRASE_FILE="$value"
          export MEGA2_MIGRATE_PASSPHRASE_FILE
        else
          if [[ ! "$value" =~ ^[0-9]+$ ]]; then
            dl_migrate_refuse "PASSPHRASE_FD_INVALID" "the passphrase fd is not a numeric descriptor"
          fi
          if [[ "$saw_file" -eq 1 || "$saw_fd" -eq 1 ]]; then
            dl_migrate_refuse "PASSPHRASE_SOURCE_CONFLICT" "use one passphrase source"
          fi
          saw_fd=1
          MEGA2_MIGRATE_PASSPHRASE_FD="$value"
          export MEGA2_MIGRATE_PASSPHRASE_FD
        fi
        index=$((index + 2))
        ;;
      --passphrase-file=*|--passphrase-fd=*)
        value="${arg#*=}"
        if [[ -z "$value" || "$value" == -* ]]; then
          dl_migrate_refuse "UNKNOWN_ARGUMENT" "The option requires a non-empty value."
        fi
        if [[ "$arg" == --passphrase-file=* ]]; then
          if [[ "$saw_file" -eq 1 || "$saw_fd" -eq 1 ]]; then
            dl_migrate_refuse "PASSPHRASE_SOURCE_CONFLICT" "use one passphrase source"
          fi
          saw_file=1
          MEGA2_MIGRATE_PASSPHRASE_FILE="$value"
          export MEGA2_MIGRATE_PASSPHRASE_FILE
        else
          if [[ ! "$value" =~ ^[0-9]+$ ]]; then
            dl_migrate_refuse "PASSPHRASE_FD_INVALID" "the passphrase fd is not a numeric descriptor"
          fi
          if [[ "$saw_file" -eq 1 || "$saw_fd" -eq 1 ]]; then
            dl_migrate_refuse "PASSPHRASE_SOURCE_CONFLICT" "use one passphrase source"
          fi
          saw_fd=1
          MEGA2_MIGRATE_PASSPHRASE_FD="$value"
          export MEGA2_MIGRATE_PASSPHRASE_FD
        fi
        index=$((index + 1))
        ;;
      *)
        DL_PREPARED_ARGS+=("$arg")
        index=$((index + 1))
        ;;
    esac
  done
}

run_py() {
  dl_arm_runtime_cleanup
  make_py_runtime
  if [[ "${DL_MODULES_READY:-}" == 1 && "${DL_RUNTIME_OWNER_PID:-}" == "$$" && "${DL_OWNED_RUNTIME_DIR:-}" == "$SCRIPT_RUNTIME_DIR" && -f "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" && ! -L "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" ]]; then
    python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" "$@"
    return $?
  fi
  local dl_self="${BASH_SOURCE[0]:-}" rc=0
  # A buffered bash -s script can use the same verified payload reader.
  if [[ -z "$dl_self" && "$-" == *s* && -f /dev/stdin ]]; then
    dl_self=/dev/stdin
  fi
  if [[ -n "$dl_self" && -f "$dl_self" && -r "$dl_self" && ! -p "$dl_self" && "$dl_self" != */sh_00_base.sh && "$dl_self" != "main" ]]; then
    python3 -I -B -c '
import hashlib, os, re, sys
from pathlib import Path
src, root = sys.argv[1], Path(sys.argv[2])
try:
    if src == "/dev/stdin":
        # Leave the shell parser at its current position.
        txt = os.pread(0, os.fstat(0).st_size, 0).decode("utf-8")
    else:
        txt = Path(src).read_text(encoding="utf-8")
except (OSError, UnicodeDecodeError):
    sys.exit(97)
s_mark = "\ndl_write_payload() {\n"
e_mark = "\n  DL_VERIFY_" + "BATCH=0\n  dl_flush_verify_sha256\n"
s_idx = txt.find(s_mark)
e_idx = txt.find(e_mark, s_idx + len(s_mark)) if s_idx >= 0 else -1
if s_idx < 0 or e_idx < 0:
    sys.exit(97)
body = txt[s_idx + len(s_mark):e_idx]
if "@@DL_" + "PAYLOAD@@" in body:
    sys.exit(97)
cat_re = re.compile(r"^  cat (>|>>) \"\x24root/deploy_local/py/([A-Za-z0-9_]+\.py)\" <<\x27([A-Za-z0-9]+)\x27\Z")
ver_re = re.compile(r"^  dl_verify_sha256 \"\x24root/deploy_local/py/([A-Za-z0-9_]+\.py)\" \"([0-9a-f]{64})\"\Z")
chunks, wants, pos, blen = {}, {}, 0, len(body)
while pos < blen:
    nl = body.find("\n", pos)
    line = body[pos:] if nl < 0 else body[pos:nl]
    pos = blen if nl < 0 else nl + 1
    mc = cat_re.match(line)
    if mc:
        mode, fn, delim = mc.group(1), mc.group(2), mc.group(3)
        if (mode == ">" and fn in chunks) or (mode == ">>" and fn not in chunks):
            sys.stderr.write("not ok: unpacked module checksum mismatch\n")
            sys.exit(1)
        if body.startswith(delim + "\n", pos):
            chunk = b""
            pos += len(delim) + 1
        else:
            ed = body.find("\n" + delim + "\n", pos)
            if ed < 0:
                sys.stderr.write("not ok: unpacked module checksum mismatch\n")
                sys.exit(1)
            chunk = body[pos:ed + 1].encode("utf-8")
            pos = ed + len(delim) + 2
        chunks[fn] = chunk if mode == ">" else chunks[fn] + chunk
        continue
    mv = ver_re.match(line)
    if mv:
        fn, want = mv.group(1), mv.group(2)
        if fn in wants:
            sys.stderr.write("not ok: unpacked module checksum mismatch\n")
            sys.exit(1)
        wants[fn] = want
if not wants or set(chunks) != set(wants):
    sys.stderr.write("not ok: unpacked module checksum mismatch\n")
    sys.exit(1)
for fn, want in wants.items():
    if hashlib.sha256(chunks[fn]).hexdigest() != want:
        sys.stderr.write("not ok: unpacked module checksum mismatch\n")
        sys.exit(1)
pkg_base, py_dir = root / "deploy_local", root / "deploy_local" / "py"
if pkg_base.is_symlink() or py_dir.is_symlink():
    sys.stderr.write("not ok: unsafe Python runtime directory\n")
    sys.exit(1)
old_u = os.umask(0o077)
try:
    py_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
finally:
    os.umask(old_u)
if pkg_base.is_symlink() or py_dir.is_symlink():
    sys.stderr.write("not ok: unsafe Python runtime directory\n")
    sys.exit(1)
oflags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
for fn, data in chunks.items():
    p = py_dir / fn
    if p.is_symlink():
        sys.stderr.write("not ok: unsafe Python script path\n")
        sys.exit(1)
    fd = os.open(p, oflags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
    finally:
        if fd >= 0:
            os.close(fd)
sys.dont_write_bytecode = True
sys.path.insert(0, str(root))
from deploy_local.py.app import main
sys.exit(main(sys.argv[3:]))
' "$dl_self" "$SCRIPT_RUNTIME_DIR" "$@" || rc=$?
    if [[ "$rc" -ne 97 ]]; then
      if [[ -f "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" && ! -L "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" ]]; then
        DL_MODULES_READY=1
      fi
      return "$rc"
    fi
  fi
  dl_ensure_modules
  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/_bootstrap.py" "$@"
}

# ---------------------------------------------------------------------------
# DL-42: strict CLI boundary. Only the legacy wizard surface (no arguments,
# help, `--self-test*`, a single mode/compose/URL argument) falls through to
# sh_10_wizard.sh; every other command, flag and unknown token reaches the
# Python CLI so unknown input fails closed with a structured error.
# ---------------------------------------------------------------------------

dl_cli_trim_ascii_spaces() {
  local s="${1-}"
  s="${s#"${s%%[! $'\t']*}"}"
  s="${s%"${s##*[! $'\t']}"}"
  printf '%s' "$s"
}

dl_cli_normalize_legacy_arg() {
  local arg="${1-}" trimmed
  DL_NORMALIZED_ARG="$arg"
  case "$arg" in
    [Hh][Tt][Tt][Pp]://*)
      DL_NORMALIZED_ARG="http://${arg#*://}"
      return 0
      ;;
    [Hh][Tt][Tt][Pp][Ss]://*)
      DL_NORMALIZED_ARG="https://${arg#*://}"
      return 0
      ;;
  esac
  trimmed="$(dl_cli_trim_ascii_spaces "$arg")"
  case "$trimmed" in
    megaui|MegaUI|MEGAUI|storage|storage-only|STORAGE|STORAGE-ONLY)
      DL_NORMALIZED_ARG="$trimmed"
      ;;
  esac
  return 0
}

dl_cli_valid_http_url() {
  local raw="${1:-}"
  case "$raw" in
    [Hh][Tt][Tt][Pp]://*|[Hh][Tt][Tt][Pp][Ss]://*) ;;
    *) return 1 ;;
  esac
  command -v python3 >/dev/null 2>&1 || return 1
  python3 -I -B -c '
import ipaddress, re, sys, unicodedata, urllib.parse
try:
    text = sys.argv[1].encode("utf-8", "surrogateescape").decode("utf-8")
except UnicodeDecodeError:
    sys.exit(1)
if not text.lower().startswith(("http://", "https://")):
    sys.exit(1)
if any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in text):
    sys.exit(1)
try:
    parsed = urllib.parse.urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        sys.exit(1)
    port = parsed.port
    if port is not None and not (0 <= port <= 65535):
        sys.exit(1)
    if any(ord(ch) > 127 and any(d in "/?#@:[]\\" or d.isspace() for d in unicodedata.normalize("NFKC", ch)) for ch in parsed.netloc):
        sys.exit(1)
    if "@" in parsed.netloc:
        userinfo, authority = parsed.netloc.rsplit("@", 1)
        if "[" in userinfo or "]" in userinfo:
            sys.exit(1)
    else:
        authority = parsed.netloc
    if "[" in authority or "]" in authority:
        if not authority.startswith("[") or "]" not in authority:
            sys.exit(1)
        end = authority.index("]")
        ipv6_host = authority[1:end]
        suffix = authority[end + 1:]
        if "[" in ipv6_host or "]" in ipv6_host or "%" in ipv6_host:
            sys.exit(1)
        if suffix and not (suffix.startswith(":") and len(suffix) > 1 and suffix[1:].isdigit()):
            sys.exit(1)
        ipaddress.IPv6Address(ipv6_host)
        sys.exit(0)
    host_part, sep, port_part = authority.partition(":")
    if not host_part or (sep and (not port_part or ":" in port_part or not port_part.isdigit())):
        sys.exit(1)
    if any(ord(ch) < 128 and not (ch.isalnum() or ch in "._-") for ch in host_part):
        sys.exit(1)
    if any(ord(ch) >= 128 for ch in host_part):
        puny = host_part.encode("idna").decode("ascii")
        sys.exit(0 if re.fullmatch(r"[A-Za-z0-9._-]+", puny) else 1)
    sys.exit(0 if re.fullmatch(r"[A-Za-z0-9._-]+", host_part) else 1)
except (UnicodeError, ValueError):
    sys.exit(1)
' "$raw"
  return $?
}

dl_cli_legacy_passthrough() {
  [[ $# -eq 0 ]] && return 0
  [[ $# -eq 1 ]] || return 1
  local arg="${1-}" trimmed cleaned cleaned_no_tab
  case "$arg" in
    -*) return 1 ;;
    [Hh][Tt][Tt][Pp]://*|[Hh][Tt][Tt][Pp][Ss]://*)
      dl_cli_valid_http_url "$arg"
      return $?
      ;;
    "")
      return 0
      ;;
  esac
  trimmed="$(dl_cli_trim_ascii_spaces "$arg")"
  case "$trimmed" in
    megaui|MegaUI|MEGAUI|storage|storage-only|STORAGE|STORAGE-ONLY)
      cleaned_no_tab="$(printf '%s' "$arg" | LC_ALL=C tr -d '\001-\010\013-\037\177')"
      [[ "$cleaned_no_tab" == "$arg" ]] && return 0
      return 1
      ;;
  esac
  case "$arg" in
    *.yml|*.yaml)
      cleaned="$(printf '%s' "$arg" | LC_ALL=C tr -d '\001-\037\177')"
      [[ "$cleaned" == "$arg" ]] && return 0
      return 1
      ;;
  esac
  return 1
}

dl_cli_handled_by_wizard() {
  [[ $# -eq 0 ]] && return 0
  case "${1:-}" in
    -h|--help|--self-test-gateway)
      [[ $# -eq 1 ]] && return 0
      return 1
      ;;
    --self-test)
      if [[ $# -eq 1 ]] || [[ $# -eq 2 && "${2:-}" == --strict-engine ]]; then
        return 0
      fi
      return 1
      ;;
  esac
  dl_cli_legacy_passthrough "$@"
}

# Public wizard skip switch. Strip --skip-post-test only when the remaining
# arguments still belong to the wizard surface, then export SKIP_POST_TEST=1.
dl_prepare_wizard_skip_post_test() {
  local -a kept=()
  local arg saw=0
  for arg in "$@"; do
    if [[ "$arg" == "--skip-post-test" ]]; then
      saw=1
      continue
    fi
    kept+=("$arg")
  done
  [[ "$saw" == 1 ]] || return 1
  if dl_cli_handled_by_wizard ${kept[@]+"${kept[@]}"}; then
    SKIP_POST_TEST=1
    export SKIP_POST_TEST
    DL_WIZARD_ARGS=()
    if [[ ${#kept[@]} -gt 0 ]]; then
      DL_WIZARD_ARGS=("${kept[@]}")
    fi
    return 0
  fi
  return 1
}

# ---------------------------------------------------------------------------
# DL-45: `--dry-run` renders only inside a private `0700` mktemp preview,
# clears it via EXIT/INT/TERM traps, and blocks mutating Docker commands.
# ---------------------------------------------------------------------------

dl45_docker_guard() {
  local expect_val=0 tok group="" saw_hv=0 j len ch rest consumed_next arg_i=0 total=$#
  for tok in "$@"; do
    arg_i=$((arg_i + 1))
    if [[ "$expect_val" == 1 ]]; then
      expect_val=0
      continue
    fi
    if [[ -n "$group" ]]; then
      case "$group:$tok" in
        image:ls|image:list|image:inspect|image:history|\
        container:ls|container:list|container:inspect|container:logs|container:top|container:port|container:stats|container:diff|\
        volume:ls|volume:list|volume:inspect|\
        network:ls|network:list|network:inspect|\
        system:df|system:info|system:events|\
        context:ls|context:list|context:inspect|context:show)
          return 0
          ;;
        *:--help|*:-h)
          if [[ "$arg_i" -eq "$total" ]]; then
            return 0
          fi
          ;;
      esac
      printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
      return 78
    fi
    case "$tok" in
      -H|--host|-c|--context|--config|-l|--log-level|--tlscacert|--tlscert|--tlskey)
        expect_val=1
        continue
        ;;
      --host=*|--context=*|--config=*|--log-level=*|--tlscacert=*|--tlscert=*|--tlskey=*)
        if [[ -z "${tok#*=}" ]]; then
          printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
          return 78
        fi
        continue
        ;;
      --debug=*|--tls=*|--tlsverify=*)
        case "${tok#*=}" in
          true|false|1|0|t|f|T|F|TRUE|FALSE|True|False) continue ;;
          *)
            printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
            return 78
            ;;
        esac
        ;;
      --debug|--tls|--tlsverify)
        continue
        ;;
      --version|--help)
        saw_hv=1
        continue
        ;;
      --*)
        printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
        return 78
        ;;
      -*?)
        rest="${tok#-}"
        len=${#rest}
        j=0
        consumed_next=0
        while [[ "$j" -lt "$len" ]]; do
          ch="${rest:$j:1}"
          case "$ch" in
            D)
              j=$((j + 1))
              ;;
            v|h)
              saw_hv=1
              j=$((j + 1))
              ;;
            H|c|l)
              if [[ $((j + 1)) -ge "$len" ]]; then
                expect_val=1
                consumed_next=1
              fi
              break
              ;;
            *)
              printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
              return 78
              ;;
          esac
        done
        continue
        ;;
      -)
        printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
        return 78
        ;;
      version|info|ps|images|inspect|logs|stats|top|port|diff|history|search|events|help)
        return 0
        ;;
      image|container|volume|network|system|context)
        group="$tok"
        continue
        ;;
      *)
        printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
        return 78
        ;;
    esac
  done
  if [[ "$expect_val" == 1 || -n "$group" || "$saw_hv" != 1 ]]; then
    printf '%s\n' '{"error":{"code":"DRY_RUN_CONTAINER_MUTATION_FORBIDDEN","message":"Dry-run forbids image and container mutations."}}' >&2
    return 78
  fi
  return 0
}

dl45_docker() {
  dl45_docker_guard "$@" || return $?
  command docker "$@"
}

dl45_has_dry_run() {
  local arg
  for arg in "$@"; do
    if [[ "$arg" == "--dry-run" ]]; then
      return 0
    fi
  done
  return 1
}

dl45_may_be_dry_run() {
  local expect_val=0 arg
  if [[ -n "${DL45_DRY_RUN:-}" ]]; then
    return 0
  fi
  for arg in "$@"; do
    if [[ "$expect_val" == 1 ]]; then
      expect_val=0
      if [[ -n "$arg" && "$arg" != -* ]]; then
        case "$arg" in
          *dry_run*) return 0 ;;
        esac
        continue
      fi
    fi
    case "$arg" in
      --config|--config=*) return 0 ;;
      --set) expect_val=1 ;;
      --set=*dry_run*) return 0 ;;
      --unset|--secret-file|--secret-fd|--mode) expect_val=1 ;;
    esac
  done
  return 1
}

dl45_resolve_logical_path() {
  local raw="$1" suffix="" cur tail resolved norm="" seg phys_cwd=""
  local -a parts=() stack=()
  if [[ "$raw" == "~" ]]; then
    raw="${HOME:-}"
  elif [[ "$raw" == "~/"* ]]; then
    raw="${HOME:-}/${raw#\~/}"
  fi
  if [[ "$raw" != /* ]]; then
    phys_cwd=$(pwd -P 2>/dev/null || printf '%s' "$PWD")
    raw="${phys_cwd%/}/$raw"
  fi
  IFS='/' read -r -a parts <<< "$raw"
  for seg in "${parts[@]+"${parts[@]}"}"; do
    if [[ -z "$seg" || "$seg" == "." ]]; then
      continue
    elif [[ "$seg" == ".." ]]; then
      if [[ ${#stack[@]} -gt 0 ]]; then
        unset 'stack[${#stack[@]}-1]'
      fi
    else
      stack+=("$seg")
    fi
  done
  if [[ ${#stack[@]} -eq 0 ]]; then
    norm="/"
  else
    for seg in "${stack[@]}"; do
      norm="${norm}/$seg"
    done
  fi
  cur="$norm"
  while [[ ! -e "$cur" && "$cur" != "/" ]]; do
    tail="${cur##*/}"
    suffix="${tail}${suffix:+/$suffix}"
    cur="${cur%/*}"
    cur="${cur:-/}"
  done
  if resolved=$(CDPATH='' cd -P "$cur" 2>/dev/null && pwd -P); then
    if [[ -n "$suffix" ]]; then
      DL45_RESOLVED_PATH="${resolved%/}/$suffix"
    else
      DL45_RESOLVED_PATH="$resolved"
    fi
    return 0
  fi
  DL45_RESOLVED_PATH="${norm%/}"
  DL45_RESOLVED_PATH="${DL45_RESOLVED_PATH:-/}"
}

dl45_path_same_or_inside_fast() {
  local rp="${1%/}" dep="${2%/}" anc
  rp="${rp:-/}"
  dep="${dep:-/}"
  if [[ "$rp" == "$dep" || "$rp" == "${dep%/}"/* ]]; then
    return 0
  fi
  if [[ -e "$dep" ]]; then
    anc="$rp"
    while :; do
      if [[ "$anc" -ef "$dep" ]]; then
        return 0
      fi
      [[ "$anc" == "/" ]] && break
      anc="${anc%/*}"
      anc="${anc:-/}"
    done
  fi
  return 1
}

dl45_canonical_precheck() {
  local resolved_parent="$1" explicit_dry="$2" fast_ok=1 seen_dry=0 seen_ni=0 seen_mode=0 seen_pc=0 arg env_k dep_raw dep_chk dep_res dl_self rc=0
  shift 2
  if [[ "$explicit_dry" != 1 ]]; then
    fast_ok=0
  else
    for arg in "$@"; do
      case "$arg" in
        --dry-run)
          if [[ "$seen_dry" == 1 ]]; then fast_ok=0; break; fi
          seen_dry=1
          ;;
        --non-interactive)
          if [[ "$seen_ni" == 1 ]]; then fast_ok=0; break; fi
          seen_ni=1
          ;;
        --mode=storage-only|--mode=megaui)
          if [[ "$seen_mode" == 1 ]]; then fast_ok=0; break; fi
          seen_mode=1
          ;;
        --print-config)
          if [[ "$seen_pc" == 1 ]]; then fast_ok=0; break; fi
          seen_pc=1
          ;;
        *)
          fast_ok=0
          break
          ;;
      esac
    done
  fi
  if [[ "$fast_ok" == 1 ]]; then
    for env_k in "${!MEGA2_@}"; do
      case "$env_k" in
        MEGA2_DEPLOY_DIR)
          [[ -n "${MEGA2_DEPLOY_DIR:-}" ]] || { fast_ok=0; break; }
          ;;
        MEGA2_DEPLOY_LANG)
          case "${MEGA2_DEPLOY_LANG:-}" in
            en|zh) ;;
            *) fast_ok=0; break ;;
          esac
          ;;
        *)
          fast_ok=0
          break
          ;;
      esac
    done
  fi
  if [[ "$fast_ok" == 1 && -n "${NO_COLOR:-}" ]]; then
    case "${NO_COLOR}" in
      *[!A-Za-z0-9_./+:@,-]*) fast_ok=0 ;;
    esac
  fi
  if [[ "$fast_ok" == 1 ]]; then
    dep_raw="${MEGA2_DEPLOY_DIR-}"
    dep_chk="${dep_raw:-${HOME:-}}"
    case "$dep_chk" in
      /*) ;;
      *) fast_ok=0 ;;
    esac
    if [[ -n "$dep_raw" && -z "${dep_raw//\//}" ]]; then
      fast_ok=0
    fi
    case "$dep_chk" in
      */..|*/../*|*/.|*/./*|*[!A-Za-z0-9_./+:@,-]*) fast_ok=0 ;;
    esac
    if [[ "$fast_ok" == 1 ]]; then
      [[ -n "$dep_raw" ]] || dep_raw="${HOME:-}/.mega2"
      dl45_resolve_logical_path "$dep_raw"
      dep_res="${DL45_RESOLVED_PATH%/}"
      dep_res="${dep_res:-/}"
      if [[ ! -e "${dep_res}/deploy-state.json" ]]; then
        if [[ -z "$resolved_parent" ]]; then
          printf '%s\n' '{"error":{"code":"PREVIEW_PARENT_MISSING","message":"The preview parent must exist."}}' >&2
          return 2
        fi
        case "$resolved_parent" in
          *[[:cntrl:]]*)
            printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent path contains control characters."}}' >&2
            return 2
            ;;
        esac
        if dl45_path_same_or_inside_fast "$resolved_parent" "$dep_res"; then
          printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"Preview parent cannot reside inside the real deployment directory."}}' >&2
          return 2
        fi
        return 12
      fi
    fi
  fi
  dl_self="${BASH_SOURCE[0]:-}"
  if [[ -n "$dl_self" && -f "$dl_self" && -r "$dl_self" && ! -p "$dl_self" && "$dl_self" != "main" ]]; then
    python3 -I -B -c '
import hashlib,os,re,sys,types
from pathlib import Path
src,rp,edry=sys.argv[1],sys.argv[2],sys.argv[3]=="1"
targs=("options_schema.py","config_loader.py","app.py")
sp=Path(src)
if sp.name=="sh_00_base.sh":
 pdir=sp.parent/"py"
 mods={f:(pdir/f).read_bytes() for f in targs}
else:
 txt=sp.read_text(encoding="utf-8")
 si=txt.find("\ndl_write_payload() {\n")
 if si<0:sys.exit(12 if edry else 0)
 cr=re.compile(r"^\s+cat\s+(>|>>)\s+\"\x24root/deploy_local/py/([A-Za-z0-9_]+\.py)\"\s+<<\x27([A-Za-z0-9]+)\x27;?\Z")
 vr=re.compile(r"^\s+dl_verify_sha256\s+\"\x24root/deploy_local/py/([A-Za-z0-9_]+\.py)\"\s+\"([0-9a-f]{64})\";?\Z")
 mods,wants,pos,bl={}, {},si,len(txt)
 while pos<bl:
  nl=txt.find("\n",pos)
  ln=txt[pos:] if nl<0 else txt[pos:nl]
  pos=bl if nl<0 else nl+1
  if ln.lstrip().startswith("DL_VERIFY_"+"BATCH=0"):break
  mc=cr.match(ln)
  if mc:
   md,fn,dl=mc.group(1),mc.group(2),mc.group(3)
   if txt.startswith(dl+"\n",pos):ck=b"";pos+=len(dl)+1
   else:
    ex=txt.find("\n"+dl+"\n",pos)
    if ex<0:sys.exit(1)
    ck=txt[pos:ex+1].encode("utf-8");pos=ex+len(dl)+2
   if fn in targs:mods[fn]=ck if md==">" else mods.get(fn,b"")+ck
   continue
  mv=vr.match(ln)
  if mv and mv.group(1) in targs:wants[mv.group(1)]=mv.group(2)
 if "@@DL_"+"PAYLOAD@@" in txt[si:pos]:sys.exit(12 if edry else 0)
 if set(wants)!=set(targs) or any(hashlib.sha256(mods.get(k,b"")).hexdigest()!=v for k,v in wants.items()):
  sys.stderr.write("not ok: unpacked module checksum mismatch\n");sys.exit(1)
pr=types.ModuleType("deploy_local");pr.__path__=[]
pp=types.ModuleType("deploy_local.py");pp.__path__=[]
sys.modules["deploy_local"]=pr;sys.modules["deploy_local.py"]=pp
for mn,fn in (("options_schema","options_schema.py"),("config_loader","config_loader.py"),("app","app.py")):
 m=types.ModuleType("deploy_local.py."+mn);sys.modules["deploy_local.py."+mn]=m;setattr(pp,mn,m)
 m.__file__=fn
 exec(mods[fn],m.__dict__)
sys.exit(sys.modules["deploy_local.py.app"].precheck_dry_run_parent(sys.argv[4:],rp,explicit_dry=edry))
' "$dl_self" "$resolved_parent" "$explicit_dry" "$@" || rc=$?
  else
    declare -f dl_write_payload | python3 -I -B -c '
import hashlib,os,re,sys,types
rp,edry=sys.argv[2],sys.argv[3]=="1"
targs=("options_schema.py","config_loader.py","app.py")
txt=sys.stdin.buffer.read().decode("utf-8")
if not txt:sys.exit(12 if edry else 0)
cr=re.compile(r"^\s+cat\s+(>|>>)\s+\"\x24root/deploy_local/py/([A-Za-z0-9_]+\.py)\"\s+<<\x27([A-Za-z0-9]+)\x27;?\Z")
vr=re.compile(r"^\s+dl_verify_sha256\s+\"\x24root/deploy_local/py/([A-Za-z0-9_]+\.py)\"\s+\"([0-9a-f]{64})\";?\Z")
mods,wants,pos,bl={}, {},0,len(txt)
while pos<bl:
 nl=txt.find("\n",pos)
 ln=txt[pos:] if nl<0 else txt[pos:nl]
 pos=bl if nl<0 else nl+1
 if ln.lstrip().startswith("DL_VERIFY_"+"BATCH=0"):break
 mc=cr.match(ln)
 if mc:
  md,fn,dl=mc.group(1),mc.group(2),mc.group(3)
  if txt.startswith(dl+"\n",pos):ck=b"";pos+=len(dl)+1
  else:
   ex=txt.find("\n"+dl+"\n",pos)
   if ex<0:sys.exit(1)
   ck=txt[pos:ex+1].encode("utf-8");pos=ex+len(dl)+2
  if fn in targs:mods[fn]=ck if md==">" else mods.get(fn,b"")+ck
  continue
 mv=vr.match(ln)
 if mv and mv.group(1) in targs:wants[mv.group(1)]=mv.group(2)
if set(wants)!=set(targs) or any(hashlib.sha256(mods.get(k,b"")).hexdigest()!=v for k,v in wants.items()):
 sys.stderr.write("not ok: unpacked module checksum mismatch\n");sys.exit(1)
pr=types.ModuleType("deploy_local");pr.__path__=[]
pp=types.ModuleType("deploy_local.py");pp.__path__=[]
sys.modules["deploy_local"]=pr;sys.modules["deploy_local.py"]=pp
for mn,fn in (("options_schema","options_schema.py"),("config_loader","config_loader.py"),("app","app.py")):
 m=types.ModuleType("deploy_local.py."+mn);sys.modules["deploy_local.py."+mn]=m;setattr(pp,mn,m)
 m.__file__=fn
 exec(mods[fn],m.__dict__)
sys.exit(sys.modules["deploy_local.py.app"].precheck_dry_run_parent(sys.argv[4:],rp,explicit_dry=edry))
' "-" "$resolved_parent" "$explicit_dry" "$@" || rc=$?
  fi
  return "$rc"
}

dl45_validate_preview_parent() {
  local parent="${TMPDIR:-/tmp}" um mode owner bits resolved_parent me
  case "$parent" in
    *[[:cntrl:]]*)
      printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent path contains control characters."}}' >&2
      return 2
      ;;
  esac
  parent=${parent%/}
  parent=${parent:-/tmp}
  if [[ -z "$parent" || ! -d "$parent" ]]; then
    return 11
  fi
  if ! resolved_parent=$(CDPATH='' cd -P "$parent" 2>/dev/null && pwd -P && printf x); then
    return 11
  fi
  resolved_parent="${resolved_parent%$'\n'x}"
  case "$resolved_parent" in
    *[[:cntrl:]]*)
      printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent path contains control characters."}}' >&2
      return 2
      ;;
  esac
  um=$(dl_path_uid_mode "$resolved_parent" 2>/dev/null) || {
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent permissions cannot be read."}}' >&2
    return 2
  }
  owner="${um%%:*}"
  mode="${um#*:}"
  case "$mode" in ''|*[!0-7]*) printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent permissions are invalid."}}' >&2; return 2 ;; esac
  bits=$((8#$mode))
  if (( (bits & 0022) != 0 && (bits & 01000) == 0 )); then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent is group or world writable without sticky bit."}}' >&2
    return 2
  fi
  me="${EUID:-}"
  [[ -n "$me" ]] || me=$(dl_uid)
  if [[ "$owner" != "$me" && "$owner" != 0 ]]; then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The preview parent owner is invalid."}}' >&2
    return 2
  fi
  DL45_RESOLVED_PATH="$resolved_parent"
  return 0
}

dl45_run_dry() {
  local parent="${TMPDIR:-/tmp}" rc=0 resolved_parent=""
  parent=${parent%/}
  parent=${parent:-/tmp}
  if [[ -n "$parent" && -d "$parent" ]]; then
    if resolved_parent=$(CDPATH='' cd -P "$parent" 2>/dev/null && pwd -P && printf x); then
      resolved_parent="${resolved_parent%$'\n'x}"
    else
      resolved_parent=""
    fi
  fi
  dl45_canonical_precheck "$resolved_parent" 1 "$@" || rc=$?
  if [[ "$rc" -eq 13 ]]; then
    local lrc=0
    run_py cli "$@" || lrc=$?
    return "$lrc"
  elif [[ "$rc" -ne 12 ]]; then
    return "$rc"
  fi
  rc=0
  dl45_validate_preview_parent || rc=$?
  if [[ "$rc" -eq 11 ]]; then
    printf '%s\n' '{"error":{"code":"PREVIEW_PARENT_MISSING","message":"The preview parent must exist."}}' >&2
    return 2
  elif [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  resolved_parent="$DL45_RESOLVED_PATH"
  SECURE_TMP_BASE="$resolved_parent"
  DL45_PREVIEW_PARENT="$resolved_parent"
  DL45_PREVIEW_OWNER_PID="$$"
  trap cleanup_tmp EXIT
  trap 'cleanup_tmp; exit 130' INT
  trap 'cleanup_tmp; exit 143' TERM
  DL_TRAPS_ARMED=1
  if ! dl_alloc_mktemp_dir "$resolved_parent" "mega2-preview." preview; then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The private preview directory could not be created."}}' >&2
    return 2
  fi
  if [[ -L "$DL45_PREVIEW_DIR" || ! -d "$DL45_PREVIEW_DIR" ]]; then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The private preview directory is insecure."}}' >&2
    return 2
  fi
  DL45_DRY_RUN=1
  export DL45_DRY_RUN DL45_PREVIEW_PARENT DL45_PREVIEW_DIR
  docker() { dl45_docker "$@"; }
  (umask 077; : >"$DL45_PREVIEW_DIR/stdout.json")
  if [[ -L "$DL45_PREVIEW_DIR/stdout.json" ]]; then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The private preview file is insecure."}}' >&2
    return 2
  fi
  rc=0
  run_py cli "$@" >"$DL45_PREVIEW_DIR/stdout.json" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    return "$rc"
  fi
  command cat "$DL45_PREVIEW_DIR/stdout.json"
  return 0
}

# `test --dry-run` (handed to sh_40) and `update --dry-run` (run without a
# preview) never pass through dl45_run_dry. They still must not allocate a
# runtime inside the real deployment directory, so refuse INSECURE_PREVIEW
# here before anything is created. Every other precheck outcome is left to the
# command's own path, so this only adds the containment refusal.
dl45_lifecycle_dry_containment() {
  local parent="${TMPDIR:-/tmp}" resolved_parent="" rc=0 err_text=""
  dl45_has_dry_run "$@" || return 0
  parent=${parent%/}
  parent=${parent:-/tmp}
  if [[ -n "$parent" && -d "$parent" ]]; then
    if resolved_parent=$(CDPATH='' cd -P "$parent" 2>/dev/null && pwd -P && printf x); then
      resolved_parent="${resolved_parent%$'\n'x}"
    else
      resolved_parent=""
    fi
  fi
  [[ -n "$resolved_parent" ]] || return 0
  err_text=$(dl45_canonical_precheck "$resolved_parent" 1 --dry-run 2>&1 >/dev/null) || rc=$?
  if [[ "$rc" == 2 && "$err_text" == *'"INSECURE_PREVIEW"'* ]]; then
    printf '%s\n' "$err_text" >&2
    return 2
  fi
  return 0
}

dl45_prepare_indirect_dry_run() {
  local parent="${TMPDIR:-/tmp}" resolved_parent="" pre_rc=0 v_rc=0
  parent=${parent%/}
  parent=${parent:-/tmp}
  if [[ -n "$parent" && -d "$parent" ]]; then
    if resolved_parent=$(CDPATH='' cd -P "$parent" 2>/dev/null && pwd -P && printf x); then
      resolved_parent="${resolved_parent%$'\n'x}"
    else
      resolved_parent=""
    fi
  fi
  dl45_canonical_precheck "$resolved_parent" 0 "$@" || pre_rc=$?
  if [[ "$pre_rc" -eq 0 || "$pre_rc" -eq 13 ]]; then
    return 0
  elif [[ "$pre_rc" -ne 12 ]]; then
    return "$pre_rc"
  fi
  dl45_validate_preview_parent || v_rc=$?
  if [[ "$v_rc" -eq 11 ]]; then
    printf '%s\n' '{"error":{"code":"PREVIEW_PARENT_MISSING","message":"The preview parent must exist."}}' >&2
    return 2
  elif [[ "$v_rc" -ne 0 ]]; then
    return "$v_rc"
  fi
  resolved_parent="$DL45_RESOLVED_PATH"
  SECURE_TMP_BASE="$resolved_parent"
  DL45_PREVIEW_PARENT="$resolved_parent"
  DL45_PREVIEW_OWNER_PID="$$"
  trap cleanup_tmp EXIT
  trap 'cleanup_tmp; exit 130' INT
  trap 'cleanup_tmp; exit 143' TERM
  DL_TRAPS_ARMED=1
  if ! dl_alloc_mktemp_dir "$resolved_parent" "mega2-preview." preview; then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The private preview directory could not be created."}}' >&2
    return 2
  fi
  if [[ -L "$DL45_PREVIEW_DIR" || ! -d "$DL45_PREVIEW_DIR" ]]; then
    printf '%s\n' '{"error":{"code":"INSECURE_PREVIEW","message":"The private preview directory is insecure."}}' >&2
    return 2
  fi
  export DL45_PREVIEW_PARENT DL45_PREVIEW_DIR
  docker() { dl45_docker "$@"; }
  return 0
}

dl44_oci_size_precheck() {
  python3 -I -B - "$@" <<'PY'
import json,os,re,stat,sys
from pathlib import Path
a,S,E,N=sys.argv[1:],sys.exit,os.environ,object()
if not a or a[0]in"test backup restore update migrate".split():S(0)
K=("oci.max_upload_chunk_bytes","oci.max_layer_size");D="deployment.deploy_dir"
V="--config --set --unset --secret-file --secret-fd --mode".split()
B="--non-interactive --dry-run --confirm-wipe --yes --accept-image-drift --regenerate-secrets".split()
A="--print-config --dump-defaults wipe".split()
cp=dd=act=None;cs=[];seen=set();i=0;n=len(a)
while i<n:
 t=a[i];p,eq,v=t.partition("=")
 if eq and p in V:
  if not v or v[0]=="-":S(0)
  if p=="--mode":
   if p in seen or v not in("storage-only","megaui"):S(0)
   seen.add(p)
  t=p;i+=1
 elif t in V:
  if i+1>=n or not a[i+1]or a[i+1][0]=="-":S(0)
  if t=="--mode":
   if t in seen or a[i+1]not in("storage-only","megaui"):S(0)
   seen.add(t)
  v=a[i+1];i+=2
 elif t in B:
  if t in seen:S(0)
  seen.add(t);i+=1;continue
 elif t in A:
  if act is not None:S(0)
  act=t;i+=1;continue
 elif t=="config"and i+1<n and a[i+1]in("show","defaults"):
  if act is not None:S(0)
  act="config "+a[i+1];i+=2;continue
 else:S(0)
 if t=="--config":
  if cp is not None:S(0)
  cp=v
 elif t=="--set":
  if"="not in v:S(0)
  k,sv=v.split("=",1)
  if k in K:cs.append(sv)
  elif k==D:dd=sv
  elif k in("deployment.dry_run","dry_run")and"--dry-run"in seen:S(0)
 elif t=="--unset":
  if v in("deployment.dry_run","dry_run")and"--dry-run"in seen:S(0)
if act in("--dump-defaults","config defaults"):S(0)
if act=="wipe"and(("--confirm-wipe"not in seen and"--yes"not in seen)or"--regenerate-secrets"in seen):S(0)
if"--dry-run"in seen:
 j=0
 while j<n:
  tj=a[j];pj,eqj,vj=tj.partition("=")
  if pj in("--set","--unset"):
   if eqj:valj=vj
   elif j+1<n:valj=a[j+1];j+=1
   else:valj=""
   kj=valj.split("=",1)[0]if pj=="--set"else valj
   if kj in("deployment.dry_run","dry_run"):S(0)
  j+=1
def ex(p):h=E.get("HOME");return os.path.abspath(os.path.join(h,p[2:].lstrip("/"))if h and(p=="~"or p[:2]=="~/")else os.path.expanduser(p))
class _TooBig(Exception):pass
class _Dup(Exception):pass
def rd(p,limit=1048576):
 q=""
 for x in p.split("/")[1:]:
  if x:
   q+="/"+x
   if os.path.islink(q)and not(sys.platform=="darwin"and q in("/tmp","/var","/etc")and os.readlink(q)=="private"+q):return
 try:
  with os.fdopen(os.open(p,os.O_RDONLY|getattr(os,"O_NOFOLLOW",0)|getattr(os,"O_NONBLOCK",0)),"rb")as h:
   if not stat.S_ISREG(os.fstat(h.fileno()).st_mode):return
   b=h.read()if limit is None else h.read(limit+1)
   if not b:return
   if limit is not None and len(b)>limit:raise _TooBig()
   return b.decode("utf-8")
 except _TooBig:raise
 except Exception:return
def ld(tx,nodup=False,strict=True):
 try:
  kw={"parse_constant":lambda _:1/0}if strict else{}
  if nodup:
   def hk(ps):
    m={}
    for k,v in ps:
     if k in m:raise _Dup(k)
     m[k]=v
    return m
   kw["object_pairs_hook"]=hk
  d=json.loads(tx,**kw)
  return d if type(d)is dict else N
 except _Dup as e:return e
 except Exception:return N
mn,mx,B,P=1<<20,64<<30,"expected a byte size","expected a positive byte size"
def er(m,c="INVALID_VALUE",k=K[0]):
 err={"code":c,"message":m}
 if k is not None:err["key"]=k
 print(json.dumps({"error":err},ensure_ascii=False,sort_keys=True),file=sys.stderr);S(2)
def chk(eff):
 if eff is N:return
 if eff is None:er("Option cannot be null.")
 if type(eff)is bool or type(eff)not in(int,str):er(B)
 if type(eff)is str:
  if any(ord(c)<32 or ord(c)==127 for c in eff):er("Control characters are not accepted.","CONTROL_CHARACTER")
  try:eff.encode("utf-8")
  except UnicodeEncodeError:er("String contains invalid UTF-8 surrogate code points.")
  s=eff.strip()
  if len(s)>32:er(f"expected at most {mx} bytes")
  if re.fullmatch(r"[1-9][0-9]*",s):
   if len(s)>20:er(f"expected at most {mx} bytes")
   sz=int(s)
  else:
   m=re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)\s*(?:([kmgt])(?:i?b)?|(b))?",s,re.I)
   if not m:er(P)
   ir,_,fr=m[1].partition(".");dg=(ir+fr).lstrip("0")
   if len(ir.lstrip("0")or"0")>20:er(f"expected at most {mx} bytes")
   if not dg:er(P)
   sz=(int(dg)*(1024**"bkmgt".index((m[2]or m[3]or"b").lower())))//(10**len(fr))
   if sz<=0:er(P)
 else:sz=eff
 if sz<mn or sz>mx:er(f"{B} between {mn} and {mx}")
for eff in cs+[E.get("MEGA2_OCI_MAX_LAYER_SIZE")or N]:chk(eff)
cd=N
try:tx=rd(ex(cp),1048576)if cp else None
except _TooBig:er("Configuration exceeds the one MiB limit.","CONFIG_TOO_LARGE",None)
except Exception:tx=None
if tx:
 if Path(cp).suffix.lower()==".json":
  d=ld(tx,True)
  if type(d)is _Dup:er("Duplicate JSON keys are rejected.","DUPLICATE_CONFIG_KEY",d.args[0])
  if type(d)is dict:
   x=d["values"]if list(d)==["values"]and type(d["values"])is dict else d
   flat={}
   def fl(doc,pref=""):
    for k,v in doc.items():
     if type(k)is not str or not k:return False
     dt=f"{pref}.{k}"if pref else k
     if type(v)is dict:
      if dt in K:er("Option value cannot be a JSON object.","INVALID_VALUE",dt)
      if v and not fl(v,dt):return False
     else:
      if dt in flat:er("Conflicting or duplicate configuration key.","DUPLICATE_CONFIG_KEY",dt)
      flat[dt]=v
    return True
   if fl(x):
    seen_k=False
    for fk,fv in flat.items():
     if fk in K:
      if seen_k:er("Duplicate or aliased configuration key.","DUPLICATE_CONFIG_KEY",fk)
      seen_k=True;chk(fv)
     elif fk==D and type(fv)is str:cd=fv
 else:
  tx=tx.replace("\r\n","\n");sk=set();cv=N
  if not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]",tx):
   for ln in tx.split("\n"):
    s=ln.strip(" \t")
    if not s or s[0]=="#":continue
    m=re.fullmatch(r"(?:export[ \t]+)?(MEGA2_[A-Z0-9_]+|NO_COLOR)[ \t]*=([ \t]*.*)",s)
    if not m or m[1]in sk:cv=cd=N;break
    k,g2=m.groups();sk.add(k);r=g2.lstrip(" \t")
    if r[:1]=="\x27":
     qm=re.fullmatch(r"\x27([^\x27$`\x00]*)\x27(?:[ \t]+#.*)?",r)
     if not qm:cv=cd=N;break
     v=qm[1]
    elif r[:1]=="\"":
     qm=re.fullmatch(r"\"((?:[^\"\\$`\x00]|\\[\\\"])*)\"(?:[ \t]+#.*)?",r)
     if not qm:cv=cd=N;break
     v=re.sub(r"\\([\\\"])",r"\1",qm[1])
    else:
     v=re.split(r"[ \t]+#",g2)[0].strip(" \t")
     if any(c in v for c in"$`\x00;|&<>()\x27\"\\"):cv=cd=N;break
    if k=="MEGA2_OCI_MAX_LAYER_SIZE":cv=v
    elif k=="MEGA2_DEPLOY_DIR":cd=v
  chk(cv)
try:sd=ex(dd if dd is not None else(E.get("MEGA2_DEPLOY_DIR")or(cd if cd is not N else"~/.mega2")))
except Exception:sd=None
d=ld(rd(os.path.join(sd,"deploy-state.json"),None)or"",False,False)if sd else N
v=d.get("values")if type(d)is dict and d.get("schema_version")==1 and type(d.get("values"))is dict else N
if type(v)is dict:
 seen_s=False
 for sk,sv in v.items():
  if sk in K:
   if seen_s:er(f"Saved state contains duplicate key or alias {sk!r}.","DUPLICATE_CONFIG_KEY",K[0])
   seen_s=True;chk(sv)
PY
}

# ---------------------------------------------------------------------------
# DL-11 / DL-55: the single-writer NDJSON bus owns `--events` and `--json`
# only. Every other flag, subcommand and mode keeps the strict CLI boundary.
# ---------------------------------------------------------------------------

dl_events_cli_requested() {
  local arg skip=0 saw_events=0 saw_json=0 leading=""
  for arg in "$@"; do
    if [[ "$skip" == 1 ]]; then
      skip=0
      continue
    fi
    case "$arg" in
      --) break ;;
      --config|--set|--unset|--secret-file|--secret-fd|--mode|--project|--deploy-dir|-p)
        skip=1
        ;;
      --events|--events=*)
        saw_events=1
        ;;
      --json|--json=*)
        saw_json=1
        ;;
      -*)
        ;;
      *)
        if [[ -z "$leading" ]]; then
          leading="$arg"
        fi
        ;;
    esac
  done
  if [[ "$saw_events" == 1 ]]; then
    return 0
  fi
  if [[ "$saw_json" == 1 && ( -z "$leading" || "$leading" == "deploy" ) ]]; then
    return 0
  fi
  return 1
}

dl_run_events_cli() {
  dl_ensure_modules
  python3 -I -B "$SCRIPT_RUNTIME_DIR/deploy_local/py/events.py" cli "$@"
}

dl_has_print_config() {
  local arg
  for arg in "$@"; do
    if [[ "$arg" == "--print-config" ]]; then
      return 0
    fi
  done
  return 1
}

dl_fault_preflight_requested() {
  # Only the narrow non-interactive + one --secret-file + --mode shape is a
  # fault preflight. Installer flags, including a repeated --secret-file, stay
  # on the real CLI and are not parsed here.
  local arg skip=0 saw_non=1 saw_secret=0 saw_mode=1
  for arg in "$@"; do
    if [[ "$skip" == 1 ]]; then
      skip=0
      continue
    fi
    case "$arg" in
      --print-config|--dry-run|--events|--json|--events=*|--json=*) return 1 ;;
      --yes|--confirm-wipe|--regenerate-secrets|--accept-drift|--accept-image-drift) return 1 ;;
      --set|--unset|--config|--secret-fd|--set=*|--unset=*|--config=*|--secret-fd=*) return 1 ;;
      --secret-file)
        saw_secret=$((saw_secret + 1))
        skip=1
        ;;
      --secret-file=*)
        saw_secret=$((saw_secret + 1))
        ;;
      --mode)
        saw_mode=0
        skip=1
        ;;
      --mode=*)
        saw_mode=0
        ;;
      --non-interactive) saw_non=0 ;;
      --project|--deploy-dir|-p) skip=1 ;;
      --project=*|--deploy-dir=*) ;;
    esac
  done
  [[ "$saw_non" == 0 && "$saw_secret" -eq 1 && "$saw_mode" == 0 ]]
}

dl_strip_event_selectors() {
  DL_STRIPPED_ARGS=()
  local arg
  for arg in "$@"; do
    case "$arg" in
      --events|--json) ;;
      *) DL_STRIPPED_ARGS+=("$arg") ;;
    esac
  done
}

# sh_30_tui.sh is concatenated after this entry. A tail-owned subcommand
# re-enters the built script sourced, so its adapters exist. Without the
# marker the request falls through to the strict CLI. The handoff lives here
# because later cards cannot edit this file.
dl_sh30_subcommand() {
  case "${1:-}" in
    download|watch|hub) return 0 ;;
  esac
  return 1
}

dl_sh30_handoff() {
  local dl_self="${BASH_SOURCE[0]:-}"
  if [[ -z "$dl_self" || -L "$dl_self" || ! -f "$dl_self" || ! -r "$dl_self" ]]; then
    return 1
  fi
  if ! grep -q '^# @@DL_SH30_ENTRY@@$' "$dl_self"; then
    return 1
  fi
  DL_SH30_DISPATCH=1
  export DL_SH30_DISPATCH
  exec bash -c 'dl_src="$1"; shift; source "$dl_src"' dl-sh30-entry "$dl_self" "$@"
}

# sh_40_ops.sh is concatenated after this entry. Read-only, reversible-write
# and full-disposable `test` re-enter the built script sourced so those
# adapters exist. The handoff runs before --json event dispatch so
# `test ... --json` is not treated as an events request.
dl_sh40_subcommand() {
  local mode="" seen=0 skip=0 arg
  if [[ "${1:-}" == "--non-interactive" ]]; then
    shift
  fi
  [[ "${1:-}" == "test" ]] || return 1
  shift
  for arg in "$@"; do
    if [[ "$skip" == 1 ]]; then
      mode="$arg"
      seen=1
      skip=0
      continue
    fi
    case "$arg" in
      --mode)
        skip=1
        ;;
      --mode=*)
        mode="${arg#--mode=}"
        seen=1
        ;;
    esac
  done
  if [[ "$seen" == 0 || "$mode" == "read-only" || "$mode" == "reversible-write" || "$mode" == "full-disposable" ]]; then
    return 0
  fi
  return 1
}

dl_sh40_handoff() {
  local dl_self="${BASH_SOURCE[0]:-}"
  if [[ -z "$dl_self" || -L "$dl_self" || ! -f "$dl_self" || ! -r "$dl_self" ]]; then
    return 1
  fi
  if ! grep -q '^# @@DL_SH40_ENTRY@@$' "$dl_self"; then
    return 1
  fi
  DL_SH40_DISPATCH=1
  export DL_SH40_DISPATCH
  exec bash -c 'dl_src="$1"; shift; source "$dl_src"' dl-sh40-entry "$dl_self" "$@"
}

# DL-46 offline streaming verifier. This entry must stay below the 32 MiB
# RSS bound, so it never unpacks the Python runtime and never imports
# backup_restore or app. sh_40_ops.sh is concatenated after this file and is
# not defined yet when a direct ./deploy-local.sh invocation dispatches.
dl_stream_verify() {
  local dl_self="${BASH_SOURCE[0]:-}"
  if [[ -z "$dl_self" || ! -f "$dl_self" || ! -r "$dl_self" ]]; then
    printf '%s\n' '{"error":{"code":"BACKUP_ARCHIVE_MISSING","message":"stream-verify needs the deploy-local script path"}}' >&2
    return 2
  fi
  python3 -I -B - "$dl_self" "${1:-}" <<'PY'
import hashlib, json, os, re, resource, sys
from pathlib import Path

script = Path(sys.argv[1])
archive = sys.argv[2] if len(sys.argv) > 2 else ""

def extract_backup_restore(path):
    """Stream the bundled backup_restore.py out of deploy-local.sh."""
    cat_re = re.compile(r'^  cat (>|>>) "\$root/deploy_local/py/backup_restore\.py" <<\'([A-Za-z0-9]+)\'\Z')
    chunks = []
    mode = None
    delim = None
    buf = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if delim is not None:
                if line == delim + "\n" or line.rstrip("\n") == delim:
                    chunk = "".join(buf)
                    if mode == ">":
                        chunks = [chunk]
                    else:
                        chunks.append(chunk)
                    mode = None
                    delim = None
                    buf = []
                    continue
                buf.append(line)
                continue
            match = cat_re.match(line.rstrip("\n"))
            if match:
                mode, delim = match.group(1), match.group(2)
                buf = []
    if not chunks:
        raise SystemExit(2)
    return "".join(chunks)

source = extract_backup_restore(script)
label = str(script)

def cut(text, begin, finish):
    left = text.rindex(begin)
    right = text.index(finish, left)
    return text[left:right]

prelude = """
import bisect, gc, hashlib, io, json, math, os, stat, sys, zlib
from pathlib import Path
PG_IDENTITY_FILE = "pg-physical-identity.json"
ARCHIVE_MODE = 0o600
STREAM_CHUNK = 1024 * 1024
STREAM_VERIFY_CHUNK = 64 * 1024
STREAM_MEMORY_LIMIT = 32 * 1024 * 1024
BUNDLE_KIND_BACKUP = "backup"
ARCHIVE_INTEGRITY_ONLY = "ARCHIVE_INTEGRITY_ONLY"
PG_IDENTITY_SCHEMA = "mega2.pg-physical-identity.v1"
ARCHIVE_SCHEMA = "mega2.backup-archive.v1"
ARCHIVE_ANCHOR_SCHEMA = "mega2.backup-archive-anchor.v1"
ARCHIVE_INDEX_LIMIT = 8 * 1024 * 1024
ARCHIVE_ANCHOR_LIMIT = 64 * 1024
IDENTITY_MEMBER_LIMIT = 1024 * 1024
VAULT_MARKER_MEMBER = "vault/trial-marker"
VAULT_MARKER_LIMIT = 4096
JSON_OBJECT_COST = 48
JSON_NESTING_LIMIT = 64
TAR_EXTENSION_LIMIT = 64 * 1024
ARCHIVE_INTEGRITY_UNKNOWN = "ARCHIVE_INTEGRITY_UNKNOWN"
"""
pieces = [
    prelude,
    cut(source, "class BackupError", "\ndef utc_now"),
    cut(source, "def mode_of", "\ndef ensure_private_dir"),
    cut(source, "def archive_anchor_path", "\ndef write_archive"),
    cut(source, "def bundle_kind_of", "\ndef delete_partial_archive"),
    cut(source, "PG_IDENTITY_DATABASE_FIELDS = (", "\ndef collect_pg_physical_identity"),
    cut(source, "# DL46_VERIFY_BEGIN\n", "# DL46_STREAM_CORE_END\n"),
]
namespace = {"__name__": "dl46_stream_verify"}
exec(compile("\n".join(pieces), label, "exec"), namespace)
del source, pieces
import gc
gc.collect()
code = "OK"
record = None
try:
    record = namespace["verify_archive"](archive)
    namespace["assert_bundle_kind"](record)
except namespace["BackupError"] as exc:
    code = exc.code
raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
rss = int(raw) if sys.platform == "darwin" else int(raw) * 1024
print(json.dumps({
    "code": code,
    "rss": rss,
    "platform": sys.platform,
    "ok": bool(record and record.get("ok")),
    "peak": None if record is None else record.get("peak_buffer"),
    "sha256": None if record is None else record.get("sha256"),
    "member_count": None if record is None else record.get("member_count"),
    "members": None if record is None else record.get("member_count"),
}, sort_keys=True))
raise SystemExit(0)
PY
}

# `update --check --dry-run` and `migrate ... --dry-run` are lifecycle checks,
# not deploy previews. A leading --non-interactive does not change that.
dl_lifecycle_head() {
  local first="${1:-}"
  if [[ "$first" == "--non-interactive" ]]; then
    first="${2:-}"
  fi
  printf '%s\n' "$first"
}

dl_update_invocation() {
  [[ "$(dl_lifecycle_head "$@")" == "update" ]]
}

dl_migrate_invocation() {
  [[ "$(dl_lifecycle_head "$@")" == "migrate" ]]
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]:-}" == "$0" ]]; then
  unset DL_SH30_DISPATCH || true
  unset DL_SH40_DISPATCH || true
  dl_prepare_migrate_export_args "$@"
  set -- "${DL_PREPARED_ARGS[@]+"${DL_PREPARED_ARGS[@]}"}"
  if [[ "${1:-}" == "--stream-verify" ]]; then
    if ! command -v python3 >/dev/null 2>&1; then
      printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to validate or dispatch CLI arguments."}}\n' >&2
      exit 2
    fi
    dl_cli_rc=0
    dl_stream_verify "${2:-}" || dl_cli_rc=$?
    exit "$dl_cli_rc"
  fi
  if dl_sh30_subcommand "$@" && dl_sh30_handoff "$@"; then
    exit 0
  fi
  if dl_sh40_subcommand "$@"; then
    dl45_lifecycle_dry_containment "${@:2}" || exit $?
    if dl_sh40_handoff "$@"; then
      exit 0
    fi
  fi
  if dl_prepare_wizard_skip_post_test "$@"; then
    if [[ ${#DL_WIZARD_ARGS[@]} -gt 0 ]]; then
      set -- "${DL_WIZARD_ARGS[@]}"
    else
      set --
    fi
  fi
  if dl_has_print_config "$@"; then
    dl_strip_event_selectors "$@"
    set -- "${DL_STRIPPED_ARGS[@]}"
  elif [[ "${1:-}" != "test" && "${1:-}" != "status" ]] && { dl_events_cli_requested "$@" || dl_fault_preflight_requested "$@"; }; then
    if ! command -v python3 >/dev/null 2>&1; then
      printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to validate or dispatch CLI arguments."}}\n' >&2
      exit 2
    fi
    reset_runtime_state
    dl_cli_rc=0
    dl_run_events_cli "$@" || dl_cli_rc=$?
    if dl_events_cli_requested "$@" || [[ "$dl_cli_rc" != 0 ]]; then
      exit "$dl_cli_rc"
    fi
  fi
  case "${1:-}" in
    platform|platform-preflight)
      if ! command -v python3 >/dev/null 2>&1; then
        printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to validate or dispatch CLI arguments."}}\n' >&2
        exit 2
      fi
      reset_runtime_state
      dl_cli_rc=0
      run_py "$@" || dl_cli_rc=$?
      exit "$dl_cli_rc"
      ;;
  esac
  if ! dl_cli_handled_by_wizard "$@"; then
    if ! command -v python3 >/dev/null 2>&1; then
      printf '{"error": {"code": "MISSING_PREREQUISITE", "message": "python3 is required to validate or dispatch CLI arguments."}}\n' >&2
      exit 2
    fi
    reset_runtime_state
    dl44_oci_size_precheck "$@" || exit $?
    if dl45_has_dry_run "$@" && ! dl_update_invocation "$@" && ! dl_migrate_invocation "$@"; then
      dl45_run_dry "$@"
      exit $?
    fi
    if dl_update_invocation "$@" || dl_migrate_invocation "$@"; then
      dl45_lifecycle_dry_containment "$@" || exit $?
    fi
    if dl45_may_be_dry_run "$@" && ! dl_update_invocation "$@" && ! dl_migrate_invocation "$@"; then
      dl45_prepare_indirect_dry_run "$@" || exit $?
    fi
    dl_cli_rc=0
    run_py cli "$@" || dl_cli_rc=$?
    exit "$dl_cli_rc"
  elif [[ $# -eq 1 ]]; then
    dl_cli_normalize_legacy_arg "$1"
    set -- "$DL_NORMALIZED_ARG"
  fi
fi
