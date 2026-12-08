#!/usr/bin/env bash
# Interactive installer for the mega2 and MegaUI compose stacks.
# Bash 3.2 compatible (macOS /bin/bash). Supports downloading official Compose files
# on demand (including `curl -fsSL ... | bash`) or using a local Compose file.
set -euo pipefail

PY_CODE=$(cat <<'PY'
import json
import secrets
import shutil
import tempfile
from pathlib import Path
import os
import re
import subprocess
import sys

def ui_text(zh, en):
    return en if os.environ.get("MEGA2_DEPLOY_LANG") == "en" else zh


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
    "mega2": (("mega2", "MEGA2_PUBLIC_BASE_URL"), ("website-next", "MEGA2_PUBLIC_BASE_URL")),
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
    text = str(value).replace("$", "$$")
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
        return die(ui_text("未知镜像仓库：", "Unknown image repository: ") + repo)
    text = value.strip()
    if text == "" or text == "latest":
        print(DEFAULT_IMAGES[repo])
        return 0
    if re.search(r"\s", text):
        return die(ui_text("镜像引用不能包含空白。", "Image references cannot contain whitespace."))
    if text.startswith("sha256:"):
        digest = text[len("sha256:") :]
        if not DIGEST_RE.fullmatch(digest):
            return die(ui_text("sha256 摘要必须是 64 位十六进制。", "A sha256 digest must have 64 hexadecimal digits."))
        print("genedna/" + repo + "@sha256:" + digest.lower())
        return 0
    if "/" in text:
        if text.startswith("/") or "//" in text:
            return die(ui_text("镜像引用无效。", "Invalid image reference."))
        print(text)
        return 0
    if "@" in text or not TAG_RE.fullmatch(text):
        return die(ui_text("标签只能包含字母、数字、下划线、点和连字符。", "Tags may contain only letters, digits, underscores, periods and hyphens."))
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
            return die(ui_text("管理员名单含有空项。", "The administrator list contains an empty entry."))
        if '"' in item or "\n" in item or "\r" in item:
            return die(ui_text("管理员用户名不能包含双引号。", "Administrator names cannot contain double quotes."))
        if any(ord(ch) < 32 for ch in item):
            return die(ui_text("管理员用户名含有控制字符。", "An administrator name contains a control character."))
        if item == ADMIN_RESERVED or item == "__anonymous__":
            return die(ui_text("不能使用保留主体 __anonymous__。", "The identity __anonymous__ is reserved."))
        if item in seen:
            return die(ui_text("管理员名单有重复：", "Duplicate administrator: ") + item)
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
            return die(ui_text("邮箱名单含有空项。", "The email list contains an empty entry."))
        if len(item) > 320 or EMAIL_RE.fullmatch(item) is None:
            return die(ui_text("邮箱名单无效。每一项都要是不超过 320 个字符的 ASCII 邮箱。", "Each email address must use ASCII and be at most 320 characters long."))
        if item in seen:
            return die(ui_text("邮箱名单有重复。", "The email list contains duplicates."))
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
        "# Generated by deploy-local.sh. Private deployment settings.",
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
        return die(ui_text("覆盖文件缺少平台或模式。", "The override is missing its platform or deployment mode."))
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
        if image and image != services[service_name].get("image", DEFAULT_IMAGES[repo]):
            chosen = bucket(service_name)
            chosen.image = image

    for feature in ("OCI", "ARTIFACTS"):
        enabled = spec_value(f"DL_{feature}_ENABLED")
        if enabled:
            if enabled not in ("true", "false"):
                return die(ui_text(f"{feature} 设置必须为 true 或 false。", f"{feature} must be true or false."))
            bucket("mega2").setenv(f"MEGA_{feature}__ENABLED", enabled)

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

    if platform == "linux" and mode == "megaui":
        for name, key in (("website-next", "HOSTNAME"), ("megaui-collab", "MEGA_COLLAB_BIND")):
            if services.get(name, {}).get("network_mode") == "host" and env_of(services[name]).get(key) != "127.0.0.1":
                bucket(name).setenv(key, "127.0.0.1")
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

    if mode == "megaui" and chosen_ports["collab"] and chosen_ports["collab"] != "7002":
        bucket("website-next").setenv("MEGA_COLLAB_BROWSER_URL", "ws://127.0.0.1:" + chosen_ports["collab"])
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


def validate_address(bind, domain):
    import ipaddress
    ip = ipaddress.IPv4Address(bind)
    if ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_reserved or ip.is_link_local:
        raise ValueError(ui_text("请选择本机可路由的 IPv4 网卡地址", "Choose a routable IPv4 address on this machine."))
    if domain:
        labels = domain.split(".")
        if (len(domain) > 253 or re.fullmatch(r"[0-9.]+", domain)
                or domain.lower().endswith((".localhost", ".localdomain")) or domain.lower() == "localhost"
                or not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", x) for x in labels)):
            raise ValueError(ui_text("域名只能包含 DNS 标签，不应包含协议、端口或路径", "Enter a DNS name without a protocol, port or path."))


def interface_ips():
    if sys.platform == "darwin":
        output = subprocess.check_output(["ifconfig"], text=True)
        addresses = re.findall(r"^\s*inet (\d+\.\d+\.\d+\.\d+) ", output, re.M)
    else:
        output = subprocess.check_output(["ip", "-o", "-4", "addr", "show", "up"], text=True)
        addresses = re.findall(r"\binet ([0-9.]+)/", output)
    for address in dict.fromkeys(addresses):
        try:
            validate_address(address, "")
        except ValueError:
            continue
        print(address)


def issue_certificate(root, release, bind, domain):
    """The signer never enters a container. Cert/key pairs are published together."""
    ca = root / "ca"
    def openssl(*args):
        result = subprocess.run(["openssl", *map(str, args)], stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        if result.returncode:
            raise ValueError("OpenSSL " + str(args[0]) + ui_text(" 失败：", " failed: ") + result.stderr.strip()[-600:])

    if not ca.exists():
        temp = Path(tempfile.mkdtemp(dir=root, prefix=".ca-"))
        try:
            cfg = temp / "ca.cnf"
            cfg.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=ca\n"
                           "[dn]\nCN=Mega local deployment CA\n[ca]\n"
                           "basicConstraints=critical,CA:TRUE,pathlen:0\n"
                           "keyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n")
            openssl("req", "-x509", "-newkey", "rsa:3072", "-nodes", "-days", "3650",
                    "-config", cfg, "-keyout", temp / "key.pem", "-out", temp / "ca.crt")
            os.rename(temp, ca)
        finally:
            if temp.exists():
                shutil.rmtree(temp)
    openssl("x509", "-checkend", str(398 * 86400), "-noout", "-in", ca / "ca.crt")
    leaf = release / "tls"
    leaf.mkdir(mode=0o700)
    cfg = release / "server.cnf"
    sans = "IP:" + bind + (",DNS:" + domain if domain else "")
    cfg.write_text("[leaf]\nbasicConstraints=critical,CA:FALSE\n"
                   "keyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n"
                   "subjectAltName=" + sans + "\n")
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=Mega gateway",
            "-keyout", leaf / "key.pem", "-out", release / "server.csr")
    openssl("x509", "-req", "-in", release / "server.csr", "-CA", ca / "ca.crt",
            "-CAkey", ca / "key.pem", "-set_serial", "0x" + secrets.token_hex(16), "-days", "397",
            "-sha256", "-extfile", cfg, "-extensions", "leaf", "-out", leaf / "server.crt")
    openssl("verify", "-purpose", "sslserver", "-CAfile", ca / "ca.crt", leaf / "server.crt")


def gateway_overlay(config, dest, state, bind, domain, webport, gitport, objport):
    validate_address(bind, domain)
    os.umask(0o077)
    base = json.loads(Path(config).read_text())
    platform = "linux" if base["services"]["mega2"].get("network_mode") == "host" else "macos"
    web = "website-next" in base["services"]
    ports = role_ports(base, platform, "megaui" if web else "storage")
    host = domain or bind
    entry_ports = ([webport] if web else []) + [gitport, objport]
    if (len(set(entry_ports)) != len(entry_ports)
            or not all(p.isdecimal() and 1024 <= int(p) <= 65535 for p in entry_ports)):
        raise ValueError(ui_text("对外端口无效或重复", "External ports must be valid and distinct."))
    root = Path(state)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    release = Path(tempfile.mkdtemp(prefix="gateway-", dir=root))
    issue_certificate(root, release, bind, domain)

    def secret(name):
        file = root / name
        if not file.exists():
            # Atomic create without overwriting a secret generated by another invocation.
            fd, tmp = tempfile.mkstemp(dir=root)
            try:
                with os.fdopen(fd, "w") as handle:
                    handle.write(secrets.token_hex(32) + "\n")
                try:
                    os.link(tmp, file)
                except FileExistsError:
                    pass
            finally:
                os.unlink(tmp)
        value = file.read_text().strip()
        if not re.fullmatch("[a-f0-9]{64}", value):
            raise ValueError(ui_text("无效的部署凭据文件 ", "Invalid deployment credential file: ") + name)
        return value

    services = {}
    def env(service, **values):
        services.setdefault(service, {}).setdefault("environment", {}).update(values)
    def mount(source, target):
        return {"type": "bind", "source": str(source), "target": target, "read_only": True,
                "bind": {"create_host_path": False}}

    origin = "https://" + host + ":"
    env("mega2", MEGA_HTTP__PUBLIC_BASE_URL=origin + gitport,
        MEGA_LFS__SSH__HTTP_URL=origin + gitport, MEGA_GIT__ANONYMOUS_ACCESS="false",
        MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL=origin + objport)
    s3key = secret("rustfs-secret")
    env("rustfs", RUSTFS_SECRET_KEY=s3key, RUSTFS_CONSOLE_ENABLE="false")
    env("rustfs-init", RUSTFS_SECRET_KEY=s3key)
    services["rustfs-init"]["entrypoint"] = ["/bin/sh", "-ec",
        '/usr/bin/rc alias set local http://rustfs:9000 rustfs "$$RUSTFS_SECRET_KEY" && /usr/bin/rc mb --ignore-existing local/mega2 && exec sleep infinity']
    env("mega2", MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY=s3key)
    if web:
        env("website-next", APP_BASE_URL=origin + webport, BETTER_AUTH_URL=origin + webport,
            BETTER_AUTH_TRUSTED_ORIGINS=origin + webport, BETTER_AUTH_SECRET=secret("auth-secret"),
            MEGA_COLLAB_BROWSER_URL="/collab", MEGA_COLLAB_INTERNAL_TOKEN=secret("collab-token"),
            MEGA2_INTERNAL_MAIL_BEARER=secret("mail-token"), S3_ACCESS_KEY_SECRET=s3key,
            S3_PUBLIC_URL=origin + objport + "/mega2", MEGA2_OCI_PUBLIC_URL=origin + gitport)
        internal_web = env_of(base["services"]["mega2"])["MEGA_OAUTH__WEBSITE_API_BASE_URL"]
        env("megaui-collab", MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED="0",
            MEGA_COLLAB_INTERNAL_TOKEN=secret("collab-token"),
            MEGA_COLLAB_AUTHZ_URL=internal_web.rstrip("/") + "/api/internal/collab/access")
        env("mega2", MEGA_OAUTH__ALLOWED_CORS_ORIGINS=origin + webport,
            MEGA_CEDAR__ENFORCEMENT="enforce")
    else:
        secret("push-token")
        profile = release / "config.gateway.toml"
        profile.write_text('[[git.push_tokens]]\nname = "installer"\ntoken = "${file:/run/secrets/mega2-push-token}"\n')
        env("mega2", MEGA_PROFILE="gateway", MEGA_GIT__PUSH_AUTH="token")
        services["mega2"]["volumes"] = [mount(profile, "/etc/mega2/config.gateway.toml"),
                                         mount(root / "push-token", "/run/secrets/mega2-push-token")]

    linux = platform == "linux"
    upstream = {"git": "127.0.0.1:" + ports["mega2"] if linux else "mega2:8000",
                "s3": "127.0.0.1:" + ports["rustfs"] if linux else "rustfs:9000"}
    if web:
        upstream.update(web="127.0.0.1:" + ports["web"] if linux else "website-next:7001",
                        ws="127.0.0.1:" + ports["collab"] if linux else "megaui-collab:7002")
    common = """
    ssl_certificate /etc/mega-tls/server.crt;
    ssl_certificate_key /etc/mega-tls/key.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    server_tokens off;
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $remote_addr;
    client_max_body_size 0;
    proxy_request_buffering off;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    access_log off;
"""
    blocks = []
    def server(port, locations):
        address = bind + ":" + port if linux else port
        blocks.append("server {\n    listen " + address + " ssl;\n    server_name " + host + ";\n"
                      + common + "    if ($host != " + host.lower() + ") { return 421; }\n" + locations + "\n}\n")
    if web:
        server(webport, """
    location ~* ^/api/internal(?:/|$) { return 404; }
    location ~ ^/collab/?$ {
        if ($http_upgrade !~* ^websocket$) { return 426; }
        rewrite ^ / break;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection upgrade;
        proxy_set_header Host $http_host;
        proxy_pass http://""" + upstream["ws"] + """;
    }
    location / { proxy_pass http://""" + upstream["web"] + "; }")
    server(gitport, "    location / { proxy_pass http://" + upstream["git"] + "; }")
    server(objport, "    proxy_set_header Cookie \"\";\n    location = /_mega_gateway_health { proxy_pass http://" + upstream["s3"] + "/health; }\n"
                    "    location ^~ /mega2/ { proxy_pass http://" + upstream["s3"] + "; }\n"
                    "    location / { return 404; }")
    conf = release / "default.conf"
    conf.write_text("\n".join(blocks))
    nginx = {"image": gateway_defaults(base)["GATEWAY_IMAGE"], "volumes": [
        mount(conf, "/etc/nginx/conf.d/default.conf"), mount(release / "tls", "/etc/mega-tls")],
        "restart": "unless-stopped", "labels": {"ai.gitmega.deploy-local.gateway": "1", "ai.gitmega.bind": bind, "ai.gitmega.domain": domain,
                                        "ai.gitmega.web-port": webport, "ai.gitmega.git-port": gitport,
                                        "ai.gitmega.object-port": objport}}
    if linux:
        nginx["network_mode"] = "host"
    else:
        nginx["ports"] = [bind + ":" + p + ":" + p for p in entry_ports]
    services["nginx"] = nginx
    Path(dest).write_text(json.dumps({"services": services}, indent=2) + "\n")


def audit_bindings(config):
    services = json.loads(Path(config).read_text())["services"]
    for name, service in services.items():
        if name == "nginx":
            continue
        for port in service.get("ports", []):
            if port.get("host_ip") not in ("127.0.0.1", "::1"):
                raise ValueError(name + ui_text(" 有非回环宿主机端口，请先将它限制为回环", " has a published port outside loopback. Bind it to loopback first."))
        if service.get("network_mode") == "host":
            env = env_of(service)
            if name == "mega2":
                command = service.get("command") or []
                if "--host" in command and command[command.index("--host")+1:][:1] == ["127.0.0.1"]:
                    continue
            elif name == "website-next" and env.get("HOSTNAME") == "127.0.0.1":
                continue
            elif name == "megaui-collab" and env.get("MEGA_COLLAB_BIND") == "127.0.0.1":
                continue
            elif name == "website-db-init":
                continue
            raise ValueError(name + ui_text(" 的 host 网络监听未限制为回环", " has a host-network listener outside loopback."))


def menu(title, default, rows):
    import select
    import termios
    import tty
    index = int(default)
    reader, terminal = sys.stdin, sys.stderr
    fd = reader.fileno()
    live = os.environ.get("TERM", "dumb") != "dumb" and os.get_terminal_size(fd).columns >= 55
    color = live and "NO_COLOR" not in os.environ
    while True:
        terminal.write("\n  " + title + "\n")
        for i, row in enumerate(rows):
            label = ("  › " if i == index else "    ") + str(i + 1) + "  " + row
            terminal.write(("\033[1;36m" + label + "\033[0m" if color and i == index else label) + "\n")
        if not live:
            hint = ui_text("  输入序号，回车使用选中项，q 退出 › ", "  Enter a number, press Enter for the selected item, or q to quit › ")
            terminal.write(hint if os.environ.get("MEGA2_DEPLOY_LANG") else "  1 中文 / 2 English [1] › ")
            terminal.flush()
            key = reader.readline()
            if not key:
                raise SystemExit(130)
            key = key.strip()
        else:
            hint = ui_text("  ↑↓ 选择   Enter 确认   数字直选   q 退出\n", "  ↑↓ select   Enter confirm   number select   q quit\n")
            terminal.write(hint if os.environ.get("MEGA2_DEPLOY_LANG") else "  ↑↓  Enter  ·  1 中文 / 2 English  ·  q\n")
            terminal.flush()
            before = termios.tcgetattr(fd)
            try:
                tty.setcbreak(fd, termios.TCSANOW)
                key = os.read(fd, 1).decode("ascii", "ignore")
                if key == "\x1b":
                    seq = b""
                    while len(seq) < 2 and select.select([fd], [], [], 0.1)[0]:
                        seq += os.read(fd, 1)
                    key = {b"[A": "up", b"[B": "down"}.get(seq, "cancel")
            finally:
                termios.tcsetattr(fd, termios.TCSANOW, before)
        if key in ("q", "Q", "\x04", "cancel"):
            raise SystemExit(130)
        if key in ("", "\r", "\n"):
            return print(index + 1)
        if key in [str(i + 1) for i in range(len(rows))]:
            return print(key)
        if key in ("up", "k"):
            index = (index - 1) % len(rows)
        if key in ("down", "j"):
            index = (index + 1) % len(rows)
        if live:
            terminal.write("\033[" + str(len(rows) + 3) + "A\033[J")



def gateway_defaults(config):
    gateway = config.get("x-mega-gateway", {})
    ports = gateway.get("ports", {})
    return {
        "GATEWAY_IMAGE": gateway.get("image", "nginx:stable-alpine"),
        "PREFERRED_WEB": str(ports.get("web", 8443)),
        "PREFERRED_GIT": str(ports.get("git", 9443)),
        "PREFERRED_S3": str(ports.get("objects", 10443)),
    }


def load_choices(config, mode):
    config = json.loads(Path(config).read_text())
    services = config["services"]
    values = gateway_defaults(config)
    values["IMAGE_MEGA2"] = services["mega2"]["image"]
    mega_env = env_of(services["mega2"])
    for feature in ("OCI", "ARTIFACTS"):
        values[f"{feature}_ENABLED"] = mega_env.get(f"MEGA_{feature}__ENABLED", "true").lower()
    if mode == "megaui":
        web = env_of(services["website-next"])
        fields = {"SITE_NAME": "MEGA_SITE_NAME", "GOOGLE_ID": "GOOGLE_CLIENT_ID",
                  "GOOGLE_SECRET": "GOOGLE_CLIENT_SECRET", "GITHUB_ID": "GITHUB_CLIENT_ID",
                  "GITHUB_SECRET": "GITHUB_CLIENT_SECRET", "EMAIL_PROVIDER": "EMAIL_PROVIDER",
                  "EMAIL_FROM": "EMAIL_DEFAULT_FROM", "SMTP_HOST": "SMTP_HOST", "SMTP_PORT": "SMTP_PORT",
                  "SMTP_USER": "SMTP_USER", "SMTP_PASS": "SMTP_PASS", "RESEND_KEY": "RESEND_API_KEY",
                  "ADMIN_EMAILS": "MEGAUI_SYSTEM_ADMIN_EMAILS", "AI_BASE": "AI_BASE_URL",
                  "AI_KEY": "AI_API_KEY", "AI_MODEL": "AI_MODEL"}
        values.update({k: web[v] for k, v in fields.items() if web.get(v)})
        for key, service in (("IMAGE_WEB", "website-next"), ("IMAGE_DBINIT", "website-db-init"),
                             ("IMAGE_COLLAB", "megaui-collab")):
            values[key] = services[service]["image"]
    else:
        values["ADMIN_LIST"] = env_of(services["mega2"]).get("MEGA_MONOREPO__ADMIN", "mega2")
    for key, value in values.items():
        sys.stdout.buffer.write(key.encode() + b"\0" + value.encode() + b"\0")


def main(argv):
    if not argv:
        return die(ui_text("缺少子命令", "Missing subcommand"))
    command = argv[0]
    if command == "choices":
        return load_choices(*argv[1:])
    if command == "menu":
        return menu(argv[1], argv[2], argv[3:])
    if command == "interface-ips":
        return interface_ips()
    if command == "validate-address":
        try:
            return validate_address(*argv[1:])
        except ValueError as error:
            return die(str(error))
    if command == "gateway":
        return gateway_overlay(*argv[1:])
    if command == "audit-bindings":
        return audit_bindings(argv[1])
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
    return die(ui_text("未知子命令", "Unknown subcommand"))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
PY
)

