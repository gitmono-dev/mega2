#!/usr/bin/env bash
# Interactive local-only installer for the mega2 and MegaUI compose stacks.
# Bash 3.2 compatible (macOS /bin/bash). Supports downloading official Compose files
# on demand (including `curl -fsSL ... | bash`) or using a local Compose file.
set -euo pipefail

PY_CODE=$(cat <<'PY'
import json
import os
import re
import subprocess
import sys

DEFAULT_IMAGES = {
    "mega2": "genedna/mega2:latest",
    "megaui": "genedna/megaui:latest",
    "megaui-db-init": "genedna/megaui-db-init:latest",
    "megaui-collab": "genedna/megaui-collab:latest",
}
IMAGE_SERVICE = {
    "mega2": "mega2",
    "megaui": "website-next",
    "megaui-db-init": "website-db-init",
    "megaui-collab": "megaui-collab",
}
SERVICE_ORDER = (
    "mega2",
    "website-db-init",
    "megaui-collab",
    "website-next",
    "postgres",
    "redis",
    "rustfs",
)
ROLE_SERVICE = {
    "mega2": "mega2",
    "web": "website-next",
    "collab": "megaui-collab",
    "postgres": "postgres",
    "redis": "redis",
    "rustfs": "rustfs",
}
LOOPBACK_KEYS = {
    "mega2": (("mega2", "MEGA2_PUBLIC_BASE_URL"),),
    "web": (
        ("website-next", "APP_BASE_URL"),
        ("website-next", "BETTER_AUTH_URL"),
        ("website-next", "BETTER_AUTH_TRUSTED_ORIGINS"),
        ("mega2", "MEGA_OAUTH__WEBSITE_API_BASE_URL"),
    ),
    "collab": (
        ("website-next", "NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL"),
        ("website-next", "MEGA_COLLAB_INTERNAL_URL"),
    ),
    "postgres": (
        ("mega2", "MEGA_DATABASE__DB_URL"),
        ("website-next", "DATABASE_URL"),
        ("website-db-init", "DATABASE_URL"),
        ("website-db-init", "DATABASE_ADMIN_URL"),
    ),
    "redis": (("mega2", "MEGA_REDIS__URL"),),
    "rustfs": (
        ("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
        ("website-next", "S3_ENDPOINT"),
        ("website-next", "S3_PUBLIC_URL"),
    ),
}
ADMIN_RESERVED = 'User::"__anonymous__"'
EMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
TAG_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
DIGEST_RE = re.compile(r"[A-Fa-f0-9]{64}")


def die(message):
    print(message, file=sys.stderr)
    return 1


def yq(value):
    text = str(value)
    text = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return '"' + text + '"'


def env_of(service):
    raw = service.get("environment") or {}
    if isinstance(raw, list):
        parsed = {}
        for item in raw:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                parsed[key] = value
        return parsed
    if isinstance(raw, dict):
        return {str(key): str(value) for key, value in raw.items()}
    return {}


def first_published(service):
    ports = service.get("ports") or []
    if not ports:
        return None
    published = ports[0].get("published")
    if published is None or str(published) == "":
        return None
    return str(published)


def command_listen_port(service):
    command = service.get("command")
    if not isinstance(command, list):
        return None
    for index, item in enumerate(command):
        if item == "-p" and index + 1 < len(command):
            return str(command[index + 1])
    return None


def role_ports(config, platform, mode):
    services = config.get("services") or {}
    found = {}
    mega2 = services.get("mega2") or {}
    published = first_published(mega2)
    if published:
        found["mega2"] = published
    else:
        found["mega2"] = command_listen_port(mega2) or "9000"
    if mode == "megaui":
        web = services.get("website-next") or {}
        published = first_published(web)
        if published:
            found["web"] = published
        else:
            found["web"] = str(env_of(web).get("PORT") or "7001")
        collab = services.get("megaui-collab") or {}
        published = first_published(collab)
        if published:
            found["collab"] = published
        else:
            found["collab"] = str(env_of(collab).get("MEGA_COLLAB_PORT") or "7002")
    if platform == "linux":
        for name, default in (("postgres", "15433"), ("redis", "16380"), ("rustfs", "29000")):
            service = services.get(name) or {}
            found[name] = first_published(service) or default
    return found


def replace_loopback(value, old, new):
    pattern = re.compile(r"(127\.0\.0\.1|localhost):" + re.escape(str(old)) + r"(?![0-9])")
    return pattern.sub(lambda match: match.group(1) + ":" + str(new), str(value))


class ServiceOverride(object):
    def __init__(self):
        self.image = None
        self.env = []
        self.command = None
        self.health_test = None
        self.ports = None

    def empty(self):
        return not (self.image or self.env or self.command or self.health_test or self.ports)

    def setenv(self, key, value):
        self.env = [item for item in self.env if item[0] != key]
        self.env.append((key, str(value)))


def normalize_image(repo, value):
    if repo not in DEFAULT_IMAGES:
        return die("未知镜像仓库：" + repo)
    text = value.strip()
    if text == "" or text == "latest":
        print(DEFAULT_IMAGES[repo])
        return 0
    if re.search(r"\s", text):
        return die("镜像引用不能包含空白。")
    if text.startswith("sha256:"):
        digest = text[len("sha256:") :]
        if not DIGEST_RE.fullmatch(digest):
            return die("sha256 摘要必须是 64 位十六进制。")
        print("genedna/" + repo + "@sha256:" + digest.lower())
        return 0
    if "/" in text:
        if text.startswith("/") or "//" in text:
            return die("镜像引用无效。")
        print(text)
        return 0
    if "@" in text or not TAG_RE.fullmatch(text):
        return die("标签只能包含字母、数字、下划线、点和连字符。")
    print("genedna/" + repo + ":" + text)
    return 0


def normalize_admins(raw):
    text = raw.strip()
    if text == "":
        print("mega2")
        return 0
    items = []
    seen = set()
    for part in text.split(","):
        item = part.strip()
        if item == "":
            return die("管理员名单含有空项。")
        if '"' in item or "\n" in item or "\r" in item:
            return die("管理员用户名不能包含双引号。")
        if any(ord(ch) < 32 for ch in item):
            return die("管理员用户名含有控制字符。")
        if item == ADMIN_RESERVED or item == "__anonymous__":
            return die("不能使用保留主体 __anonymous__。")
        if item in seen:
            return die("管理员名单有重复：" + item)
        seen.add(item)
        items.append(item)
    print(",".join(items))
    return 0


def normalize_emails(raw):
    text = raw.strip()
    if text == "":
        print("")
        return 0
    items = []
    seen = set()
    for part in text.split(","):
        item = part.strip().lower()
        if item == "":
            return die("邮箱名单含有空项。")
        if len(item) > 320 or EMAIL_RE.fullmatch(item) is None:
            return die("邮箱名单无效。每一项都要是不超过 320 个字符的 ASCII 邮箱。")
        if item in seen:
            return die("邮箱名单有重复。")
        seen.add(item)
        items.append(item)
    print(",".join(items))
    return 0


def cmd_parse_config(path):
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
    print(config.get("name") or "")
    print(",".join(sorted((config.get("services") or {}).keys())))
    return 0


def cmd_extract_ports(path, platform, mode):
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
    found = role_ports(config, platform, mode)
    for role in ("mega2", "web", "collab", "postgres", "redis", "rustfs"):
        if role in found:
            print(role + " " + found[role])
    return 0


def cmd_running_ports(project):
    try:
        raw = subprocess.check_output(
            ["docker", "ps", "-q", "--filter", "label=com.docker.compose.project=" + project],
            stderr=subprocess.STDOUT,
        )
    except subprocess.CalledProcessError as exc:
        sys.stderr.buffer.write(exc.output or b"docker ps failed\n")
        return 1
    for cid in raw.decode().splitlines():
        if not cid.strip():
            continue
        try:
            inspected = subprocess.check_output(["docker", "inspect", cid], stderr=subprocess.STDOUT)
        except subprocess.CalledProcessError:
            print("docker inspect failed", file=sys.stderr)
            return 1
        info = json.loads(inspected)[0]
        state = info.get("State") or {}
        if not state.get("Running"):
            continue
        pid = state.get("Pid") or 0
        if pid:
            print("pid " + str(pid))
        seen = set()
        bindings = (info.get("HostConfig") or {}).get("PortBindings") or {}
        namespaces = ((info.get("NetworkSettings") or {}).get("Ports")) or {}
        groups = list(bindings.values()) + list(namespaces.values())
        for entries in groups:
            for item in entries or []:
                host_port = str((item or {}).get("HostPort") or "")
                if host_port and host_port not in seen:
                    seen.add(host_port)
                    print("port " + host_port)
    return 0


def listen_updates(bucket, service, role, old, new):
    if (service.get("network_mode") or "") != "host" or str(old) == str(new):
        return
    command = service.get("command")
    if isinstance(command, list):
        updated = [str(item) for item in command]
        changed = False
        for index, item in enumerate(updated):
            if item == "-p" and index + 1 < len(updated) and updated[index + 1] == str(old):
                updated[index + 1] = str(new)
                changed = True
        if changed:
            bucket.command = updated
    test = (service.get("healthcheck") or {}).get("test")
    if isinstance(test, list):
        replaced = [replace_loopback(item, old, new) for item in test]
        original = [str(item) for item in test]
        if replaced != original:
            bucket.health_test = replaced
    elif isinstance(test, str):
        replaced = replace_loopback(test, old, new)
        if replaced != test:
            bucket.health_test = [replaced]
    current = env_of(service)
    if role == "web" and str(current.get("PORT", "")) == str(old):
        bucket.setenv("PORT", new)
    if role == "collab" and str(current.get("MEGA_COLLAB_PORT", "")) == str(old):
        bucket.setenv("MEGA_COLLAB_PORT", new)


def publish_updates(bucket, service, old, new):
    ports = service.get("ports") or []
    if not ports or str(old) == str(new):
        return
    rendered = []
    changed = False
    for entry in ports:
        published = str(entry.get("published"))
        target = entry.get("target")
        host_ip = entry.get("host_ip") or "127.0.0.1"
        used = str(new) if published == str(old) else published
        if used != published:
            changed = True
        rendered.append(host_ip + ":" + used + ":" + str(target))
    if changed:
        bucket.ports = rendered


def emit(buckets):
    lines = [
        "# Generated by deploy-local.sh. Local only; stored under secrets/.",
        "services:",
    ]
    wrote = False
    for name in SERVICE_ORDER:
        bucket = buckets.get(name)
        if bucket is None or bucket.empty():
            continue
        wrote = True
        lines.append("  " + name + ":")
        if bucket.image:
            lines.append("    image: " + yq(bucket.image))
            lines.append("    pull_policy: always")
        if bucket.environment_block():
            lines.append("    environment:")
            for key, value in bucket.env:
                lines.append("      " + key + ": " + yq(value))
        if bucket.command is not None:
            lines.append("    command: [" + ", ".join(yq(item) for item in bucket.command) + "]")
        if bucket.health_test is not None:
            lines.append("    healthcheck:")
            lines.append("      test: [" + ", ".join(yq(item) for item in bucket.health_test) + "]")
        if bucket.ports is not None:
            lines.append("    ports: !override")
            for item in bucket.ports:
                lines.append("      - " + yq(item))
    if not wrote:
        return ""
    return "\n".join(lines) + "\n"


def environment_block(self):
    return bool(self.env)


ServiceOverride.environment_block = environment_block


def spec_value(name):
    return os.environ.get(name, "")


def cmd_build_override(config_path, dest):
    with open(config_path, encoding="utf-8") as handle:
        config = json.load(handle)
    platform = spec_value("DL_PLATFORM")
    mode = spec_value("DL_MODE")
    if platform not in ("macos", "linux") or mode not in ("megaui", "storage"):
        return die("覆盖文件缺少平台或模式。")
    services = config.get("services") or {}
    buckets = {}

    def bucket(name):
        if name not in services and name not in (
            "mega2",
            "website-next",
            "website-db-init",
            "megaui-collab",
            "postgres",
            "redis",
            "rustfs",
        ):
            return ServiceOverride()
        if name not in buckets:
            buckets[name] = ServiceOverride()
        return buckets[name]

    for repo, service_name in IMAGE_SERVICE.items():
        if mode != "megaui" and repo != "mega2":
            continue
        if service_name not in services:
            continue
        env_name = {
            "mega2": "DL_IMAGE_MEGA2",
            "megaui": "DL_IMAGE_WEB",
            "megaui-db-init": "DL_IMAGE_DBINIT",
            "megaui-collab": "DL_IMAGE_COLLAB",
        }[repo]
        image = spec_value(env_name).strip()
        if image and image != DEFAULT_IMAGES[repo]:
            chosen = bucket(service_name)
            chosen.image = image

    if mode == "storage":
        admin = spec_value("DL_ADMIN").strip()
        if admin and admin != "mega2":
            bucket("mega2").setenv("MEGA_MONOREPO__ADMIN", admin)

    if mode == "megaui" and "website-next" in services:
        web = bucket("website-next")
        site_name = spec_value("DL_SITE_NAME").strip()
        if site_name and site_name != "Mega":
            web.setenv("MEGA_SITE_NAME", site_name)
            web.setenv("MEGA_WORKSPACE_NAME", site_name)
        if spec_value("DL_GOOGLE_ID"):
            web.setenv("GOOGLE_CLIENT_ID", spec_value("DL_GOOGLE_ID"))
            web.setenv("GOOGLE_CLIENT_SECRET", spec_value("DL_GOOGLE_SECRET"))
        if spec_value("DL_GITHUB_ID"):
            web.setenv("GITHUB_CLIENT_ID", spec_value("DL_GITHUB_ID"))
            web.setenv("GITHUB_CLIENT_SECRET", spec_value("DL_GITHUB_SECRET"))
        provider = spec_value("DL_EMAIL_PROVIDER")
        if provider == "smtp":
            web.setenv("EMAIL_PROVIDER", "smtp")
            web.setenv("EMAIL_DEFAULT_FROM", spec_value("DL_EMAIL_FROM"))
            web.setenv("SMTP_HOST", spec_value("DL_SMTP_HOST"))
            web.setenv("SMTP_PORT", spec_value("DL_SMTP_PORT"))
            if spec_value("DL_SMTP_USER"):
                web.setenv("SMTP_USER", spec_value("DL_SMTP_USER"))
                web.setenv("SMTP_PASS", spec_value("DL_SMTP_PASS"))
        elif provider == "resend":
            web.setenv("EMAIL_PROVIDER", "resend")
            web.setenv("EMAIL_DEFAULT_FROM", spec_value("DL_EMAIL_FROM"))
            web.setenv("RESEND_API_KEY", spec_value("DL_RESEND_KEY"))
        if spec_value("DL_ADMIN_EMAILS"):
            web.setenv("MEGAUI_SYSTEM_ADMIN_EMAILS", spec_value("DL_ADMIN_EMAILS"))
        if spec_value("DL_AI_BASE"):
            web.setenv("AI_BASE_URL", spec_value("DL_AI_BASE"))
            web.setenv("AI_API_KEY", spec_value("DL_AI_KEY"))
            web.setenv("AI_MODEL", spec_value("DL_AI_MODEL"))

    originals = role_ports(config, platform, mode)
    chosen_ports = {
        "mega2": spec_value("DL_PORT_MEGA2"),
        "web": spec_value("DL_PORT_WEB"),
        "collab": spec_value("DL_PORT_COLLAB"),
        "postgres": spec_value("DL_PORT_POSTGRES"),
        "redis": spec_value("DL_PORT_REDIS"),
        "rustfs": spec_value("DL_PORT_RUSTFS"),
    }
    for role, old in originals.items():
        new = chosen_ports.get(role, "")
        if not new or new == old:
            continue
        owner_name = ROLE_SERVICE[role]
        owner = services.get(owner_name)
        if owner is not None:
            target = bucket(owner_name)
            listen_updates(target, owner, role, old, new)
            publish_updates(target, owner, old, new)
        for service_name, key in LOOPBACK_KEYS[role]:
            service = services.get(service_name)
            if service is None:
                continue
            current = env_of(service).get(key)
            if current is None:
                continue
            updated = replace_loopback(current, old, new)
            if updated != current:
                bucket(service_name).setenv(key, updated)

    body = emit(buckets)
    if body == "":
        print("unchanged")
        return 0
    parent = os.path.dirname(dest)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.chmod(dest, 0o600)
    print("changed")
    return 0


def main(argv):
    if not argv:
        return die("缺少子命令")
    command = argv[0]
    if command == "normalize-image" and len(argv) == 3:
        return normalize_image(argv[1], argv[2])
    if command == "normalize-admins" and len(argv) == 2:
        return normalize_admins(argv[1])
    if command == "normalize-emails" and len(argv) == 2:
        return normalize_emails(argv[1])
    if command == "parse-config" and len(argv) == 2:
        return cmd_parse_config(argv[1])
    if command == "extract-ports" and len(argv) == 4:
        return cmd_extract_ports(argv[1], argv[2], argv[3])
    if command == "running-ports" and len(argv) == 2:
        return cmd_running_ports(argv[1])
    if command == "build-override" and len(argv) == 3:
        return cmd_build_override(argv[1], argv[2])
    return die("未知子命令")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
PY
)

usage() {
  cat <<'EOF'
用法：
  ./deploy-local.sh                      交互选择模式，自动按系统从网络下载对应 Compose 文件
  ./deploy-local.sh megaui|storage-only  按当前系统从网络下载指定模式的官方 Compose 文件
  ./deploy-local.sh <compose.yml|URL>    使用本地 Compose 文件，或从指定 http(s):// URL 下载
  ./deploy-local.sh --self-test          运行内置自测
  ./deploy-local.sh -h                   显示帮助

说明：
  - 支持直接通过管道执行：curl -fsSL https://raw.githubusercontent.com/gitmono-dev/mega2/main/deploy-local.sh | bash
  - 从网络下载的 Compose 文件保存到 $HOME/.mega2/<compose>.yml，覆盖文件保存到 $HOME/.mega2/secrets/deploy-local.compose.yml。
  - 可选环境变量：
      MEGA2_COMPOSE_REF       官方仓库分支或标签（默认 main）
      MEGA2_COMPOSE_BASE_URL  自定义下载基地址（默认 https://raw.githubusercontent.com/gitmono-dev/mega2/<ref>）
      MEGA2_DEPLOY_DIR        自定义配置保存目录（默认 $HOME/.mega2）
  - macOS 安装带 .orb.local 的 OrbStack 栈，Linux 安装带 network_mode: host 的栈。
  - 脚本只在本机安装：拉取镜像、不编译源码、不申请 TLS 证书。
EOF
}

die() {
  echo "错误：$1" >&2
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
  echo "$1"
  exit 0
}

cleanup_tmp() {
  if [[ -n "${TEST_SRV_PID:-}" ]]; then
    kill "$TEST_SRV_PID" 2>/dev/null || true
    wait "$TEST_SRV_PID" 2>/dev/null || true
    TEST_SRV_PID=""
  fi
  if [[ -n "${TMP_DIR:-}" && -d "${TMP_DIR}" ]]; then
    rm -rf "$TMP_DIR"
  fi
}

make_tmp() {
  TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/deploy-local.XXXXXX")
  chmod 700 "$TMP_DIR"
}

run_py() {
  python3 -c "$PY_CODE" "$@"
}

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
  awk '
    /^services:[[:space:]]*$/ { ins = 1; next }
    ins && /^[^[:space:]#]/ { ins = 0 }
    ins && /^  [A-Za-z0-9_-]+:[[:space:]]*$/ {
      name = $1
      sub(/:$/, "", name)
      print name
    }
  ' "$1" | LC_ALL=C sort | paste -sd, -
}

mode_of_csv() {
  case "$1" in
    "mega2,megaui-collab,postgres,redis,rustfs,rustfs-init,website-db-init,website-next")
      MODE=megaui
      ;;
    "mega2,postgres,redis,rustfs,rustfs-init")
      MODE=storage
      ;;
    *)
      MODE=invalid
      ;;
  esac
}