# Keep translations beside the original text. Only the selected string is printed.
ui_text() {
  if [[ "${MEGA2_DEPLOY_LANG:-zh}" == en ]]; then printf '%s' "$2"; else printf '%s' "$1"; fi
}

ui_line() {
  ui_text "$@"
  printf '\n'
}

usage() {
  if [[ "${MEGA2_DEPLOY_LANG:-}" != zh ]]; then
    cat <<'EN_HELP'
Usage: ./deploy-local.sh [megaui | storage-only | compose.yml | URL]
  Choose Simplified Chinese or English, configure the deployment, select access and confirm.
  --self-test          Run the built-in installer tests
  --self-test-gateway  Check Compose and TLS for all four stacks without an engine
  -h, --help           Show help
  MEGA2_DEPLOY_LANG    Preselect en or zh to skip the language menu
  MEGA2_COMPOSE_REF, MEGA2_COMPOSE_BASE_URL   Select the Compose download source
  MEGA2_DEPLOY_DIR     Deployment directory (default: ~/.mega2)
  MEGA2_DEPLOY_PULL_POLICY   always (default), missing, or never

EN_HELP
  fi
  [[ "${MEGA2_DEPLOY_LANG:-}" != en ]] || return 0
  cat <<'EOF'
用法：
  ./deploy-local.sh                      交互选择模式，自动按系统从网络下载对应 Compose 文件
  ./deploy-local.sh megaui|storage-only  按当前系统从网络下载指定模式的官方 Compose 文件
  ./deploy-local.sh <compose.yml|URL>    使用本地 Compose 文件，或从指定 http(s):// URL 下载
  ./deploy-local.sh --self-test          运行内置自测
  ./deploy-local.sh --self-test-gateway  校验四套网络配置与 TLS（无需 Docker daemon）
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
      MEGA2_DEPLOY_PULL_POLICY 镜像拉取策略 always（默认）、missing 或 never
  - macOS 安装带 .orb.local 的 OrbStack 栈，Linux 安装带 network_mode: host 的栈。
  - 默认仅本机访问。允许外部访问时仅发布 Nginx HTTPS，使用 IP 或指定域名及自动生成的私有 CA 证书。
EOF
}