source_name_of_file() {
  local line value
  line=$(strip_comments "$1" | awk '/^name:/ { print; exit }')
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

prompt_line() {
  printf '%s：' "$1" >/dev/tty
  IFS= read -r PROMPT_REPLY </dev/tty || die "无法读取输入"
  PROMPT_REPLY=${PROMPT_REPLY%$'\r'}
}

prompt_default() {
  local reply
  printf '%s [%s]：' "$1" "$2" >/dev/tty
  IFS= read -r reply </dev/tty || die "无法读取输入"
  reply=${reply%$'\r'}
  reply=$(trim "$reply")
  if [[ -z "$reply" ]]; then
    PROMPT_REPLY=$2
  else
    PROMPT_REPLY=$reply
  fi
}

prompt_secret() {
  printf '%s：' "$1" >/dev/tty
  IFS= read -rs PROMPT_REPLY </dev/tty || die "无法读取输入"
  printf '\n' >/dev/tty
  PROMPT_REPLY=${PROMPT_REPLY%$'\r'}
}

ask_yes() {
  local reply
  printf '%s [y/N]：' "$1" >/dev/tty
  IFS= read -r reply </dev/tty || die "无法读取输入"
  reply=${reply%$'\r'}
  reply=$(trim "$reply")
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
    echo "镜像引用无效：${IMAGE_ERROR}" >/dev/tty
  done
}

ask_megaui_images() {
  while true; do
    echo "MegaUI 的网页、数据库初始化和协作镜像使用同一个发布标签。" >/dev/tty
    echo "直接回车：三个都是 latest。输入一个标签则三个共用。输入 separate 或 分别 可以各自填写。" >/dev/tty
    prompt_line "MegaUI 标签"
    if classify_shared_choice "$PROMPT_REPLY"; then
      case "$SHARED_KIND" in
        default)
          IMAGE_WEB="genedna/megaui:latest"
          IMAGE_DBINIT="genedna/megaui-db-init:latest"
          IMAGE_COLLAB="genedna/megaui-collab:latest"
          return
          ;;
        tag)
          normalize_image megaui "$SHARED_TAG" || die "标签未能转换成网页镜像"
          IMAGE_WEB=$NORMALIZED_IMAGE
          normalize_image megaui-db-init "$SHARED_TAG" || die "标签未能转换成数据库初始化镜像"
          IMAGE_DBINIT=$NORMALIZED_IMAGE
          normalize_image megaui-collab "$SHARED_TAG" || die "标签未能转换成协作镜像"
          IMAGE_COLLAB=$NORMALIZED_IMAGE
          return
          ;;
        separate)
          ask_image_into IMAGE_WEB megaui "网页镜像" "genedna/megaui:latest"
          ask_image_into IMAGE_DBINIT megaui-db-init "数据库初始化镜像" "genedna/megaui-db-init:latest"
          ask_image_into IMAGE_COLLAB megaui-collab "协作镜像" "genedna/megaui-collab:latest"
          return
          ;;
      esac
    fi
    echo "共用标签不能包含 /、@ 或空格。请输入标签，或输入 分别。" >/dev/tty
  done
}