die() {
  ui_line "错误：$1" "Error: $1" >&2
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

# Open terminal descriptors once so menus also work when the script arrives on stdin.
open_wizard_terminal() {
  if [[ -t 2 ]]; then exec 4>&2
  elif [[ -t 1 ]]; then exec 4>&1
  else exec 4>/dev/tty || die "$(ui_text "需要交互终端来运行安装向导。" "The installer requires an interactive terminal.")"; fi

  if [[ -t 0 ]]; then exec 3<&0
  elif python3 -c 'import os, fcntl, sys; sys.exit((fcntl.fcntl(4, fcntl.F_GETFL) & os.O_ACCMODE) != os.O_RDWR)'; then
    exec 3<&4
  else exec 3</dev/tty || die "$(ui_text "无法读取交互终端。" "Cannot read the interactive terminal.")"; fi
}

prompt_line() {
  printf '%s: ' "$1" >&4
  IFS= read -r PROMPT_REPLY <&3 || die "$(ui_text "无法读取输入" "Cannot read input.")"
  PROMPT_REPLY=${PROMPT_REPLY%$'\r'}
}

prompt_default() {
  local reply
  printf '%s [%s]: ' "$1" "$2" >&4
  IFS= read -r reply <&3 || die "$(ui_text "无法读取输入" "Cannot read input.")"
  reply=${reply%$'\r'}
  reply=$(trim "$reply")
  if [[ -z "$reply" ]]; then
    PROMPT_REPLY=$2
  else
    PROMPT_REPLY=$reply
  fi
}

prompt_secret() {
  printf '%s: ' "$1" >&4
  IFS= read -rs PROMPT_REPLY <&3 || die "$(ui_text "无法读取输入" "Cannot read input.")"
  printf '\n' >&4
  PROMPT_REPLY=${PROMPT_REPLY%$'\r'}
}

ask_yes() {
  local reply
  printf '%s [y/N]: ' "$1" >&4
  IFS= read -r reply <&3 || die "$(ui_text "无法读取输入" "Cannot read input.")"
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
    ui_line "镜像引用无效：${IMAGE_ERROR}" "Invalid image reference: ${IMAGE_ERROR}" >&4
  done
}

ask_megaui_images() {
  while true; do
    ui_line "MegaUI 的网页、数据库初始化和协作镜像使用同一个发布标签。" "The MegaUI web, database initialization and collaboration images share a release tag." >&4
    ui_line "回车保留当前镜像。输入标签可统一修改，也可输入「分别」逐个设置。" "Press Enter to keep the current images, enter a shared tag, or type separate to set them individually." >&4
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
    ui_line "共用标签不能包含 /、@ 或空格。请输入标签，或输入 分别。" "A shared tag cannot contain /, @ or spaces. Enter a tag or type separate." >&4
  done
}

ask_pair() {
  local id_var="$1" secret_var="$2" label="$3" id secret
  printf -v "$id_var" '%s' ""
  printf -v "$secret_var" '%s' ""
  if ! ask_yes "$(ui_text "启用 ${label} 登录？" "Enable ${label} sign-in?")"; then
    return
  fi
  while true; do
    prompt_line "${label} client id"
    id=$(trim "$PROMPT_REPLY")
    if [[ -n "$id" ]]; then
      break
    fi
    ui_line "client id 不能为空。" "Client ID is required." >&4
  done
  while true; do
    prompt_secret "${label} client secret"
    secret=$PROMPT_REPLY
    if [[ -n "$secret" ]]; then
      break
    fi
    ui_line "client secret 不能为空。" "Client secret is required." >&4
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
    prompt_default "$(ui_text "邮件方式 test、smtp 或 resend" "Email provider (test, smtp or resend)")" "test"
    case "$PROMPT_REPLY" in
      test|smtp|resend)
        EMAIL_PROVIDER=$PROMPT_REPLY
        break
        ;;
      *)
        ui_line "请输入 test、smtp 或 resend。" "Enter test, smtp or resend." >&4
        ;;
    esac
  done
  if [[ "$EMAIL_PROVIDER" == test ]]; then
    EMAIL_FROM="noreply@mega2-local.test"
    return
  fi
  if [[ "$EMAIL_PROVIDER" == smtp ]]; then
    while true; do
      prompt_line "$(ui_text "SMTP 主机" "SMTP host")"
      SMTP_HOST=$(trim "$PROMPT_REPLY")
      if [[ -n "$SMTP_HOST" ]]; then
        break
      fi
      ui_line "SMTP 主机不能为空。" "SMTP host is required." >&4
    done
    while true; do
      prompt_default "$(ui_text "SMTP 端口" "SMTP port")" "587"
      if valid_port "$PROMPT_REPLY" 1 65535; then
        SMTP_PORT=$PROMPT_REPLY
        break
      fi
      ui_line "端口需要是 1–65535 的整数。" "Enter an integer from 1 to 65535." >&4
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
        ui_line "已经填写了用户，密码不能为空。" "A password is required when an SMTP user is set." >&4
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
    ui_line "API key 不能为空。" "API key is required." >&4
  done
  prompt_default "$(ui_text "发件人" "Sender address")" "noreply@mega2-local.test"
  EMAIL_FROM=$PROMPT_REPLY
}

ask_site_name() {
  local value
  while true; do
    prompt_default "$(ui_text "项目名称（显示在 MegaUI 界面与浏览器标题栏）" "Project name (shown in MegaUI and the browser title)")" "$SITE_NAME"
    value=$(trim "$PROMPT_REPLY")
    if [[ -z "$value" ]]; then
      SITE_NAME="Mega"
      return
    fi
    if [[ ${#value} -gt 80 ]]; then
      ui_line "项目名称不能超过 80 个字符。" "Use at most 80 characters for the project name." >&4
      continue
    fi
    SITE_NAME=$value
    return
  done
}

ask_admin_emails() {
  while true; do
    prompt_line "$(ui_text "系统管理员邮箱，逗号分隔（使用此邮箱注册/登录将自动设为管理员，无需邮件激活；直接回车跳过）" "System administrator emails, comma-separated (these accounts become admins on sign-in without email activation; Enter to skip)")"
    if normalize_emails "$PROMPT_REPLY"; then
      ADMIN_EMAILS=$EMAIL_LIST
      return
    fi
    ui_line "邮箱名单无效：${EMAIL_ERROR}" "Invalid email list: ${EMAIL_ERROR}" >&4
  done
}

ask_ai() {
  AI_BASE=""
  AI_KEY=""
  AI_MODEL=""
  if ! ask_yes "$(ui_text "配置 AI（OpenAI 兼容接口）？" "Configure AI using an OpenAI-compatible API?")"; then
    return
  fi
  while true; do
    prompt_line "$(ui_text "AI base URL（http 或 https）" "AI base URL (http or https)")"
    AI_BASE=$(trim "$PROMPT_REPLY")
    if valid_http_url "$AI_BASE"; then
      break
    fi
    ui_line "地址需要以 http:// 或 https:// 开头。" "The address must begin with http:// or https://." >&4
  done
  while true; do
    prompt_secret "AI API key"
    AI_KEY=$PROMPT_REPLY
    if [[ -n "$AI_KEY" ]]; then
      break
    fi
    ui_line "API key 不能为空。" "API key is required." >&4
  done
  while true; do
    prompt_line "$(ui_text "模型名" "Model name")"
    AI_MODEL=$(trim "$PROMPT_REPLY")
    if [[ -n "$AI_MODEL" ]]; then
      break
    fi
    ui_line "模型名不能为空。" "A model name is required." >&4
  done
}

confirm_wipe() {
  ui_line "清空会删掉这个项目的数据库、对象存储和 mega2 仓库数据。" "Wiping deletes the database, object storage and Mega2 repository data for this project." >&4
  prompt_line "$(ui_text "输入 wipe 确认清空" "Type wipe to confirm deletion")"
  [[ "$(trim "$PROMPT_REPLY")" == wipe ]]
}

inspect_existing_project() {
  local ids labeled volume
  ids=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")
  RECREATE=0
  if [[ -n "$ids" ]]; then RECREATE=1; fi
  labeled=$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")
  VOLUME_ACTION=create
  if [[ -n "$labeled" ]]; then VOLUME_ACTION=keep; return; fi
  for volume in mega2-postgres mega2-redis mega2-rustfs mega2-data; do
    if docker volume inspect "${PROJECT}_$volume" >/dev/null 2>&1; then VOLUME_ACTION=keep; return; fi
  done
}

edit_volumes() {
  if [[ "$VOLUME_ACTION" == create ]]; then ui_line "首次安装将创建项目数据卷。" "The installer will create volumes for this new project." >&4; return; fi
  setup_menu "$(ui_text "已有数据卷" "Existing volumes")" 0 \
    "$(ui_text "保留现有数据" "Keep existing data")" \
    "$(ui_text "清空并重新初始化" "Wipe and reinitialize")"
  if [[ "$MENU_CHOICE" == 2 ]] && confirm_wipe; then
    VOLUME_ACTION=wipe
  else
    VOLUME_ACTION=keep
    ADMIN_LIST=$SAVED_ADMIN_LIST
  fi
}

ask_cedar_admins() {
  if [[ "$VOLUME_ACTION" == keep ]]; then
    ui_line "保留数据卷时沿用现有 Cedar 管理员。" "Keeping existing volumes also keeps the current Cedar administrators." >&4
    return
  fi
  while true; do
    prompt_default "$(ui_text "Cedar 初始写入管理员（逗号分隔）" "Initial Cedar write administrators (comma-separated)")" "$ADMIN_LIST"
    if normalize_admins "$PROMPT_REPLY"; then return; fi
    ui_line "名单无效：$ADMIN_ERROR" "Invalid list: $ADMIN_ERROR" >&4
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
        name=${name:-$(ui_text "未知进程" "unknown process")}
      fi
      LISTENER_INFO="${LISTENER_INFO}${pid} ${name}"$'\n'
    done < <(ss -H -ltnp "sport = :${port}" 2>/dev/null || true)
    return
  fi
  die "$(ui_text "无法检查端口占用：需要 lsof 或 ss。" "Checking port availability requires lsof or ss.")"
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
    blockers="$(ui_text "${blockers}${name:-进程 ${pid}} " "${blockers}${name:-process ${pid}} ")"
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
  local label="$1" reply
  while true; do
    printf "$(ui_text '%s 请输入新的空闲端口（1024–65535）：' '%s: enter an available port (1024–65535): ')" "$label" >&4
    IFS= read -r reply <&3 || die "$(ui_text "无法读取输入" "Cannot read input.")"
    reply=${reply%$'\r'}
    reply=$(trim "$reply")
    if [[ -z "$reply" ]]; then
      ui_line "必须输入一个端口。" "A port is required." >&4
      continue
    fi
    if ! valid_port "$reply"; then
      ui_line "端口需要是 1024–65535 的整数，不能有前导 0。" "Enter a port from 1024 to 65535 without leading zeros." >&4
      continue
    fi
    if port_taken "$reply"; then
      ui_line "端口 ${reply} 已经选过。" "Port ${reply} was already selected." >&4
      continue
    fi
    if ! port_is_available "$reply"; then
      ui_line "端口 ${reply} 已被占用（${PORT_BLOCKER}）。" "Port ${reply} is in use (${PORT_BLOCKER})." >&4
      continue
    fi
    printf '%s\n' "$reply"
    return
  done
}

choose_port() {
  local __var="$1" port="$2" label="$3" replacement
  if ! valid_port "$port"; then
    die "$(ui_text "${label} 在 Compose 文件里的端口 ${port} 不在 1024–65535。" "The Compose port ${port} for ${label} is outside 1024–65535.")"
  fi
  if port_taken "$port"; then
    ui_line "${label} 的端口 ${port} 已经分给本栈的另一个服务。" "Port ${port} for ${label} is assigned to another service in this stack." >&4
    replacement=$(ask_new_port "$label")
    port=$replacement
  elif ! port_is_available "$port"; then
    ui_line "${label} 的端口 ${port} 已被占用（${PORT_BLOCKER}）。" "Port ${port} for ${label} is in use (${PORT_BLOCKER})." >&4
    replacement=$(ask_new_port "$label")
    port=$replacement
  fi
  mark_taken "$port"
  printf -v "$__var" '%s' "$port"
}

assign_ports() {
  local text line role port source="$TMP_DIR/config.json"
  [[ ! -f "$TMP_DIR/previous.json" ]] || source="$TMP_DIR/previous.json"
  TAKEN_PORTS=" "
  load_our_runtime
  ui_line "正在检查端口。" "Checking port availability." >&4
  if ! text=$(run_py extract-ports "$source" "$PLATFORM" "$MODE" 2>"$TMP_DIR/extract.err"); then
    cat "$TMP_DIR/extract.err" >&2
    die "$(ui_text "无法从 Compose 文件读取端口。" "Cannot read ports from the Compose file.")"
  fi
  while IFS= read -r line; do
    [[ -z "$line" ]] && continue
    role=${line%% *}
    port=${line#* }
    case "$role" in
      mega2) choose_port PORT_MEGA2 "${PORT_MEGA2:-$port}" "mega2 API" ;;
      web) choose_port PORT_WEB "${PORT_WEB:-$port}" "$(ui_text "网页" "Web")" ;;
      collab) choose_port PORT_COLLAB "${PORT_COLLAB:-$port}" "$(ui_text "协作" "Collaboration")" ;;
      postgres) choose_port PORT_POSTGRES "${PORT_POSTGRES:-$port}" "Postgres" ;;
      redis) choose_port PORT_REDIS "${PORT_REDIS:-$port}" "Redis" ;;
      rustfs) choose_port PORT_RUSTFS "${PORT_RUSTFS:-$port}" "RustFS" ;;
      *) die "$(ui_text "无法识别的端口角色：${role}" "Unknown port role: ${role}")" ;;
    esac
  done <<< "$text"
  if [[ -z "${PORT_MEGA2:-}" ]]; then
    die "$(ui_text "Compose 文件里没有 mega2 端口。" "The Compose file has no Mega2 port.")"
  fi
}

print_details() {
  {
    ui_line "配置明细" "Configuration details"
    ui_line "  项目：${PROJECT}" "  Project: ${PROJECT}"
    ui_line "  文件：${DISPLAY_COMPOSE_FILE:-${COMPOSE_FILE}}" "  File: ${DISPLAY_COMPOSE_FILE:-${COMPOSE_FILE}}"
    ui_line "  覆盖：${OVERRIDE_FILE}" "  Override: ${OVERRIDE_FILE}"
    if [[ "$HOST_OS" == macos ]]; then
      ui_line "  系统：macOS（OrbStack）" "  Platform: macOS (OrbStack)"
    else
      ui_line "  系统：Linux" "  Platform: Linux"
    fi
    if [[ "$MODE" == megaui ]]; then
      ui_line "  模式：MegaUI" "  Mode: MegaUI"
      ui_line "  mega2 镜像：${IMAGE_MEGA2}" "  Mega2 image: ${IMAGE_MEGA2}"
      ui_line "  网页镜像：${IMAGE_WEB}" "  Web image: ${IMAGE_WEB}"
      ui_line "  数据库初始化镜像：${IMAGE_DBINIT}" "  Database initialization image: ${IMAGE_DBINIT}"
      ui_line "  协作镜像：${IMAGE_COLLAB}" "  Collaboration image: ${IMAGE_COLLAB}"
    else
      ui_line "  模式：storage-only" "  Mode: storage-only"
      ui_line "  mega2 镜像：${IMAGE_MEGA2}" "  Mega2 image: ${IMAGE_MEGA2}"
    fi
    case "$VOLUME_ACTION" in
      create) ui_line "  数据卷：新建" "  Volumes: create" ;;
      keep) ui_line "  数据卷：保留" "  Volumes: keep" ;;
      wipe) ui_line "  数据卷：清空后重建" "  Volumes: wipe and recreate" ;;
    esac
    ui_line "  mega2 端口：${PORT_MEGA2}" "  Mega2 port: ${PORT_MEGA2}"
    if [[ "$MODE" == megaui ]]; then
      ui_line "  网页端口：${PORT_WEB}" "  Web port: ${PORT_WEB}"
      ui_line "  协作端口：${PORT_COLLAB}" "  Collaboration port: ${PORT_COLLAB}"
    fi
    if [[ "$PLATFORM" == linux ]]; then
      ui_line "  Postgres 端口：${PORT_POSTGRES}" "  Postgres port: ${PORT_POSTGRES}"
      ui_line "  Redis 端口：${PORT_REDIS}" "  Redis port: ${PORT_REDIS}"
      ui_line "  RustFS 端口：${PORT_RUSTFS}" "  RustFS port: ${PORT_RUSTFS}"
    fi
    if [[ "$MODE" == storage ]]; then
      ui_line "  Cedar 写入管理员：${ADMIN_LIST}" "  Cedar write administrators: ${ADMIN_LIST}"
    else
      ui_line "  项目名称：${SITE_NAME:-Mega}" "  Project name: ${SITE_NAME:-Mega}"
      if [[ -n "$GOOGLE_ID" ]]; then
        ui_line "  Google：已设置" "  Google: configured"
      else
        ui_line "  Google：未设置" "  Google: not configured"
      fi
      if [[ -n "$GITHUB_ID" ]]; then
        ui_line "  GitHub：已设置" "  GitHub: configured"
      else
        ui_line "  GitHub：未设置" "  GitHub: not configured"
      fi
      if [[ "$EMAIL_PROVIDER" == smtp ]]; then
        ui_line "  邮件：smtp ${SMTP_HOST}:${SMTP_PORT}，发件人 ${EMAIL_FROM}" "  Email: smtp ${SMTP_HOST}:${SMTP_PORT}, sender ${EMAIL_FROM}"
      else
        ui_line "  邮件：${EMAIL_PROVIDER}，发件人 ${EMAIL_FROM}" "  Email: ${EMAIL_PROVIDER}, sender ${EMAIL_FROM}"
      fi
      if [[ -n "$ADMIN_EMAILS" ]]; then
        ui_line "  系统管理员邮箱（自动设为管理员，无需邮件激活）：${ADMIN_EMAILS}" "  System administrator emails (no email activation required): ${ADMIN_EMAILS}"
      else
        ui_line "  系统管理员邮箱：未设置（后续新增管理员需邮件验证激活）" "  System administrator emails: none (new administrators require email verification)"
      fi
      if [[ -n "$AI_BASE" ]]; then
        ui_line "  AI：已设置，模型 ${AI_MODEL}" "  AI: configured, model ${AI_MODEL}"
      else
        ui_line "  AI：未设置" "  AI: not configured"
      fi
    fi
    ui_line "  镜像拉取策略：$DEPLOY_PULL_POLICY" "  Image pull policy: $DEPLOY_PULL_POLICY"
    if [[ "$ACCESS" == external ]]; then
      ui_line "  网关镜像：$GATEWAY_IMAGE" "  Gateway image: $GATEWAY_IMAGE"
      ui_line "  访问范围：其他设备，仅 Nginx 监听 $BIND_IP" "  Access: other devices, only Nginx listens on $BIND_IP"
      [[ -z "$GW_WEB" ]] || ui_line "  网页：https://${DOMAIN:-$BIND_IP}:$GW_WEB/en/signin" "  Web: https://${DOMAIN:-$BIND_IP}:$GW_WEB/en/signin"
      echo "  Git/API: https://${DOMAIN:-$BIND_IP}:$GW_GIT"
      ui_line "  对象 API：https://${DOMAIN:-$BIND_IP}:$GW_S3" "  Object API: https://${DOMAIN:-$BIND_IP}:$GW_S3"
      ui_line "  TLS：本地 CA 签发 · 客户端需导入 CA" "  TLS: clients must trust the local CA"
      if [[ "$MODE" == storage ]]; then ui_line "  写入：trunk + token" "  Writes: trunk with token"; else ui_line "  写入：review + 用户授权" "  Writes: review with user authorization"; fi
    else
      ui_line "  访问范围：仅此设备" "  Access: this device only"
    fi
  } >&4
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
  if [[ -n "${ACTIVE_GATEWAY:-}" ]]; then cmd+=(-f "$ACTIVE_GATEWAY"); fi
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
  if [[ -n "${ACTIVE_GATEWAY:-}" ]]; then printf ' -f %q' "$ACTIVE_GATEWAY"; fi
  printf ' logs %s\n' "$1"
}