ask_pair() {
  local id_var="$1" secret_var="$2" label="$3" id secret
  printf -v "$id_var" '%s' ""
  printf -v "$secret_var" '%s' ""
  if ! ask_yes "启用 ${label} 登录？"; then
    return
  fi
  while true; do
    prompt_line "${label} client id"
    id=$(trim "$PROMPT_REPLY")
    if [[ -n "$id" ]]; then
      break
    fi
    echo "client id 不能为空。" >/dev/tty
  done
  while true; do
    prompt_secret "${label} client secret"
    secret=$PROMPT_REPLY
    if [[ -n "$secret" ]]; then
      break
    fi
    echo "client secret 不能为空。" >/dev/tty
  done
  printf -v "$id_var" '%s' "$id"
  printf -v "$secret_var" '%s' "$secret"
}

ask_email() {
  SMTP_HOST=""
  SMTP_PORT=""
  SMTP_USER=""
  SMTP_PASS=""
  RESEND_KEY=""
  while true; do
    prompt_default "邮件方式 test、smtp 或 resend" "test"
    case "$PROMPT_REPLY" in
      test|smtp|resend)
        EMAIL_PROVIDER=$PROMPT_REPLY
        break
        ;;
      *)
        echo "请输入 test、smtp 或 resend。" >/dev/tty
        ;;
    esac
  done
  if [[ "$EMAIL_PROVIDER" == test ]]; then
    EMAIL_FROM="noreply@mega2-local.test"
    return
  fi
  if [[ "$EMAIL_PROVIDER" == smtp ]]; then
    while true; do
      prompt_line "SMTP 主机"
      SMTP_HOST=$(trim "$PROMPT_REPLY")
      if [[ -n "$SMTP_HOST" ]]; then
        break
      fi
      echo "SMTP 主机不能为空。" >/dev/tty
    done
    while true; do
      prompt_default "SMTP 端口" "587"
      if valid_port "$PROMPT_REPLY" 1 65535; then
        SMTP_PORT=$PROMPT_REPLY
        break
      fi
      echo "端口需要是 1–65535 的整数。" >/dev/tty
    done
    prompt_default "发件人" "noreply@mega2-local.test"
    EMAIL_FROM=$PROMPT_REPLY
    prompt_line "SMTP 用户（直接回车表示不使用认证）"
    SMTP_USER=$(trim "$PROMPT_REPLY")
    if [[ -n "$SMTP_USER" ]]; then
      while true; do
        prompt_secret "SMTP 密码"
        SMTP_PASS=$PROMPT_REPLY
        if [[ -n "$SMTP_PASS" ]]; then
          break
        fi
        echo "已经填写了用户，密码不能为空。" >/dev/tty
      done
    fi
    return
  fi
  while true; do
    prompt_secret "Resend API key"
    RESEND_KEY=$PROMPT_REPLY
    if [[ -n "$RESEND_KEY" ]]; then
      break
    fi
    echo "API key 不能为空。" >/dev/tty
  done
  prompt_default "发件人" "noreply@mega2-local.test"
  EMAIL_FROM=$PROMPT_REPLY
}

ask_site_name() {
  local value
  while true; do
    prompt_default "项目名称（显示在 MegaUI 界面与浏览器标题栏）" "Mega"
    value=$(trim "$PROMPT_REPLY")
    if [[ -z "$value" ]]; then
      SITE_NAME="Mega"
      return
    fi
    if [[ ${#value} -gt 80 ]]; then
      echo "项目名称不能超过 80 个字符。" >/dev/tty
      continue
    fi
    SITE_NAME=$value
    return
  done
}

ask_admin_emails() {
  while true; do
    prompt_line "系统管理员邮箱，逗号分隔（使用此邮箱注册/登录将自动设为管理员，无需邮件激活；直接回车跳过）"
    if normalize_emails "$PROMPT_REPLY"; then
      ADMIN_EMAILS=$EMAIL_LIST
      return
    fi
    echo "邮箱名单无效：${EMAIL_ERROR}" >/dev/tty
  done
}

ask_ai() {
  AI_BASE=""
  AI_KEY=""
  AI_MODEL=""
  if ! ask_yes "配置 AI（OpenAI 兼容接口）？"; then
    return
  fi
  while true; do
    prompt_line "AI base URL（http 或 https）"
    AI_BASE=$(trim "$PROMPT_REPLY")
    if valid_http_url "$AI_BASE"; then
      break
    fi
    echo "地址需要以 http:// 或 https:// 开头。" >/dev/tty
  done
  while true; do
    prompt_secret "AI API key"
    AI_KEY=$PROMPT_REPLY
    if [[ -n "$AI_KEY" ]]; then
      break
    fi
    echo "API key 不能为空。" >/dev/tty
  done
  while true; do
    prompt_line "模型名"
    AI_MODEL=$(trim "$PROMPT_REPLY")
    if [[ -n "$AI_MODEL" ]]; then
      break
    fi
    echo "模型名不能为空。" >/dev/tty
  done
}

confirm_wipe() {
  echo "清空会删掉这个项目的数据库、对象存储和 mega2 仓库数据。" >/dev/tty
  prompt_line "输入 wipe 确认清空"
  [[ "$(trim "$PROMPT_REPLY")" == wipe ]]
}

ask_existing_containers() {
  local ids reply
  RECREATE=0
  ids=$(docker ps -aq --filter "label=com.docker.compose.project=${PROJECT}")
  if [[ -z "$ids" ]]; then
    return
  fi
  echo "项目 ${PROJECT} 已经有容器。" >/dev/tty
  echo "输入 recreate 或 重新创建 会继续，并在最后确认后重建容器。直接回车、exit 或 退出 会马上结束，不写文件，也不改容器。" >/dev/tty
  while true; do
    prompt_line "已有容器"
    reply=$(trim "$PROMPT_REPLY")
    case "$reply" in
      recreate|重新创建)
        RECREATE=1
        return
        ;;
      ""|exit|退出)
        quit_clean "已退出。未写入文件，也未改动容器。"
        ;;
      *)
        echo "请输入 recreate、重新创建，或直接回车退出。" >/dev/tty
        ;;
    esac
  done
}

ask_volumes() {
  local found=0 volume names="" labeled
  VOLUME_ACTION=create
  for volume in mega2-postgres mega2-redis mega2-rustfs mega2-data; do
    if docker volume inspect "${PROJECT}_${volume}" >/dev/null 2>&1; then
      found=1
      names="${names} ${PROJECT}_${volume}"
    fi
  done
  if [[ "$found" -eq 0 ]]; then
    labeled=$(docker volume ls -q --filter "label=com.docker.compose.project=${PROJECT}")
    if [[ -n "$labeled" ]]; then
      found=1
      names=$labeled
    fi
  fi
  if [[ "$found" -eq 0 ]]; then
    return
  fi
  echo "已有数据卷：${names# }" >/dev/tty
  while true; do
    echo "输入 keep 保留数据。输入 wipe 清空；清空还要再输入一次 wipe。" >/dev/tty
    prompt_line "数据卷"
    case "$(trim "$PROMPT_REPLY")" in
      keep)
        VOLUME_ACTION=keep
        return
        ;;
      wipe)
        if confirm_wipe; then
          VOLUME_ACTION=wipe
          return
        fi
        echo "未确认清空。" >/dev/tty
        ;;
      *)
        echo "请输入 keep 或 wipe。" >/dev/tty
        ;;
    esac
  done
}