check_health() {
  local url="$1" service="$2"
  if ! curl --noproxy '*' -fsS --max-time 15 "$url" >/dev/null; then
    ui_line "健康检查失败：${url}" "Health check failed: ${url}" >&2
    ui_line "查看日志：" "View logs:" >&2
    logs_cmd "$service" >&2
    exit 1
  fi
}

reset_builder_env() {
  DL_PLATFORM=$PLATFORM
  DL_MODE=$MODE
  DL_ARTIFACTS_ENABLED=$ARTIFACTS_ENABLED
  DL_OCI_ENABLED=$OCI_ENABLED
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
    export DL_PLATFORM DL_MODE DL_ARTIFACTS_ENABLED DL_OCI_ENABLED DL_IMAGE_MEGA2 DL_IMAGE_WEB DL_IMAGE_DBINIT DL_IMAGE_COLLAB \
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
  (umask 077; mkdir -p "$GATEWAY_DIR"; touch "$GATEWAY_DIR/install.lock")
  exec 8>>"$GATEWAY_DIR/install.lock"
  python3 -c 'import fcntl; fcntl.flock(8, fcntl.LOCK_EX | fcntl.LOCK_NB)' 8>&8 \
    || die "$(ui_text "此项目的另一次安装仍在执行。" "Another installation is running for this project.")"
  EXTRA_COMPOSE_FILE=""
  USE_OVERRIDE=0
  reset_builder_env
  if ! result=$(run_builder "$TMP_DIR/config.json" "$TMP_DIR/override.yml" 2>"$TMP_DIR/build.err"); then
    cat "$TMP_DIR/build.err" >&2
    die "$(ui_text "生成覆盖文件失败。未启动，也未删除数据卷。" "Could not generate the override. Services were not started and volumes were preserved.")"
  fi
  if [[ "$result" == changed ]]; then
    EXTRA_COMPOSE_FILE="$TMP_DIR/override.yml"
    if ! docker_compose config --quiet; then
      die "$(ui_text "覆盖文件没有通过 docker compose config。未启动，也未删除数据卷。" "Compose rejected the override. Services were not started and volumes were preserved.")"
    fi
  elif [[ "$result" != unchanged ]]; then
    die "$(ui_text "生成覆盖文件时返回了无法识别的结果。未启动，也未删除数据卷。" "Unexpected override result. Services were not started and volumes were preserved.")"
  fi
  if [[ "$ACCESS" == external ]]; then
    docker_compose config --format json >"$TMP_DIR/effective.json"
    run_py gateway "$TMP_DIR/effective.json" "$TMP_DIR/gateway.json" "$GATEWAY_DIR" \
      "$BIND_IP" "$DOMAIN" "$GW_WEB" "$GW_GIT" "$GW_S3"
    ACTIVE_GATEWAY="$TMP_DIR/gateway.json"
  fi
  docker_compose config --format json >"$TMP_DIR/final.json"
  run_py audit-bindings "$TMP_DIR/final.json" || die "$(ui_text "服务有旁路监听，已停止。" "A service has an unintended listener. Installation stopped.")"
  remove_our_gateway || die "$(ui_text "无法关闭本项目的旧外部入口。" "Could not shut down the previous gateway for this project.")"
  if [[ "${DOWNLOADED_COMPOSE:-0}" == 1 ]]; then
    mkdir -p "$STATE_DIR"
    cp "$COMPOSE_FILE" "${FINAL_COMPOSE_FILE}.tmp.$$"
    mv -f "${FINAL_COMPOSE_FILE}.tmp.$$" "$FINAL_COMPOSE_FILE"
    COMPOSE_FILE=$FINAL_COMPOSE_FILE
    COMPOSE_DIR=$STATE_DIR
  fi
  if [[ "$result" == changed ]]; then
    (umask 077; mkdir -p "$GATEWAY_DIR")
    chmod 700 "$STATE_DIR/secrets" "$GATEWAY_DIR"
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
      rm "$OVERRIDE_FILE" || die "$(ui_text "无法删除旧的 ${OVERRIDE_FILE}。已停止，未改动容器。" "Could not remove the old ${OVERRIDE_FILE}. Containers were left unchanged.")"
    fi
  fi
  if [[ "$ACCESS" == external ]]; then
    (umask 077; cp "$ACTIVE_GATEWAY" "$GATEWAY_DIR/gateway.json.tmp.$$")
    mv "$GATEWAY_DIR/gateway.json.tmp.$$" "$GATEWAY_DIR/gateway.json"
    ACTIVE_GATEWAY="$GATEWAY_DIR/gateway.json"
  elif [[ -f "$GATEWAY_DIR/gateway.json" ]]; then
    rm "$GATEWAY_DIR/gateway.json"
  fi
  if [[ "$VOLUME_ACTION" == wipe ]]; then
    ui_line "正在清空数据卷。" "Wiping volumes." >&4
    if ! docker_compose down -v; then
      die "$(ui_text "清空数据卷失败，没有执行启动。" "Could not wipe volumes. Startup canceled.")"
    fi
  fi
  ui_line "正在启动服务（镜像策略：${DEPLOY_PULL_POLICY}）。" "Starting services (image pull policy: ${DEPLOY_PULL_POLICY})." >&4
  up_args=(up -d --wait --pull "$DEPLOY_PULL_POLICY")
  if [[ "$RECREATE" == 1 && "$VOLUME_ACTION" != wipe ]]; then
    up_args+=(--force-recreate)
  fi
  # Keep TLS ingress closed until the private services and capabilities pass.
  if [[ "$ACCESS" == external ]]; then
    up_args+=(postgres redis rustfs rustfs-init mega2)
    if [[ "$MODE" == megaui ]]; then up_args+=(website-db-init megaui-collab website-next); fi
  fi
  if ! docker_compose "${up_args[@]}"; then
    ui_line "启动失败。" "Startup failed." >&2
    ui_line "查看日志：" "View logs:" >&2
    logs_cmd mega2 >&2
    if [[ "$MODE" == megaui ]]; then
      logs_cmd website-next >&2
      logs_cmd megaui-collab >&2
    fi
    exit 1
  fi
  if ! curl --noproxy '*' -fsS --max-time 15 "http://127.0.0.1:${PORT_MEGA2}/api/openapi.json" |
    python3 -c 'import json, sys
paths = json.load(sys.stdin)["paths"]
enabled = any(p.startswith("/api/v1/repos/{repo}/artifacts/") for p in paths)
sys.exit(enabled != (sys.argv[1] == "true"))' "$ARTIFACTS_ENABLED"; then
    logs_cmd mega2 >&2
    if [[ "$ARTIFACTS_ENABLED" == false ]]; then
      docker_compose stop mega2 || die "$(ui_text "无法验证制品 API 已关闭，且停止 Mega2 失败。" "Could not verify the artifact API was disabled or stop Mega2.")"
      die "$(ui_text "无法验证制品 API 已关闭，已停止 Mega2 并保留数据卷。请选用支持 Artifact 开关的镜像。" "Could not verify the artifact API was disabled. Mega2 was stopped and volumes were preserved. Select an image that supports the Artifact setting.")"
    fi
    die "$(ui_text "无法验证 Artifact 存储已启用。请检查 Mega2 服务与镜像。" "Could not verify artifact storage is enabled. Check the Mega2 service and image.")"
  fi
  if [[ "$MODE" == megaui ]]; then
    check_health "http://127.0.0.1:${PORT_WEB}/api/health" website-next
    check_health "http://127.0.0.1:${PORT_COLLAB}/health" megaui-collab
  fi
  if [[ "$ACCESS" == external ]]; then start_gateway; fi
  ui_line "已启动。" "Services started."
  echo "Compose  ${COMPOSE_FILE}"
  if [[ "$USE_OVERRIDE" == 1 ]]; then
    ui_line "覆盖文件  ${OVERRIDE_FILE}" "Override  ${OVERRIDE_FILE}"
  fi
  echo "mega2  http://127.0.0.1:${PORT_MEGA2}"
  if [[ "$MODE" == megaui ]]; then
    ui_line "网页    http://127.0.0.1:${PORT_WEB}" "Web    http://127.0.0.1:${PORT_WEB}"
    ui_line "协作    ws://127.0.0.1:${PORT_COLLAB}" "Collaboration    ws://127.0.0.1:${PORT_COLLAB}"
  fi
}