ask_cedar_admins() {
  local reply
  while true; do
    if [[ "$VOLUME_ACTION" == keep ]]; then
      echo "保留数据卷时，不会改写已经初始化的 /.mega_cedar.json 和 .cedar/policies.cedar。" >/dev/tty
      echo "直接回车使用默认用户 mega2。要换成别的用户，请输入 wipe，回到清空确认。" >/dev/tty
    else
      echo "这份用户名名单会在数据卷为空的第一次初始化时写入 Cedar。直接回车使用 mega2。" >/dev/tty
    fi
    prompt_line "Cedar 写入管理员，逗号分隔"
    reply=$(trim "$PROMPT_REPLY")
    if [[ "$VOLUME_ACTION" == keep && "$reply" == wipe ]]; then
      if confirm_wipe; then
        VOLUME_ACTION=wipe
        echo "将清空数据卷。请重新填写管理员名单。" >/dev/tty
      else
        echo "未清空。保留现有数据卷。" >/dev/tty
      fi
      continue
    fi
    if [[ -z "$reply" ]]; then
      reply=mega2
    fi
    if ! normalize_admins "$reply"; then
      echo "名单无效：${ADMIN_ERROR}" >/dev/tty
      continue
    fi
    if [[ "$VOLUME_ACTION" == keep && "$ADMIN_LIST" != "mega2" ]]; then
      echo "保留数据卷时不能更换管理员。输入 wipe 可改为清空后重做，或直接回车继续使用 mega2。" >/dev/tty
      continue
    fi
    return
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
  local port="$1" line pid="" name=""
  LISTENER_INFO=""
  if command -v lsof >/dev/null 2>&1; then
    while IFS= read -r line; do
      case "$line" in
        p*) pid=${line#p} ;;
        c*)
          name=${line#c}
          LISTENER_INFO="${LISTENER_INFO}${pid} ${name}"$'\n'
          ;;
      esac
    done < <(lsof -nP -iTCP:"$port" -sTCP:LISTEN -Fpc 2>/dev/null || true)
    return
  fi
  if command -v ss >/dev/null 2>&1; then
    while IFS= read -r line; do
      [[ -z "$line" ]] && continue
      pid=$(sed -n 's/.*pid=\([0-9][0-9]*\).*/\1/p' <<< "$line")
      name=$(sed -n 's/.*users:(("\([^"]*\)".*/\1/p' <<< "$line")
      if [[ -z "$pid" ]]; then
        pid=0
        name=${name:-未知进程}
      fi
      LISTENER_INFO="${LISTENER_INFO}${pid} ${name}"$'\n'
    done < <(ss -H -ltnp "sport = :${port}" 2>/dev/null || true)
    return
  fi
  die "无法检查端口占用：需要 lsof 或 ss。"
}

port_is_available() {
  local port="$1" pid name blockers=""
  PORT_BLOCKER=""
  case "$OUR_PORTS" in
    *" ${port} "*) return 0 ;;
  esac
  collect_listeners "$port"
  if [[ -z "$LISTENER_INFO" ]]; then
    return 0
  fi
  while IFS= read -r pid name; do
    [[ -z "${pid:-}" ]] && continue
    if [[ "$pid" != 0 ]] && pid_is_ours "$pid"; then
      continue
    fi
    blockers="${blockers}${name:-进程 ${pid}} "
  done <<< "$LISTENER_INFO"
  if [[ -z "$blockers" ]]; then
    return 0
  fi
  PORT_BLOCKER=$(trim "$blockers")
  return 1
}

port_taken() {
  case "$TAKEN_PORTS" in
    *" $1 "*) return 0 ;;
    *) return 1 ;;
  esac
}

mark_taken() {
  TAKEN_PORTS="${TAKEN_PORTS}${1} "
}

load_our_runtime() {
  local text line
  OUR_PIDS=" "
  OUR_PORTS=" "
  if [[ "$RECREATE" != 1 ]]; then
    return 0
  fi
  if ! text=$(run_py running-ports "$PROJECT" 2>"$TMP_DIR/ports.err"); then
    cat "$TMP_DIR/ports.err" >&2
    die "无法读取项目 ${PROJECT} 的容器端口。"
  fi
  while IFS= read -r line; do
    case "$line" in
      pid\ *) OUR_PIDS="${OUR_PIDS}${line#pid } " ;;
      port\ *) OUR_PORTS="${OUR_PORTS}${line#port } " ;;
      "") ;;
      *) die "无法读取容器端口信息。" ;;
    esac
  done <<< "$text"
}

ask_new_port() {
  local label="$1" reply
  while true; do
    printf '%s 请输入新的空闲端口（1024–65535）：' "$label" >/dev/tty
    IFS= read -r reply </dev/tty || die "无法读取输入"
    reply=${reply%$'\r'}
    reply=$(trim "$reply")
    if [[ -z "$reply" ]]; then
      echo "必须输入一个端口。" >/dev/tty
      continue
    fi
    if ! valid_port "$reply"; then
      echo "端口需要是 1024–65535 的整数，不能有前导 0。" >/dev/tty
      continue
    fi
    if port_taken "$reply"; then
      echo "端口 ${reply} 已经选过。" >/dev/tty
      continue
    fi
    if ! port_is_available "$reply"; then
      echo "端口 ${reply} 已被占用（${PORT_BLOCKER}）。" >/dev/tty
      continue
    fi
    printf '%s\n' "$reply"
    return
  done
}

choose_port() {
  local __var="$1" port="$2" label="$3" replacement
  if ! valid_port "$port"; then
    die "${label} 在 Compose 文件里的端口 ${port} 不在 1024–65535。"
  fi
  if port_taken "$port"; then
    echo "${label} 的端口 ${port} 已经分给本栈的另一个服务。" >/dev/tty
    replacement=$(ask_new_port "$label")
    port=$replacement
  elif ! port_is_available "$port"; then
    echo "${label} 的端口 ${port} 已被占用（${PORT_BLOCKER}）。" >/dev/tty
    replacement=$(ask_new_port "$label")
    port=$replacement
  fi
  mark_taken "$port"
  printf -v "$__var" '%s' "$port"
}

assign_ports() {
  local text line role port
  TAKEN_PORTS=" "
  PORT_WEB=""
  PORT_COLLAB=""
  PORT_POSTGRES=""
  PORT_REDIS=""
  PORT_RUSTFS=""
  load_our_runtime
  echo "正在检查端口。" >/dev/tty
  if ! text=$(run_py extract-ports "$TMP_DIR/config.json" "$PLATFORM" "$MODE" 2>"$TMP_DIR/extract.err"); then
    cat "$TMP_DIR/extract.err" >&2
    die "无法从 Compose 文件读取端口。"
  fi
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    role=${line%% *}
    port=${line#* }
    case "$role" in
      mega2) choose_port PORT_MEGA2 "$port" "mega2 API" ;;
      web) choose_port PORT_WEB "$port" "网页" ;;
      collab) choose_port PORT_COLLAB "$port" "协作" ;;
      postgres) choose_port PORT_POSTGRES "$port" "Postgres" ;;
      redis) choose_port PORT_REDIS "$port" "Redis" ;;
      rustfs) choose_port PORT_RUSTFS "$port" "RustFS" ;;
      *) die "无法识别的端口角色：${role}" ;;
    esac
  done <<< "$text"
  if [[ -z "${PORT_MEGA2:-}" ]]; then
    die "Compose 文件里没有 mega2 端口。"
  fi
}

print_summary() {
  {
    echo "请确认："
    echo "  项目：${PROJECT}"
    echo "  文件：${DISPLAY_COMPOSE_FILE:-${COMPOSE_FILE}}"
    if [[ -n "${COMPOSE_SOURCE_URL:-}" ]]; then
      echo "  来源：${COMPOSE_SOURCE_URL}"
    fi
    echo "  覆盖：${OVERRIDE_FILE}"
    if [[ "$HOST_OS" == macos ]]; then
      echo "  系统：macOS（OrbStack）"
    else
      echo "  系统：Linux"
    fi
    if [[ "$MODE" == megaui ]]; then
      echo "  模式：MegaUI"
      echo "  mega2 镜像：${IMAGE_MEGA2}"
      echo "  网页镜像：${IMAGE_WEB}"
      echo "  数据库初始化镜像：${IMAGE_DBINIT}"
      echo "  协作镜像：${IMAGE_COLLAB}"
    else
      echo "  模式：storage-only"
      echo "  mega2 镜像：${IMAGE_MEGA2}"
    fi
    case "$VOLUME_ACTION" in
      create) echo "  数据卷：新建" ;;
      keep) echo "  数据卷：保留" ;;
      wipe) echo "  数据卷：清空后重建" ;;
    esac
    echo "  mega2 端口：${PORT_MEGA2}"
    if [[ "$MODE" == megaui ]]; then
      echo "  网页端口：${PORT_WEB}"
      echo "  协作端口：${PORT_COLLAB}"
    fi
    if [[ "$PLATFORM" == linux ]]; then
      echo "  Postgres 端口：${PORT_POSTGRES}"
      echo "  Redis 端口：${PORT_REDIS}"
      echo "  RustFS 端口：${PORT_RUSTFS}"
    fi
    if [[ "$MODE" == storage ]]; then
      echo "  Cedar 写入管理员：${ADMIN_LIST}"
    else
      echo "  项目名称：${SITE_NAME:-Mega}"
      if [[ -n "$GOOGLE_ID" ]]; then
        echo "  Google：已设置"
      else
        echo "  Google：未设置"
      fi
      if [[ -n "$GITHUB_ID" ]]; then
        echo "  GitHub：已设置"
      else
        echo "  GitHub：未设置"
      fi
      if [[ "$EMAIL_PROVIDER" == smtp ]]; then
        echo "  邮件：smtp ${SMTP_HOST}:${SMTP_PORT}，发件人 ${EMAIL_FROM}"
      else
        echo "  邮件：${EMAIL_PROVIDER}，发件人 ${EMAIL_FROM}"
      fi
      if [[ -n "$ADMIN_EMAILS" ]]; then
        echo "  系统管理员邮箱（自动设为管理员，无需邮件激活）：${ADMIN_EMAILS}"
      else
        echo "  系统管理员邮箱：未设置（后续新增管理员需邮件验证激活）"
      fi
      if [[ -n "$AI_BASE" ]]; then
        echo "  AI：已设置，模型 ${AI_MODEL}，地址 ${AI_BASE}"
      else
        echo "  AI：未设置"
      fi
    fi
    echo "  固定：只绑定 127.0.0.1、trunk、cedar.enforcement=off、匿名读取、push_auth=none、OCI 开启"
    if [[ "$MODE" == megaui && "$PORT_COLLAB" != "7002" ]]; then
      echo "  注意：已发布的网页镜像把协作地址写为 ws://127.0.0.1:7002。这次会改运行时环境，不会改镜像里的浏览器地址。"
    fi
  } >/dev/tty
}

docker_compose() {
  local -a cmd
  cmd=(docker compose --project-directory "$COMPOSE_DIR")
  if [[ -n "${PROJECT:-}" ]]; then
    cmd+=(-p "$PROJECT")
  fi
  cmd+=(-f "$COMPOSE_FILE")
  if [[ -n "${EXTRA_COMPOSE_FILE:-}" ]]; then
    cmd+=(-f "$EXTRA_COMPOSE_FILE")
  fi
  env \
    -u MEGA2_IMAGE \
    -u MEGA2_PULL_POLICY \
    -u MEGAUI_IMAGE \
    -u MEGAUI_DB_INIT_IMAGE \
    -u MEGAUI_COLLAB_IMAGE \
    -u MEGAUI_PULL_POLICY \
    -u MEGA_SITE_NAME \
    -u MEGA_WORKSPACE_NAME \
    "${cmd[@]}" "$@"
}

logs_cmd() {
  printf 'docker compose --project-directory %q -p %q -f %q' "$COMPOSE_DIR" "$PROJECT" "$COMPOSE_FILE"
  if [[ "$USE_OVERRIDE" == 1 ]]; then
    printf ' -f %q' "$OVERRIDE_FILE"
  fi
  printf ' logs %s\n' "$1"
}

check_health() {
  local url="$1" service="$2"
  if ! curl -fsS --max-time 15 "$url" >/dev/null; then
    echo "健康检查失败：${url}" >&2
    echo "查看日志：" >&2
    logs_cmd "$service" >&2
    exit 1
  fi
}

reset_builder_env() {
  DL_PLATFORM=$PLATFORM
  DL_MODE=$MODE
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
}

run_builder() {
  (
    umask 077
    export DL_PLATFORM DL_MODE DL_IMAGE_MEGA2 DL_IMAGE_WEB DL_IMAGE_DBINIT DL_IMAGE_COLLAB \
      DL_ADMIN DL_SITE_NAME DL_GOOGLE_ID DL_GOOGLE_SECRET DL_GITHUB_ID DL_GITHUB_SECRET \
      DL_EMAIL_PROVIDER DL_EMAIL_FROM DL_SMTP_HOST DL_SMTP_PORT DL_SMTP_USER DL_SMTP_PASS \
      DL_RESEND_KEY DL_ADMIN_EMAILS DL_AI_BASE DL_AI_KEY DL_AI_MODEL \
      DL_PORT_MEGA2 DL_PORT_WEB DL_PORT_COLLAB DL_PORT_POSTGRES DL_PORT_REDIS DL_PORT_RUSTFS
    run_py build-override "$1" "$2"
  )
}

apply_stack() {
  local result old_umask
  local -a up_args
  EXTRA_COMPOSE_FILE=""
  USE_OVERRIDE=0
  reset_builder_env
  if ! result=$(run_builder "$TMP_DIR/config.json" "$TMP_DIR/override.yml" 2>"$TMP_DIR/build.err"); then
    cat "$TMP_DIR/build.err" >&2
    die "生成覆盖文件失败。未启动，也未删除数据卷。"
  fi
  if [[ "$result" == changed ]]; then
    EXTRA_COMPOSE_FILE="$TMP_DIR/override.yml"
    if ! docker_compose config --quiet; then
      die "覆盖文件没有通过 docker compose config。未启动，也未删除数据卷。"
    fi
  elif [[ "$result" != unchanged ]]; then
    die "生成覆盖文件时返回了无法识别的结果。未启动，也未删除数据卷。"
  fi
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 ]]; then
    mkdir -p "$STATE_DIR"
    cp "$COMPOSE_FILE" "${FINAL_COMPOSE_FILE}.tmp.$$"
    mv -f "${FINAL_COMPOSE_FILE}.tmp.$$" "$FINAL_COMPOSE_FILE"
    COMPOSE_FILE=$FINAL_COMPOSE_FILE
    COMPOSE_DIR=$STATE_DIR
  fi
  if [[ "$result" == changed ]]; then
    mkdir -p "$STATE_DIR/secrets"
    chmod 700 "$STATE_DIR/secrets"
    old_umask=$(umask)
    umask 077
    cp "$TMP_DIR/override.yml" "${OVERRIDE_FILE}.tmp.$$"
    chmod 600 "${OVERRIDE_FILE}.tmp.$$"
    mv -f "${OVERRIDE_FILE}.tmp.$$" "$OVERRIDE_FILE"
    umask "$old_umask"
    EXTRA_COMPOSE_FILE="$OVERRIDE_FILE"
    USE_OVERRIDE=1
  elif [[ "$result" == unchanged ]]; then
    if [[ -e "$OVERRIDE_FILE" ]]; then
      rm "$OVERRIDE_FILE" || die "无法删除旧的 ${OVERRIDE_FILE}。已停止，未改动容器。"
    fi
  fi
  if [[ "$VOLUME_ACTION" == wipe ]]; then
    echo "正在清空数据卷。" >/dev/tty
    if ! docker_compose down -v; then
      die "清空数据卷失败，没有执行启动。"
    fi
  fi
  echo "正在拉取镜像并启动。" >/dev/tty
  up_args=(up -d --wait --pull always)
  if [[ "$RECREATE" == 1 && "$VOLUME_ACTION" != wipe ]]; then
    up_args+=(--force-recreate)
  fi
  if ! docker_compose "${up_args[@]}"; then
    echo "启动失败。" >&2
    echo "查看日志：" >&2
    logs_cmd mega2 >&2
    if [[ "$MODE" == megaui ]]; then
      logs_cmd website-next >&2
      logs_cmd megaui-collab >&2
    fi
    exit 1
  fi
  check_health "http://127.0.0.1:${PORT_MEGA2}/api/openapi.json" mega2
  if [[ "$MODE" == megaui ]]; then
    check_health "http://127.0.0.1:${PORT_WEB}/api/health" website-next
    check_health "http://127.0.0.1:${PORT_COLLAB}/health" megaui-collab
  fi
  echo "已启动。"
  echo "Compose  ${COMPOSE_FILE}"
  if [[ "$USE_OVERRIDE" == 1 ]]; then
    echo "覆盖文件  ${OVERRIDE_FILE}"
  fi
  echo "mega2  http://127.0.0.1:${PORT_MEGA2}"
  if [[ "$MODE" == megaui ]]; then
    echo "网页    http://127.0.0.1:${PORT_WEB}"
    echo "协作    ws://127.0.0.1:${PORT_COLLAB}"
    if [[ "$PORT_COLLAB" != "7002" ]]; then
      echo "协作的浏览器地址写在网页镜像里：ws://127.0.0.1:7002。运行时环境已改为当前端口，镜像本身没有变。"
    fi
  fi
}