check_host() {
  case "$(uname -s)" in
    Darwin) HOST_OS=macos ;;
    Linux) HOST_OS=linux ;;
    *) die "$(ui_text "只支持在 macOS 或 Linux 上安装。" "The installer supports macOS and Linux.")" ;;
  esac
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
  local docker_error
  if ! docker_error=$(docker version --format '{{.Server.Version}}' 2>&1); then
    printf '%s\n' "$docker_error" >&2
    case "$docker_error" in
      *"permission denied"*|*"operation not permitted"*)
        die "$(ui_text "当前进程没有访问 Docker API 的权限。请检查当前 Docker context 和 socket 访问权限。" "Access to the Docker API was denied. Check your Docker context and socket permissions.")" ;;
      *) die "$(ui_text "无法连接当前 Docker context 的引擎。请检查 context、socket 和引擎状态。" "Cannot connect to the Docker engine. Check the context, socket and engine status.")" ;;
    esac
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    die "$(ui_text "需要 python3 来读取 Compose 配置并生成覆盖文件。" "Python 3 is required to read Compose configuration and generate overrides.")"
  fi
  if ! command -v curl >/dev/null 2>&1; then
    die "$(ui_text "需要 curl 来下载 Compose 文件和做启动后的健康检查。" "curl is required to download Compose files and run health checks.")"
  fi
  if ! command -v lsof >/dev/null 2>&1 && ! command -v ss >/dev/null 2>&1; then
    die "$(ui_text "无法检查端口占用：需要 lsof 或 ss。" "Checking port availability requires lsof or ss.")"
  fi
}

resolve_state_dir() {
  local raw="${MEGA2_DEPLOY_DIR:-}"
  if [[ -z "$raw" ]]; then
    if [[ -z "${HOME:-}" ]]; then
      die "$(ui_text "未设置 HOME 环境变量，无法确定 ~/.mega2 目录。可设置 MEGA2_DEPLOY_DIR 指定保存目录。" "HOME is unset. Set MEGA2_DEPLOY_DIR to choose a deployment directory.")"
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
  local status
  if MENU_CHOICE=$(run_py menu "$@" <&3 2>&4); then return; else status=$?; fi
  if [[ "$status" == 130 ]]; then quit_clean "$(ui_text "已退出安装。" "Installer exited.")"; fi
  die "$(ui_text "无法读取终端菜单。" "Cannot read the terminal menu.")"
}

ask_access() {
  local addresses primary default_choice=0
  [[ "${ACCESS:-local}" != external ]] || default_choice=1
  setup_menu "$(ui_text "哪些设备可以连接？" "Which devices can connect?")" "$default_choice" \
    "$(ui_text "仅此设备 · 回环地址" "This device only · loopback")" \
    "$(ui_text "其他设备 · Nginx HTTPS" "Other devices · Nginx HTTPS")" \
    "$(ui_text "返回部署内容" "Back to deployment settings")"
  if [[ "$MENU_CHOICE" == 3 ]]; then WIZARD_STEP=1; return; fi
  if [[ "$MENU_CHOICE" == 1 ]]; then ACCESS=local; WIZARD_STEP=3; return; fi
  ACCESS=external
  command -v openssl >/dev/null || die "$(ui_text "启用 HTTPS 需要 OpenSSL。" "HTTPS requires OpenSSL.")"
  addresses=$(run_py interface-ips) || die "$(ui_text "无法读取网卡地址。Linux 需要 iproute2。" "Cannot read interface addresses. Linux requires iproute2.")"
  if [[ -z "$addresses" ]]; then ui_line "没有可用网卡，可选择仅此设备。" "No usable interface was found. Choose this device only." >&4; return; fi
  primary=${addresses%%$'\n'*}
  if ! grep -Fxq -- "${BIND_IP:-}" <<< "$addresses"; then BIND_IP=$primary; fi
  printf "$(ui_text '  可用网卡 IP\n%s\n' '  Available interface addresses\n%s\n')" "$addresses" >&4
  while true; do
    prompt_default "$(ui_text "Nginx 监听哪一个本机 IPv4 地址" "Local IPv4 address for Nginx")" "${BIND_IP:-$primary}"
    BIND_IP=$PROMPT_REPLY
    if grep -Fxq -- "$BIND_IP" <<< "$addresses"; then break; fi
    ui_line "请选择上面列出的本机地址。" "Choose a local address from the list." >&4
  done
  while true; do
    prompt_default "$(ui_text "访问域名（- 使用 IP；如填写，请解析到 ${BIND_IP}）" "Domain name (- to use the IP; otherwise point the name to ${BIND_IP})")" "${DOMAIN:--}"
    DOMAIN=$PROMPT_REPLY
    [[ "$DOMAIN" != "-" ]] || DOMAIN=""
    if run_py validate-address "$BIND_IP" "$DOMAIN"; then break; fi
  done
  if ask_yes "$(ui_text "自定义 Nginx 对外端口？" "Customize external Nginx ports?")"; then
    if [[ "$MODE" == megaui ]]; then ask_tls_port PREFERRED_WEB "$(ui_text "网页 HTTPS" "Web HTTPS")" 8443; fi
    ask_tls_port PREFERRED_GIT "Git/API HTTPS" 9443
    ask_tls_port PREFERRED_S3 "$(ui_text "对象 HTTPS" "Object HTTPS")" 10443
  fi
  ui_line "  安装时自动签发本地 CA 证书。其他设备首次使用时需信任该 CA。" "  The installer issues a local CA certificate. Other devices must trust it before connecting." >&4
  WIZARD_STEP=3
}

ask_tls_port() {
  local name="$1" label="$2" fallback="$3"
  while true; do
    prompt_default "$label" "${!name:-$fallback}"
    if valid_port "$PROMPT_REPLY"; then printf -v "$name" '%s' "$PROMPT_REPLY"; return; fi
    ui_line "请输入 1024–65535 范围内的端口。" "Enter a port from 1024 to 65535." >&4
  done
}

choose_gateway_ports() {
  GW_WEB=""
  if [[ "$MODE" == megaui ]]; then
    choose_port GW_WEB "$PREFERRED_WEB" "$(ui_text "Nginx 网页 HTTPS" "Nginx web HTTPS")"
    PREFERRED_WEB=$GW_WEB
  fi
  choose_port GW_GIT "$PREFERRED_GIT" "Nginx Git HTTPS"
  choose_port GW_S3 "$PREFERRED_S3" "$(ui_text "Nginx 对象 API HTTPS" "Nginx object API HTTPS")"
  PREFERRED_GIT=$GW_GIT
  PREFERRED_S3=$GW_S3
}

remove_our_gateway() {
  local ids id
  ids=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT" \
    --filter 'label=com.docker.compose.service=nginx' --filter 'label=ai.gitmega.deploy-local.gateway=1') || return 1
  for id in $ids; do docker rm -f "$id" >/dev/null || return 1; done
}

start_gateway() {
  local host="${DOMAIN:-$BIND_IP}" port path capability
  if [[ "$MODE" == megaui ]]; then
    capability=$(curl --noproxy '*' -fsS --max-time 10 "http://127.0.0.1:$PORT_COLLAB/health")
    if ! python3 -c 'import json,sys;sys.exit(json.load(sys.stdin).get("documentAccess") != "website")' <<< "$capability"; then
      die "$(ui_text "协作镜像缺少文档权限回调。请使用包含该功能的 MegaUI 镜像版本。" "The collaboration image lacks the document authorization callback. Select a MegaUI image that supports it.")"
    fi
    capability=$(curl --noproxy '*' -fsS --max-time 15 "http://127.0.0.1:$PORT_WEB/en/signin")
    if [[ "$capability" != *'data-collab-url="/collab"'* ]]; then
      die "$(ui_text "网页镜像缺少同源 WebSocket 配置，请更新网页镜像。" "The web image lacks same-origin WebSocket configuration. Update the web image.")"
    fi
  fi
  docker_compose run --rm --no-deps --pull "$DEPLOY_PULL_POLICY" nginx nginx -t || die "$(ui_text "Nginx 配置未通过校验，入口仍然关闭。" "Nginx configuration validation failed. The gateway remains closed.")"
  if ! docker_compose up -d --no-deps --wait --pull never nginx; then
    remove_our_gateway
    die "$(ui_text "Nginx 启动失败。" "Nginx failed to start.")"
  fi
  for port in $GW_WEB "$GW_GIT" "$GW_S3"; do
    if [[ "$port" == "$GW_WEB" ]]; then path=/api/health
    elif [[ "$port" == "$GW_GIT" ]]; then path=/api/openapi.json
    else path=/_mega_gateway_health
    fi
    if ! curl --noproxy '*' -fsS --max-time 15 --cacert "$GATEWAY_DIR/ca/ca.crt" \
        --resolve "$host:$port:$BIND_IP" "https://$host:$port$path" >/dev/null; then
      remove_our_gateway
      die "$(ui_text "HTTPS 检查失败，已关闭本项目入口。" "HTTPS verification failed. The gateway for this project was closed.")"
    fi
  done
  [[ -z "$GW_WEB" ]] || ui_line "网页    https://$host:$GW_WEB/en/signin" "Web    https://$host:$GW_WEB/en/signin"
  echo "Git/API https://$host:$GW_GIT"
  ui_line "对象    https://$host:$GW_S3" "Objects    https://$host:$GW_S3"
  ui_line "客户端信任此 CA 公钥证书：$GATEWAY_DIR/ca/ca.crt" "CA certificate for clients: $GATEWAY_DIR/ca/ca.crt"
  openssl x509 -in "$GATEWAY_DIR/ca/ca.crt" -noout -sha256 -fingerprint
  if [[ "$MODE" == storage ]]; then ui_line "Git 写入令牌文件：$GATEWAY_DIR/push-token" "Git write token file: $GATEWAY_DIR/push-token"; fi
}

ask_deploy_mode() {
  local selected=0
  [[ "${MODE:-}" != storage ]] || selected=1
  setup_menu "$(ui_text "选择部署内容" "Choose what to deploy")" "$selected" \
    "$(ui_text "MegaUI 工作区 · 代码、评审与文档" "MegaUI workspace · code, reviews and documents")" \
    "$(ui_text "Git 存储 · Git、LFS 与制品" "Git storage · Git, LFS and artifacts")"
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
    *.yml|*.yaml) ;;
    *) return 1 ;;
  esac
  URL_BASENAME=$base
}