check_host() {
  case "$(uname -s)" in
    Darwin) HOST_OS=macos ;;
    Linux) HOST_OS=linux ;;
    *) die "只支持在 macOS 或 Linux 上安装。" ;;
  esac
  if [[ "$HOST_OS" == macos ]]; then
    if [[ ! -d /Applications/OrbStack.app ]] && ! command -v orb >/dev/null 2>&1; then
      die "未安装 OrbStack。macOS 本机安装需要 OrbStack（/Applications/OrbStack.app，或 PATH 里的 orb）。"
    fi
  fi
  if ! command -v docker >/dev/null 2>&1; then
    die "未找到 docker。"
  fi
  if ! docker compose version >/dev/null 2>&1; then
    die "未找到 Docker Compose v2。需要能运行 docker compose version；旧的 docker-compose 命令不算。"
  fi
  if ! docker info >/dev/null 2>&1; then
    if [[ "$HOST_OS" == macos ]]; then
      die "Docker 没有在运行。请先打开 OrbStack。"
    fi
    die "Docker 没有在运行。请先启动 Docker。"
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    die "需要 python3 来读取 Compose 配置并生成覆盖文件。"
  fi
  if ! command -v curl >/dev/null 2>&1; then
    die "需要 curl 来下载 Compose 文件和做启动后的健康检查。"
  fi
  if ! command -v lsof >/dev/null 2>&1 && ! command -v ss >/dev/null 2>&1; then
    die "无法检查端口占用：需要 lsof 或 ss。"
  fi
}

resolve_state_dir() {
  local raw="${MEGA2_DEPLOY_DIR:-}"
  if [[ -z "$raw" ]]; then
    if [[ -z "${HOME:-}" ]]; then
      die "未设置 HOME 环境变量，无法确定 ~/.mega2 目录。可设置 MEGA2_DEPLOY_DIR 指定保存目录。"
    fi
    raw="${HOME%/}/.mega2"
  fi
  while [[ "$raw" != "/" && "$raw" == */ ]]; do
    raw="${raw%/}"
  done
  case "$raw" in
    /*) STATE_DIR=$raw ;;
    *) STATE_DIR="${PWD%/}/${raw#./}" ;;
  esac
}

compose_base_url() {
  local ref="${MEGA2_COMPOSE_REF:-main}"
  local base="${MEGA2_COMPOSE_BASE_URL:-https://raw.githubusercontent.com/gitmono-dev/mega2/${ref}}"
  while [[ "$base" == */ ]]; do
    base="${base%/}"
  done
  if ! valid_http_url "$base"; then
    die "MEGA2_COMPOSE_BASE_URL 无效：${base}（必须以 http:// 或 https:// 开头且不能包含空白）。"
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

ask_deploy_mode() {
  local os_label
  if [[ "$HOST_OS" == macos ]]; then
    os_label="macOS（OrbStack）"
  else
    os_label="Linux"
  fi
  while true; do
    echo "当前系统：${os_label}" >/dev/tty
    echo "请选择安装模式：" >/dev/tty
    echo "  1) megaui       （完整工作区：mega2 + MegaUI 网页 + 协作）" >/dev/tty
    echo "  2) storage-only （纯存储与 Git / API 服务）" >/dev/tty
    prompt_default "安装模式（1/megaui 或 2/storage-only）" "megaui"
    case "$PROMPT_REPLY" in
      1)
        CHOSEN_MODE=megaui
        return 0
        ;;
      2)
        CHOSEN_MODE=storage
        return 0
        ;;
      *)
        if classify_mode_name "$PROMPT_REPLY"; then
          return 0
        fi
        echo "请输入 1、2、megaui 或 storage-only。" >/dev/tty
        ;;
    esac
  done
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
    *.yml|*.yaml) ;;
    *) return 1 ;;
  esac
  URL_BASENAME=$base
}

download_compose_file() {
  local url="$1" dest="$2" err_file="${TMP_DIR}/download.err"
  echo "正在下载 Compose 文件：${url}" >&2
  if ! curl -fsSL --connect-timeout 15 --max-time 60 -o "$dest" "$url" 2>"$err_file"; then
    if [[ -s "$err_file" ]]; then
      cat "$err_file" >&2
    fi
    rm -f "$dest"
    die "下载 Compose 文件失败：${url}。请检查网络，或设置 MEGA2_COMPOSE_BASE_URL 切换下载源，或直接传入本地 .yml 文件路径。"
  fi
  if [[ ! -s "$dest" ]]; then
    rm -f "$dest"
    die "下载的 Compose 文件为空：${url}"
  fi
}

resolve_compose_file() {
  local arg="${1:-}" dir url filename dest
  DOWNLOADED_COMPOSE=0
  COMPOSE_SOURCE_URL=""
  TARGET_COMPOSE_NAME=""
  FINAL_COMPOSE_FILE=""
  DISPLAY_COMPOSE_FILE=""

  if [[ -z "$arg" ]]; then
    ask_deploy_mode
    official_compose_filename "$HOST_OS" "$CHOSEN_MODE" || die "无法为 ${HOST_OS}/${CHOSEN_MODE} 匹配官方 Compose 文件。"
    compose_base_url
    filename=$OFFICIAL_COMPOSE_NAME
    url="${COMPOSE_BASE_URL}/${filename}"
    dest="${TMP_DIR}/${filename}"
    download_compose_file "$url" "$dest"
    DOWNLOADED_COMPOSE=1
    COMPOSE_SOURCE_URL=$url
    TARGET_COMPOSE_NAME=$filename
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  if classify_mode_name "$arg"; then
    official_compose_filename "$HOST_OS" "$CHOSEN_MODE" || die "无法为 ${HOST_OS}/${CHOSEN_MODE} 匹配官方 Compose 文件。"
    compose_base_url
    filename=$OFFICIAL_COMPOSE_NAME
    url="${COMPOSE_BASE_URL}/${filename}"
    dest="${TMP_DIR}/${filename}"
    download_compose_file "$url" "$dest"
    DOWNLOADED_COMPOSE=1
    COMPOSE_SOURCE_URL=$url
    TARGET_COMPOSE_NAME=$filename
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  if [[ "$arg" == http://* || "$arg" == https://* ]]; then
    if ! url_compose_basename "$arg"; then
      die "URL 无效，必须是以 .yml 或 .yaml 结尾的合法 http(s) 地址：$arg"
    fi
    filename=$URL_BASENAME
    dest="${TMP_DIR}/${filename}"
    download_compose_file "$arg" "$dest"
    DOWNLOADED_COMPOSE=1
    COMPOSE_SOURCE_URL=$arg
    TARGET_COMPOSE_NAME=$filename
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  if [[ -f "$arg" ]]; then
    case "$arg" in
      *.yml|*.yaml) ;;
      *) die "参数必须是以 .yml 或 .yaml 结尾的 Compose 文件。" ;;
    esac
    dir=$(CDPATH='' cd "$(dirname "$arg")" && pwd)
    COMPOSE_FILE="${dir}/$(basename "$arg")"
    COMPOSE_DIR=$dir
    FINAL_COMPOSE_FILE=$COMPOSE_FILE
    DISPLAY_COMPOSE_FILE=$COMPOSE_FILE
    return 0
  fi

  if is_official_compose_name "$arg"; then
    compose_base_url
    filename=$arg
    url="${COMPOSE_BASE_URL}/${filename}"
    dest="${TMP_DIR}/${filename}"
    download_compose_file "$url" "$dest"
    DOWNLOADED_COMPOSE=1
    COMPOSE_SOURCE_URL=$url
    TARGET_COMPOSE_NAME=$filename
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  die "找不到文件：$arg（也可不传参数交互下载，或传入 megaui / storage-only / http(s)://...yml）"
}