download_compose_file() {
  local url="$1" dest="$2" err_file="${TMP_DIR}/download.err"
  ui_line "正在下载 Compose 文件：${url}" "Downloading Compose file: ${url}" >&2
  if ! curl -fsSL --connect-timeout 15 --max-time 60 -o "$dest" "$url" 2>"$err_file"; then
    if [[ -s "$err_file" ]]; then
      cat "$err_file" >&2
    fi
    rm -f "$dest"
    die "$(ui_text "下载 Compose 文件失败：${url}。请检查网络，或设置 MEGA2_COMPOSE_BASE_URL 切换下载源，或直接传入本地 .yml 文件路径。" "Could not download ${url}. Check the network, change MEGA2_COMPOSE_BASE_URL or supply a local .yml file.")"
  fi
  if [[ ! -s "$dest" ]]; then
    rm -f "$dest"
    die "$(ui_text "下载的 Compose 文件为空：${url}" "The downloaded Compose file is empty: ${url}")"
  fi
}

resolve_compose_file() {
  local arg="${1:-}" dir url filename dest
  DOWNLOADED_COMPOSE=0
  COMPOSE_SOURCE_URL=""
  FINAL_COMPOSE_FILE=""
  DISPLAY_COMPOSE_FILE=""

  if classify_mode_name "$arg"; then
    official_compose_filename "$HOST_OS" "$CHOSEN_MODE" || die "$(ui_text "无法为 ${HOST_OS}/${CHOSEN_MODE} 匹配官方 Compose 文件。" "No official Compose file matches ${HOST_OS}/${CHOSEN_MODE}.")"
    compose_base_url
    filename=$OFFICIAL_COMPOSE_NAME
    url="${COMPOSE_BASE_URL}/${filename}"
    dest="${TMP_DIR}/${filename}"
    download_compose_file "$url" "$dest"
    DOWNLOADED_COMPOSE=1
    COMPOSE_SOURCE_URL=$url
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  if [[ "$arg" == http://* || "$arg" == https://* ]]; then
    if ! url_compose_basename "$arg"; then
      die "$(ui_text "URL 无效，必须是以 .yml 或 .yaml 结尾的合法 http(s) 地址：$arg" "Invalid URL: $arg. Use an HTTP(S) URL ending in .yml or .yaml.")"
    fi
    filename=$URL_BASENAME
    dest="${TMP_DIR}/${filename}"
    download_compose_file "$arg" "$dest"
    DOWNLOADED_COMPOSE=1
    COMPOSE_SOURCE_URL=$arg
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  if [[ -f "$arg" ]]; then
    case "$arg" in
      *.yml|*.yaml) ;;
      *) die "$(ui_text "参数必须是以 .yml 或 .yaml 结尾的 Compose 文件。" "Supply a Compose file ending in .yml or .yaml.")" ;;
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
    COMPOSE_FILE=$dest
    COMPOSE_DIR=$TMP_DIR
    FINAL_COMPOSE_FILE="${STATE_DIR}/${filename}"
    DISPLAY_COMPOSE_FILE=$FINAL_COMPOSE_FILE
    return 0
  fi

  die "$(ui_text "找不到文件：${arg}（也可不传参数交互下载，或传入 megaui / storage-only / http(s)://...yml）" "File not found: ${arg}. Omit the argument for interactive download, or supply megaui, storage-only or an HTTP(S) Compose URL.")"
}

load_rendered_config() {
  local parsed
  PROJECT=""
  EXTRA_COMPOSE_FILE=""
  if ! docker_compose config --quiet; then
    die "$(ui_text "docker compose config 没有通过。未写入文件，也未启动。" "docker compose config failed before startup. No files were written.")"
  fi
  if ! docker_compose config --format json >"$TMP_DIR/config.json"; then
    die "$(ui_text "无法读取 Compose 配置。未写入文件，也未启动。" "Could not read Compose configuration before startup. No files were written.")"
  fi
  if ! parsed=$(run_py parse-config "$TMP_DIR/config.json"); then
    die "$(ui_text "无法解析 Compose 配置。未写入文件，也未启动。" "Could not parse Compose configuration before startup. No files were written.")"
  fi
  {
    IFS= read -r RENDERED_NAME
    IFS= read -r SERVICES
  } <<< "$parsed"
  if [[ -z "$RENDERED_NAME" ]]; then
    die "$(ui_text "Compose 配置里没有项目名。未写入文件，也未启动。" "Compose project name is missing. No files were written or services started.")"
  fi
  if ! source_name_of_file "$COMPOSE_FILE"; then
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
}

gateway_self_test() {
  local root="$1" platform mode file settings json out state cert first_ca second_ca
  local sample_ip=192.0.2.24
  require_python
  make_tmp
  trap cleanup_tmp EXIT
  for platform in macos-orbstack linux; do
    for mode in storage-only megaui; do
      file="$root/$platform-$mode-compose.yml"
      state="$TMP_DIR/$platform-$mode"
      settings="$TMP_DIR/base.json"; json="$TMP_DIR/nginx.json"; out="$TMP_DIR/merged.json"
      docker compose -f "$file" config --format json >"$settings"
      run_py audit-bindings "$settings"
      run_py gateway "$settings" "$json" "$state" "$sample_ip" mega.example.test 8443 9443 10443 2>"$TMP_DIR/ssl.err" || {
        cat "$TMP_DIR/ssl.err" >&2; fail "TLS gateway: $platform $mode";
      }
      docker compose -f "$file" -f "$json" config --format json >"$out"
      run_py audit-bindings "$out"
      python3 - "$out" "$mode" "$platform" "$sample_ip" <<'PY_GATE'
import json, sys
from pathlib import Path
services = json.load(open(sys.argv[1]))["services"]
nginx = services["nginx"]
config = Path(nginx["volumes"][0]["source"]).read_text()
assert "ssl_certificate_key" in config and "location = /_mega_gateway_health" in config
assert all("/ca/" not in mount["source"] for mount in nginx["volumes"])
assert services["mega2"]["environment"]["MEGA_HTTP__PUBLIC_BASE_URL"] == "https://mega.example.test:9443"
if sys.argv[3] == "linux":
    assert "listen " + sys.argv[4] + ":9443 ssl" in config
else:
    assert all(p["host_ip"] == sys.argv[4] for p in nginx["ports"])
if sys.argv[2] == "megaui":
    assert services["website-next"]["environment"]["MEGA_COLLAB_BROWSER_URL"] == "/collab"
    assert services["website-next"]["environment"]["MEGA2_OCI_PUBLIC_URL"] == "https://mega.example.test:9443"
    assert services["megaui-collab"]["environment"]["MEGA_COLLAB_DEV_ALLOW_AUTHENTICATED"] == "0"
    assert "proxy_set_header Upgrade" in config
else:
    assert services["mega2"]["environment"]["MEGA_GIT__PUSH_AUTH"] == "token"
PY_GATE
      cert=$(find "$state" -name server.crt)
      openssl verify -CAfile "$state/ca/ca.crt" "$cert" >/dev/null
      openssl x509 -in "$cert" -noout -text >"$TMP_DIR/cert.txt"
      grep -F "DNS:mega.example.test" "$TMP_DIR/cert.txt" >/dev/null
      grep -F "IP Address:$sample_ip" "$TMP_DIR/cert.txt" >/dev/null
      ok "loopback + nginx TLS: $platform $mode"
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
    ui_line "skip compose download resolution (curl 不在 PATH)" "skip compose download resolution (curl is not on PATH)"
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
    ui_line "skip compose-override (docker compose 不在 PATH)" "skip compose-override (docker compose is not on PATH)"
  fi
  ok "self-test passed"
}

prepare_deployment() {
  rm -f "$TMP_DIR/previous.json"
  PORT_MEGA2=""; PORT_WEB=""; PORT_COLLAB=""
  PORT_POSTGRES=""; PORT_REDIS=""; PORT_RUSTFS=""
  resolve_compose_file "${1:-}"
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
  if ! cedar_is_off "$COMPOSE_FILE"; then
    die "$(ui_text "这个 Compose 文件把 MEGA_CEDAR__ENFORCEMENT 设成了 ${CEDAR_BAD}。本机安装只接受 off。" "The Compose file sets MEGA_CEDAR__ENFORCEMENT to ${CEDAR_BAD}. Local installation requires off.")"
  fi
  load_rendered_config

  GATEWAY_DIR="$STATE_DIR/secrets/$PROJECT"
  OVERRIDE_FILE="$GATEWAY_DIR/deploy-local.compose.yml"
  ACTIVE_GATEWAY=""
  ACCESS=local
  BIND_IP=""
  DOMAIN=""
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

  inspect_existing_project
  IMAGE_MEGA2=genedna/mega2:latest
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
    container=$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT" | sed -n '1p')
    previous_files=$(docker inspect -f '{{ index .Config.Labels "com.docker.compose.project.config_files" }}' "$container")
    case ",$previous_files," in
      *",$STATE_DIR/secrets/deploy-local.compose.yml,"*) saved_settings="$STATE_DIR/secrets/deploy-local.compose.yml" ;;
    esac
  fi
  local settings_json="$TMP_DIR/config.json"
  if [[ -f "$saved_settings" ]]; then
    EXTRA_COMPOSE_FILE="$saved_settings" docker_compose config --format json >"$TMP_DIR/previous.json"
    settings_json="$TMP_DIR/previous.json"
  fi
  run_py choices "$settings_json" "$MODE" >"$TMP_DIR/choices"
  while IFS= read -r -d '' key && IFS= read -r -d '' value; do printf -v "$key" '%s' "$value"; done <"$TMP_DIR/choices"
  SAVED_ADMIN_LIST=$ADMIN_LIST
  if [[ -f "$GATEWAY_DIR/gateway.json" ]]; then
    local saved_endpoint
    saved_endpoint=$(python3 -c 'import json,sys
labels=json.load(open(sys.argv[1]))["services"]["nginx"]["labels"]
for name in ("bind", "domain", "web-port", "git-port", "object-port"):
    print(labels["ai.gitmega." + name])' "$GATEWAY_DIR/gateway.json")
    { IFS= read -r BIND_IP; IFS= read -r DOMAIN; IFS= read -r PREFERRED_WEB;
      IFS= read -r PREFERRED_GIT; IFS= read -r PREFERRED_S3; } <<< "$saved_endpoint"
    ui_line "上次选择了外部访问。本次可在第二步关闭 Nginx 入口。" "External access was selected last time. You can turn off the gateway in step 2." >&4
    ACCESS=external
  fi
}