load_rendered_config() {
  local parsed
  PROJECT=""
  EXTRA_COMPOSE_FILE=""
  if ! docker_compose config --quiet; then
    die "docker compose config 没有通过。未写入文件，也未启动。"
  fi
  if ! docker_compose config --format json >"$TMP_DIR/config.json"; then
    die "无法读取 Compose 配置。未写入文件，也未启动。"
  fi
  if ! parsed=$(run_py parse-config "$TMP_DIR/config.json"); then
    die "无法解析 Compose 配置。未写入文件，也未启动。"
  fi
  {
    IFS= read -r RENDERED_NAME
    IFS= read -r SERVICES
  } <<< "$parsed"
  if [[ -z "$RENDERED_NAME" ]]; then
    die "Compose 配置里没有项目名。未写入文件，也未启动。"
  fi
  if ! source_name_of_file "$COMPOSE_FILE"; then
    die "Compose 文件缺少顶层 name。未写入文件，也未启动。"
  fi
  if [[ "$SOURCE_NAME" != "$RENDERED_NAME" ]]; then
    die "文件里的 name 是 ${SOURCE_NAME}，Compose 解析出来的项目名是 ${RENDERED_NAME}。"
  fi
  PROJECT=$RENDERED_NAME
  mode_of_csv "$SERVICES"
  if [[ "$MODE" == invalid ]]; then
    die "服务组合不是 MegaUI，也不是 storage-only：${SERVICES}"
  fi
}

require_python() {
  if ! command -v python3 >/dev/null 2>&1; then
    fail "self-test 需要 python3"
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
}

self_test() {
  local root csv has_official=1
  trap cleanup_tmp EXIT
  make_tmp
  require_python
  if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
    root=$(CDPATH='' cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
  else
    root=$PWD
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
  else
    echo "skip official compose files (未在 ${root} 找到 4 个官方 Compose 文件)"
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
  ok "admins and emails"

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
        "MEGA_OAUTH__WEBSITE_API_BASE_URL": "http://website-next:7001"
      },
      "healthcheck": {"test": ["CMD", "curl", "-fsS", "http://127.0.0.1:8000/api/openapi.json"]},
      "ports": [{"host_ip": "127.0.0.1", "target": 8000, "published": "9000", "protocol": "tcp"}]
    },
    "website-next": {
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
    "website-next": {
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
    python3 - "$TMP_DIR/www" "$TMP_DIR/http.port" <<'PY' &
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
    TEST_SRV_PID=$!
    local wait_i=0 srv_port=""
    while [[ "$wait_i" -lt 50 && ! -f "$TMP_DIR/http.port" ]]; do
      python3 -c 'import time; time.sleep(0.05)'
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
  else
    echo "skip compose download resolution (curl 不在 PATH)"
  fi

  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    if [[ "$has_official" -eq 1 ]]; then
      for file in \
        linux-megaui-compose.yml \
        linux-storage-only-compose.yml \
        macos-orbstack-megaui-compose.yml \
        macos-orbstack-storage-only-compose.yml
      do
        csv=$(service_csv_of_file "$root/$file")
        rendered=$(docker compose -f "$root/$file" config --format json | python3 -c 'import json,sys; print(",".join(sorted(json.load(sys.stdin)["services"])))')
        assert_eq "$rendered" "$csv" "$file services"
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
    python3 - "$TMP_DIR/merged.json" <<'PY'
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
  website-next:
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
    python3 - "$TMP_DIR/stack.json" <<'PY'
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
  website-next:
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
    SECRET_EXPECT='sek"ret' python3 - "$TMP_DIR/secret.json" <<'PY'
import json, os, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
env = cfg["services"]["website-next"].get("environment") or {}
if env.get("GOOGLE_CLIENT_SECRET") != os.environ["SECRET_EXPECT"]:
    sys.exit("secret round-trip mismatch")
mega_ports = cfg["services"]["mega2"]["ports"]
if len(mega_ports) != 1 or str(mega_ports[0].get("published")) != "9100":
    sys.exit("macos publish port was not replaced")
if str(mega_ports[0].get("target")) != "8000":
    sys.exit("macos container port changed")
PY
    ok "compose config merge"
  else
    echo "skip compose-override (docker compose 不在 PATH)"
  fi
  ok "self-test passed"
}

main() {
  trap cleanup_tmp EXIT
  make_tmp
  check_host
  resolve_state_dir
  OVERRIDE_FILE="${STATE_DIR}/secrets/deploy-local.compose.yml"
  resolve_compose_file "${1:-}"
  platform_of_file "$COMPOSE_FILE"
  if [[ "$PLATFORM" == invalid && "$PLATFORM_REASON" == both ]]; then
    die "这个 Compose 文件同时包含 .orb.local 和 network_mode: host，无法判断是 macOS 还是 Linux。注释里的字样已经忽略。"
  fi
  if [[ "$PLATFORM" == invalid ]]; then
    die "这个 Compose 文件既没有 .orb.local，也没有 network_mode: host，无法判断目标系统。注释里的字样已经忽略。"
  fi
  if [[ "$PLATFORM" != "$HOST_OS" ]]; then
    if [[ "$HOST_OS" == macos ]]; then
      die "这台机器是 macOS，但这个 Compose 文件是 Linux 栈（network_mode: host）。"
    fi
    die "这台机器是 Linux，但这个 Compose 文件是 macOS OrbStack 栈（.orb.local）。"
  fi
  if ! cedar_is_off "$COMPOSE_FILE"; then
    die "这个 Compose 文件把 MEGA_CEDAR__ENFORCEMENT 设成了 ${CEDAR_BAD}。本机安装只接受 off。"
  fi
  load_rendered_config

  echo "文件：${DISPLAY_COMPOSE_FILE}"
  if [[ -n "${COMPOSE_SOURCE_URL:-}" ]]; then
    echo "来源：${COMPOSE_SOURCE_URL}"
  fi
  echo "项目：${PROJECT}"
  if [[ "$HOST_OS" == macos ]]; then
    echo "系统：macOS（OrbStack）"
  else
    echo "系统：Linux"
  fi
  if [[ "$MODE" == megaui ]]; then
    echo "模式：MegaUI"
  else
    echo "模式：storage-only"
  fi
  echo "以下保持本机设置：只监听回环、trunk、Cedar 强制关闭、匿名读取、push_auth=none、OCI 开启。不申请 TLS 证书。"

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

  echo "mega2 镜像可以直接回车。也可以输入标签、sha256: 摘要，或完整镜像引用。"
  ask_image_into IMAGE_MEGA2 mega2 "mega2 镜像" "genedna/mega2:latest"
  if [[ "$MODE" == megaui ]]; then
    ask_site_name
    ask_megaui_images
    ask_pair GOOGLE_ID GOOGLE_SECRET "Google"
    ask_pair GITHUB_ID GITHUB_SECRET "GitHub"
    ask_email
    ask_admin_emails
    ask_ai
  fi

  ask_existing_containers
  ask_volumes
  if [[ "$MODE" == storage ]]; then
    ask_cedar_admins
  fi
  assign_ports
  print_summary
  if ! ask_yes "现在启动？"; then
    quit_clean "已取消。未写入文件，也未改动容器。"
  fi
  apply_stack
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]:-}" == "$0" ]]; then
  case "${1:-}" in
    -h|--help)
      usage
      exit 0
      ;;
    --self-test)
      if [[ $# -ne 1 ]]; then
        usage >&2
        exit 2
      fi
      self_test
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