step_heading() {
  printf "$(ui_text '\n  Mega  ·  本地部署     %s / 3   %s\n' '\n  Mega  ·  Local deployment     %s / 3   %s\n')" "$1" "$2" >&4
}

edit_images() {
  while true; do
    local -a entries
    entries=("$(ui_text "完成镜像设置" "Done editing images")" "mega2  ·  $IMAGE_MEGA2")
    if [[ "$MODE" == megaui ]]; then entries+=("$(ui_text "MegaUI  ·  网页、数据库初始化与协作镜像" "MegaUI  ·  web, database initialization and collaboration images")"); fi
    entries+=("$(ui_text "拉取策略  ·  $DEPLOY_PULL_POLICY" "Pull policy  ·  $DEPLOY_PULL_POLICY")")
    setup_menu "$(ui_text "部署镜像" "Deployment images")" 0 "${entries[@]}"
    case "$MENU_CHOICE" in
      1) return ;;
      2) ask_image_into IMAGE_MEGA2 mega2 "$(ui_text "mega2 镜像" "Mega2 image")" "$IMAGE_MEGA2" ;;
      3|4)
        if [[ "$MODE" == megaui && "$MENU_CHOICE" == 3 ]]; then
          ask_megaui_images
        else
          local selected=0
          case "$DEPLOY_PULL_POLICY" in missing) selected=1 ;; never) selected=2 ;; esac
          setup_menu "$(ui_text "拉取策略" "Pull policy")" "$selected" \
            "$(ui_text "always · 每次拉取" "always · pull every time")" \
            "$(ui_text "missing · 优先使用本地镜像" "missing · prefer a local image")" \
            "$(ui_text "never · 只使用本地镜像" "never · use only local images")"
          case "$MENU_CHOICE" in 1) DEPLOY_PULL_POLICY=always ;; 2) DEPLOY_PULL_POLICY=missing ;; 3) DEPLOY_PULL_POLICY=never ;; esac
        fi ;;
    esac
  done
}

edit_application() {
  if [[ "$MODE" == storage ]]; then ask_cedar_admins; return; fi
  while true; do
    setup_menu "$(ui_text "MegaUI 设置" "MegaUI settings")" 0 \
      "$(ui_text "完成应用设置" "Done editing application settings")" \
      "$(ui_text "站点名称  ·  $SITE_NAME" "Site name  ·  $SITE_NAME")" \
      "$(ui_text "Google 登录" "Google sign-in")" \
      "$(ui_text "GitHub 登录" "GitHub sign-in")" \
      "$(ui_text "邮件  ·  $EMAIL_PROVIDER" "Email  ·  $EMAIL_PROVIDER")" \
      "$(ui_text "管理员邮箱" "Administrator emails")" \
      "$(ui_text "AI 接口" "AI API")"
    case "$MENU_CHOICE" in
      1) return ;;
      2) ask_site_name ;;
      3) ask_pair GOOGLE_ID GOOGLE_SECRET Google ;;
      4) ask_pair GITHUB_ID GITHUB_SECRET GitHub ;;
      5) ask_email ;;
      6) ask_admin_emails ;;
      7) ask_ai ;;
    esac
  done
}

choose_feature() {
  local setting="$1" label="$2" selected=0
  [[ "${!setting}" != false ]] || selected=1
  setup_menu "$(ui_text "是否启用 ${label}？" "Enable ${label}?")" "$selected" \
    "$(ui_text "启用" "Enable")" \
    "$(ui_text "关闭" "Disable")"
  if [[ "$MENU_CHOICE" == 1 ]]; then printf -v "$setting" true; else printf -v "$setting" false; fi
}

deployment_step() {
  local source_arg="$1" desired="$1"
  step_heading 1 "$(ui_text "部署内容" "Deployment")"
  if [[ -z "$desired" && -z "$PREPARED_SOURCE" ]]; then ask_deploy_mode; desired=$CHOSEN_MODE; fi
  if [[ -z "$desired" ]]; then desired=$PREPARED_SOURCE; fi
  while true; do
    if [[ "$PREPARED_SOURCE" != "$desired" ]]; then
      prepare_deployment "$desired"
      PREPARED_SOURCE=$desired
    fi
    local label="$(ui_text "Git 存储" "Git storage")" data="$(ui_text "新建数据卷" "Create volumes")" app="$(ui_text "Cedar 管理员" "Cedar administrators")"
    if [[ "$MODE" == megaui ]]; then label="$(ui_text "MegaUI 工作区" "MegaUI workspace")"; app="$(ui_text "应用设置" "Application settings")"; fi
    case "$VOLUME_ACTION" in keep) data="$(ui_text "保留已有数据卷" "Keep existing volumes")" ;; wipe) data="$(ui_text "清空已有数据卷" "Wipe existing volumes")" ;; esac
    printf '\n  %s  ·  %s\n  Compose  %s\n' "$label" "$PROJECT" "$DISPLAY_COMPOSE_FILE" >&4
    printf "$(ui_text '  镜像  %s' '  Images  %s')" "$IMAGE_MEGA2" >&4
    if [[ "$MODE" == megaui ]]; then printf '  ·  %s' "$IMAGE_WEB" >&4; fi
    printf "$(ui_text '  ·  %s\n  数据  %s\n' '  ·  %s\n  Data  %s\n')" "$DEPLOY_PULL_POLICY" "$data" >&4
    local -a options
    options=("$(ui_text "继续设置 OCI 与 Artifact" "Continue to OCI and Artifact settings")" "$(ui_text "调整镜像" "Edit images")" "$app" "$(ui_text "数据卷  ·  $data" "Volumes  ·  $data")")
    if [[ -z "$source_arg" ]]; then options+=("$(ui_text "重选部署内容" "Choose a different deployment")"); fi
    setup_menu "$(ui_text "部署设置" "Deployment settings")" 0 "${options[@]}"
    case "$MENU_CHOICE" in
      1)
        choose_feature OCI_ENABLED "$(ui_text "Mega2 OCI Registry（容器镜像仓库）" "Mega2 OCI Registry (container images)")"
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
  step_heading 2 "$(ui_text "访问方式" "Access")"
  ask_access
  if [[ "$WIZARD_STEP" != 3 ]]; then return; fi
  assign_ports
  if [[ "$ACCESS" == external ]]; then choose_gateway_ports; fi
}

review_step() {
  local action="$(ui_text "开始安装" "Start installation")" selected=0 data="$(ui_text "新建" "Create")" host="${DOMAIN:-$BIND_IP}"
  case "$VOLUME_ACTION" in keep) data="$(ui_text "保留" "Keep")" ;; wipe) data="$(ui_text "清空并重建" "Wipe and recreate")" ;; esac
  if [[ "$RECREATE" == 1 ]]; then action="$(ui_text "确认重建现有容器" "Confirm recreation of existing containers")"; selected=4; fi
  if [[ "$VOLUME_ACTION" == wipe ]]; then action="$(ui_text "确认清空数据并安装" "Confirm wipe and install")"; selected=4; fi
  step_heading 3 "$(ui_text "确认安装" "Confirm installation")"
  printf "$(ui_text '\n  项目    %s\n  数据卷  %s\n' '\n  Project    %s\n  Volumes    %s\n')" "$PROJECT" "$data" >&4
  if [[ "$OCI_ENABLED" == true ]]; then
    printf "$(ui_text '  OCI Registry  启用（Git/API 端口的 /v2/）\n' '  OCI Registry  enabled (/v2/ on the Git/API port)\n')" >&4
  else
    printf "$(ui_text '  OCI Registry  关闭\n' '  OCI Registry  disabled\n')" >&4
  fi
  if [[ "$ARTIFACTS_ENABLED" == true ]]; then
    printf "$(ui_text '  Artifact 存储  启用\n' '  Artifact storage  enabled\n')" >&4
  else
    printf "$(ui_text '  Artifact 存储  关闭（保留已有数据）\n' '  Artifact storage  disabled (existing data retained)\n')" >&4
  fi
  if [[ "$ACCESS" == external ]]; then
    printf "$(ui_text '  入口    Nginx HTTPS  ·  %s\n' '  Access    Nginx HTTPS  ·  %s\n')" "$BIND_IP" >&4
    if [[ "$MODE" == megaui ]]; then printf "$(ui_text '  网页    https://%s:%s\n' '  Web    https://%s:%s\n')" "$host" "$GW_WEB" >&4; fi
    printf "$(ui_text '  Git/API https://%s:%s\n  对象    https://%s:%s\n' '  Git/API https://%s:%s\n  Objects    https://%s:%s\n')" "$host" "$GW_GIT" "$host" "$GW_S3" >&4
    printf "$(ui_text '  证书    本地 CA 签发，客户端需要信任 CA\n' '  Certificate    issued by the local CA, which clients must trust\n')" >&4
  else
    printf "$(ui_text '  入口    仅此设备\n' '  Access    this device only\n')" >&4
    if [[ "$MODE" == megaui ]]; then printf "$(ui_text '  网页    http://127.0.0.1:%s\n' '  Web    http://127.0.0.1:%s\n')" "$PORT_WEB" >&4; fi
    printf '  Git/API http://127.0.0.1:%s\n' "$PORT_MEGA2" >&4
  fi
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
  trap cleanup_tmp EXIT
  open_wizard_terminal
  case "${MEGA2_DEPLOY_LANG:-}" in
    en|zh) ;;
    "")
      command -v python3 >/dev/null || die "需要 Python 3 / Python 3 is required."
      setup_menu "选择语言 / Select language" 0 "简体中文" "English"
      if [[ "$MENU_CHOICE" == 2 ]]; then MEGA2_DEPLOY_LANG=en; else MEGA2_DEPLOY_LANG=zh; fi ;;
    *) die "MEGA2_DEPLOY_LANG 必须为 zh 或 en / expected zh or en." ;;
  esac
  export MEGA2_DEPLOY_LANG
  make_tmp
  DEPLOY_PULL_POLICY=${MEGA2_DEPLOY_PULL_POLICY:-always}
  case "$DEPLOY_PULL_POLICY" in
    always|missing|never) ;;
    *) die "$(ui_text "MEGA2_DEPLOY_PULL_POLICY 必须为 always、missing 或 never。" "MEGA2_DEPLOY_PULL_POLICY must be always, missing or never.")" ;;
  esac
  check_host
  resolve_state_dir
  run_wizard "${1:-}"
  apply_stack
}

if [[ -z "${BASH_SOURCE[0]:-}" || "${BASH_SOURCE[0]:-}" == "$0" ]]; then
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
