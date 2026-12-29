from collections import deque
import contextvars
import json
import string
from pathlib import Path
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import urllib.parse

_INSTALLER_ENTRY = contextvars.ContextVar("mega2_dl15_installer_entry", default=False)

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
    "megaui": "megaui-next",
    "megaui-db-init": "website-db-init",
    "megaui-collab": "megaui-collab",
}
UPGRADE_SERVICES = ("mega2-data-migrate", "mega2-snowflake-cutover")
SERVICE_ORDER = (
    "mega2",
    *UPGRADE_SERVICES,
    "website-db-init",
    "megaui-collab",
    "megaui-next",
    "postgres",
    "redis",
    "rustfs",
)
ROLE_SERVICE = {
    "mega2": "mega2",
    "web": "megaui-next",
    "collab": "megaui-collab",
    "postgres": "postgres",
    "redis": "redis",
    "rustfs": "rustfs",
}
LOOPBACK_KEYS = {
    "mega2": (
        ("mega2", "MEGA2_PUBLIC_BASE_URL"),
        ("mega2", "MEGA_HTTP__PUBLIC_BASE_URL"),
        ("mega2", "MEGA_LFS__SSH__HTTP_URL"),
        ("megaui-next", "MEGA2_PUBLIC_BASE_URL"),
    ),
    "web": (
        ("megaui-next", "APP_BASE_URL"),
        ("megaui-next", "BETTER_AUTH_URL"),
        ("megaui-next", "BETTER_AUTH_TRUSTED_ORIGINS"),
        ("mega2", "MEGA_OAUTH__WEBSITE_API_BASE_URL"),
        ("mega2", "MEGA_OAUTH__ALLOWED_CORS_ORIGINS"),
        ("mega2-snowflake-cutover", "MEGA_OAUTH__WEBSITE_API_BASE_URL"),
        ("mega2-snowflake-cutover", "MEGA_OAUTH__ALLOWED_CORS_ORIGINS"),
    ),
    "collab": (
        ("megaui-next", "NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL"),
        ("megaui-next", "MEGA_COLLAB_INTERNAL_URL"),
    ),
    "postgres": (
        ("mega2", "MEGA_DATABASE__DB_URL"),
        ("mega2-snowflake-cutover", "MEGA_DATABASE__DB_URL"),
        ("megaui-next", "DATABASE_URL"),
        ("website-db-init", "DATABASE_URL"),
        ("website-db-init", "DATABASE_ADMIN_URL"),
    ),
    "redis": (
        ("mega2", "MEGA_REDIS__URL"),
        ("mega2-snowflake-cutover", "MEGA_REDIS__URL"),
    ),
    "rustfs": (
        ("mega2", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
        ("mega2", "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"),
        ("mega2-snowflake-cutover", "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL"),
        ("megaui-next", "S3_ENDPOINT"),
        ("megaui-next", "S3_PUBLIC_URL"),
    ),
}
VOLUME_SPECS = (
    ("rustfs", "rustfs", "/data", "DL_VOL_RUSTFS", "VOL_DIR_RUSTFS"),
    ("postgres", "postgres", "/var/lib/postgresql", "DL_VOL_POSTGRES", "VOL_DIR_POSTGRES"),
    ("redis", "redis", "/data", "DL_VOL_REDIS", "VOL_DIR_REDIS"),
    ("mega2", "mega2", "/var/lib/mega2", "DL_VOL_MEGA2", "VOL_DIR_MEGA2"),
)
ADMIN_RESERVED = 'User::"__anonymous__"'
EMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
SSH_KEY_TYPES = {
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
}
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


def _parse_port_entry(entry):
    if isinstance(entry, dict):
        host_ip = str(entry.get("host_ip") or "")
        published = entry.get("published")
        published_str = "" if published is None else str(published)
        target = entry.get("target")
        target_str = "" if target is None else str(target)
        proto = str(entry.get("protocol") or "tcp").strip().lower() or "tcp"
        return host_ip, published_str, target_str, proto
    if isinstance(entry, str):
        raw = entry.strip()
        proto = "tcp"
        if "/" in raw:
            raw, raw_proto = raw.rsplit("/", 1)
            proto = raw_proto.strip().lower() or "tcp"
        parts = raw.split(":")
        if len(parts) == 3:
            return parts[0], parts[1], parts[2], proto
        if len(parts) == 2:
            return "", parts[0], parts[1], proto
        if len(parts) == 1:
            return "", "", parts[0], proto
    return "", "", "", "tcp"


def first_published(service, target=None, protocol="tcp"):
    ports = service.get("ports") or []
    if not ports:
        return None
    want_proto = str(protocol or "tcp").strip().lower() or "tcp"
    for entry in ports:
        _host_ip, pub_str, tgt_str, proto = _parse_port_entry(entry)
        if proto != want_proto:
            continue
        if target is not None and tgt_str != str(target):
            continue
        if not pub_str:
            continue
        return pub_str
    return None


def _first_published_endpoint(service, target=None, protocol="tcp"):
    ports = service.get("ports") or []
    if not ports:
        return None
    want_proto = str(protocol or "tcp").strip().lower() or "tcp"
    for entry in ports:
        raw_host_ip, pub_str, tgt_str, proto = _parse_port_entry(entry)
        if proto != want_proto:
            continue
        if target is not None and tgt_str != str(target):
            continue
        if not pub_str:
            continue
        bind_ip = str(raw_host_ip or "").strip()
        if bind_ip.startswith("[") and bind_ip.endswith("]"):
            bind_ip = bind_ip[1:-1]
        if not bind_ip or bind_ip == "*":
            bind_ip = "0.0.0.0"
        return (pub_str, bind_ip)
    return None


def _split_argv_field(raw):
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str) and raw.strip():
        try:
            return shlex.split(raw)
        except ValueError:
            return raw.split()
    return []


def _service_argv(service):
    if not isinstance(service, dict):
        return []
    return _split_argv_field(service.get("entrypoint")) + _split_argv_field(service.get("command"))


def _peel_entrypoint_tail_index(argv):
    idx = 0
    limit = len(argv)
    while idx < limit:
        base = os.path.basename(argv[idx])
        if base in ("tini", "dumb-init", "docker-init", "catatonit"):
            idx += 1
            while idx < limit:
                tok = argv[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-e", "-p", "-r", "--rewrite"):
                    idx += 2
                    continue
                if tok.startswith("-"):
                    idx += 1
                    continue
                break
            continue
        if base == "env":
            idx += 1
            while idx < limit:
                tok = argv[idx]
                if tok == "--":
                    idx += 1
                    while idx < limit and "=" in argv[idx] and not argv[idx].startswith("="):
                        idx += 1
                    break
                if tok.startswith("-"):
                    if tok == "-":
                        idx += 1
                        continue
                    if tok.startswith("--"):
                        opt_body = tok[2:]
                        if "=" in opt_body:
                            opt_name = opt_body.split("=", 1)[0]
                            if opt_name and "split-string".startswith(opt_name):
                                return None
                            idx += 1
                            continue
                        if opt_body and "split-string".startswith(opt_body):
                            return None
                        if opt_body and any(name.startswith(opt_body) for name in ("unset", "chdir", "argv0")):
                            idx += 2
                            continue
                        idx += 1
                        continue
                    if "S" in tok[1:]:
                        return None
                    consumed_next = False
                    for ci, ch in enumerate(tok[1:]):
                        if ch in ("u", "C", "a"):
                            if not tok[2 + ci :]:
                                consumed_next = True
                            break
                    idx += 2 if consumed_next else 1
                    continue
                if "=" in tok and not tok.startswith("="):
                    idx += 1
                    continue
                break
            continue
        break
    if idx < limit and os.path.basename(argv[idx]) in ("mega2", "mega"):
        idx += 1
        while idx < limit:
            tok = argv[idx]
            if tok in ("-c", "--config", "--profile"):
                if idx + 1 >= limit:
                    return None
                idx += 2
                continue
            if tok.startswith(("--config=", "--profile=")) or (tok.startswith("-c") and len(tok) > 2):
                idx += 1
                continue
            break
    return idx


def _peel_entrypoint_tail(argv):
    idx = _peel_entrypoint_tail_index(argv)
    return None if idx is None else argv[idx:]


def _peel_mega2_argv(tokens):
    idx = _peel_entrypoint_tail_index(tokens)
    tail = tokens[idx:] if idx is not None else tokens
    if "service" in tail:
        return tail[tail.index("service") :]
    if (idx is None or idx == 0) and "--" in tail:
        dd_idx = tail.index("--")
        if dd_idx + 1 < len(tail):
            return tail[dd_idx + 1 :]
    return tail


def _argv_flag_value(tokens, flag):
    is_short = len(flag) == 2 and flag.startswith("-") and not flag.startswith("--")
    prefix = f"{flag}="
    for index, item in enumerate(tokens):
        text = str(item)
        if text == "--":
            break
        if text == flag and index + 1 < len(tokens):
            return str(tokens[index + 1])
        if text.startswith(prefix):
            return text[len(prefix) :]
        if is_short and text.startswith(flag) and len(text) > 2:
            return text[2:]
    return None


def _mega2_http_target_port(service, is_host=False):
    all_tokens = _service_argv(service)
    tokens = _peel_mega2_argv(all_tokens)
    val = _argv_flag_value(tokens, "-p")
    if val is None:
        val = _argv_flag_value(tokens, "--port")
    if val is not None and val.strip():
        return str(val.strip())
    if all_tokens:
        return "8000"
    return "9000" if is_host else "8000"


def _role_target_port(service, role, is_host=False):
    if role == "mega2":
        return _mega2_http_target_port(service, is_host=is_host)
    if role == "web":
        return str(env_of(service).get("PORT") or "7001")
    if role == "collab":
        return str(env_of(service).get("MEGA_COLLAB_PORT") or "7002")
    if role == "postgres":
        return "5432"
    if role == "redis":
        return "6379"
    if role == "rustfs":
        return "9000"
    return None


def command_flag_value(service, flag):
    tokens = _peel_mega2_argv(_service_argv(service))
    return _argv_flag_value(tokens, flag)


def command_ssh_port(service):
    tokens = _peel_mega2_argv(_service_argv(service))
    if "multi" not in tokens or "ssh" not in tokens:
        return None
    return _argv_flag_value(tokens, "--ssh-port") or "2222"


def _mega2_ssh_target_port(service):
    val = command_flag_value(service, "--ssh-port")
    if val is not None and val.strip():
        return str(val.strip())
    return "2222"


def _import_compose_gen():
    try:
        from deploy_local.py import compose_gen
        return compose_gen
    except ImportError:
        from . import compose_gen
        return compose_gen


def _import_secrets_mgr():
    try:
        from deploy_local.py import secrets_mgr
        return secrets_mgr
    except ImportError:
        from . import secrets_mgr
        return secrets_mgr


def _can_rewrite_mega2_for_ssh(service):
    ep_argv = _split_argv_field(service.get("entrypoint"))
    if not ep_argv:
        return True
    return _peel_entrypoint_tail(ep_argv) in ([], ["service"], ["service", "multi"])


def _effective_role_endpoint_meta(config, platform, mode, *, strict_host=True, omit_unpublished_bridge=False, ssh_enabled=False):
    cg = _import_compose_gen()
    services = config.get("services") or {}
    found = {}

    def _active(name):
        cfg = services.get(name)
        return cfg if (isinstance(cfg, dict) and cg._compose_service_effective_replicas(cfg, service_name=name) > 0) else None

    mega2 = _active("mega2")
    if mega2 is not None:
        is_host_m2 = _effective_network_mode(services, "mega2") == "host"
        m2_target = _mega2_http_target_port(mega2, is_host=is_host_m2)
        if is_host_m2:
            eff_argv = cg._effective_mega2_argv(mega2.get("command"), mega2.get("entrypoint"))
            bindings, declares_complete = cg._parse_mega2_service_cmd_with_meta(eff_argv, strict=False)
            http_binding = next((b for b in bindings if b[0] == "ports.mega2_http"), None)
            if http_binding is not None:
                found["mega2"] = (str(http_binding[3]), str(http_binding[2]), False)
            elif declares_complete:
                if ssh_enabled and _can_rewrite_mega2_for_ssh(mega2):
                    base_host = command_flag_value(mega2, "--host") or "127.0.0.1"
                    found["mega2"] = (m2_target, base_host, False)
            else:
                found["mega2"] = (m2_target, "127.0.0.1", False)
        else:
            ep = _first_published_endpoint(mega2, target=m2_target)
            if ep is not None:
                found["mega2"] = (ep[0], ep[1], False)
            elif not omit_unpublished_bridge or (ssh_enabled and _can_rewrite_mega2_for_ssh(mega2)):
                found["mega2"] = (m2_target, "127.0.0.1", False)

    if mode == "megaui":
        for role, svc_name, env_key, default_port in (
            ("web", "megaui-next", "PORT", "7001"),
            ("collab", "megaui-collab", "MEGA_COLLAB_PORT", "7002"),
        ):
            svc_cfg = _active(svc_name)
            if svc_cfg is None:
                continue
            if _effective_network_mode(services, svc_name) == "host":
                env_map = cg._env_as_dict(svc_cfg.get("environment"))
                bind_key = "HOSTNAME" if svc_name == "megaui-next" else "MEGA_COLLAB_BIND"
                if platform == "linux":
                    base_env = {**env_map, bind_key: "127.0.0.1"}
                elif svc_name == "megaui-collab" and "MEGA_COLLAB_BIND" not in env_map:
                    base_env = {"MEGA_COLLAB_BIND": "0.0.0.0", **env_map}
                else:
                    base_env = dict(env_map)
                kind, eff_env, overrides_listener_env, overrides_port_env, _overrides_bind_env = cg._resolve_megaui_host_invocation(
                    svc_name, base_env, svc_cfg.get("command"), svc_cfg.get("entrypoint"), svc_cfg=svc_cfg, return_override_flags=True
                )
                if kind == "non_listening":
                    continue
                if kind not in ("server", "server_next_cli"):
                    if (
                        not strict_host
                        and svc_cfg.get("command") is None
                        and svc_cfg.get("entrypoint") is None
                        and not svc_cfg.get("volumes")
                        and not overrides_listener_env
                        and not str(eff_env.get(env_key) or "").strip()
                    ):
                        found[role] = (str(env_of(svc_cfg).get(env_key) or default_port), "127.0.0.1", False)
                        continue
                    if not strict_host:
                        found[role] = (str(env_of(svc_cfg).get(env_key) or default_port), "127.0.0.1", False)
                        continue
                    raise ValueError(f"Service {svc_name!r} uses an unsupported host-network command/entrypoint override.")
                try:
                    host_ip, p_lo = cg._resolve_megaui_host_endpoint(
                        svc_name,
                        eff_env,
                        raise_on_invalid=True,
                        redact_values=overrides_listener_env,
                        next_cli=(kind == "server_next_cli"),
                    )
                except (ValueError, cg.ConfigError):
                    if not strict_host:
                        found[role] = (str(env_of(svc_cfg).get(env_key) or default_port), "127.0.0.1", False)
                        continue
                    raise
                found[role] = (str(p_lo), host_ip, bool(overrides_port_env))
            else:
                ep = _first_published_endpoint(svc_cfg, target=_role_target_port(svc_cfg, role))
                if ep is not None:
                    found[role] = (ep[0], ep[1], False)
                elif not omit_unpublished_bridge:
                    found[role] = (str(env_of(svc_cfg).get(env_key) or default_port), "127.0.0.1", False)

    if platform == "linux":
        for name, default in (("postgres", "15433"), ("redis", "16380"), ("rustfs", "29000")):
            svc_cfg = _active(name)
            if svc_cfg is None:
                continue
            if _effective_network_mode(services, name) == "host":
                found[name] = (_role_target_port(svc_cfg, name), "127.0.0.1", False)
            else:
                ep = _first_published_endpoint(svc_cfg, target=_role_target_port(svc_cfg, name))
                if ep is not None:
                    found[name] = (ep[0], ep[1], False)
                elif not omit_unpublished_bridge:
                    found[name] = (default, "127.0.0.1", False)
    return found


def role_ports(config, platform, mode):
    return {
        role: port
        for role, (port, _ip, _fixed) in _effective_role_endpoint_meta(
            config, platform, mode, strict_host=False, omit_unpublished_bridge=False
        ).items()
    }


def replace_loopback(value, old, new):
    pattern = re.compile(r"(?<![A-Za-z0-9._-])(127\.0\.0\.1|localhost):" + re.escape(str(old)) + r"(?![0-9])")
    return pattern.sub(lambda match: match.group(1) + ":" + str(new), str(value))


def rewrite_auto_loopback_env(key, value, old, new):
    val = str(value)
    old_re = re.escape(str(old))
    new_str = str(new)

    def _rewrite_exact_origin(text, scheme_pat):
        m = re.fullmatch(
            r"(" + scheme_pat + r"://(?:127\.0\.0\.1|localhost)):" + old_re + r"(/?)",
            text,
        )
        return (m.group(1) + ":" + new_str + m.group(2)) if m else text

    if key in ("BETTER_AUTH_TRUSTED_ORIGINS", "MEGA_OAUTH__ALLOWED_CORS_ORIGINS"):
        rebuilt = []
        for part in val.split(","):
            m_ws = re.match(r"^(\s*)(.*?)(\s*)$", part, re.S)
            lead, core, trail = m_ws.group(1), m_ws.group(2), m_ws.group(3)
            rebuilt.append(lead + _rewrite_exact_origin(core, "http") + trail)
        return ",".join(rebuilt)
    if key in ("NEXT_PUBLIC_MEGA_COLLAB_PUBLIC_URL", "MEGA_COLLAB_BROWSER_URL"):
        return _rewrite_exact_origin(val, "ws")
    if key in (
        "MEGA2_PUBLIC_BASE_URL",
        "MEGA_HTTP__PUBLIC_BASE_URL",
        "MEGA_LFS__SSH__HTTP_URL",
        "APP_BASE_URL",
        "BETTER_AUTH_URL",
        "MEGA_OAUTH__WEBSITE_API_BASE_URL",
        "MEGA_COLLAB_INTERNAL_URL",
        "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL",
        "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL",
        "S3_ENDPOINT",
    ):
        return _rewrite_exact_origin(val, "http")
    if key == "S3_PUBLIC_URL":
        m = re.fullmatch(
            r"(http://(?:127\.0\.0\.1|localhost)):" + old_re + r"((?:/[^/?#]+)?/?)",
            val,
        )
        return (m.group(1) + ":" + new_str + m.group(2)) if m else val
    if key in ("MEGA_DATABASE__DB_URL", "DATABASE_URL", "DATABASE_ADMIN_URL"):
        m = re.fullmatch(
            r"((?:postgres|postgresql)://(?:[^/?#@]*@)?(?:127\.0\.0\.1|localhost)):" + old_re + r"((?:/[^?#]*)?(?:\?[^#]*)?)",
            val,
        )
        return (m.group(1) + ":" + new_str + m.group(2)) if m else val
    if key == "MEGA_REDIS__URL":
        m = re.fullmatch(
            r"(redis://(?:[^/?#@]*@)?(?:127\.0\.0\.1|localhost)):" + old_re + r"((?:/[^?#]*)?(?:\?[^#]*)?)",
            val,
        )
        return (m.group(1) + ":" + new_str + m.group(2)) if m else val
    return val


class ServiceOverride(object):
    def __init__(self):
        self.image = None
        self.env = []
        self.command = None
        self.health_test = None
        self.initdb_grace = False
        self.ports = None
        self.volumes = None

    def empty(self):
        return not (
            self.image
            or self.env
            or self.command
            or self.health_test
            or self.initdb_grace
            or self.ports
            or self.volumes is not None
        )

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


def normalize_test_user(raw):
    text = str(raw).strip()
    if text == "":
        return die(ui_text("测试用户名不能为空。", "Test username is required."))
    if text in (ADMIN_RESERVED, "__anonymous__"):
        return die(ui_text("不能使用保留用户名 __anonymous__。", "Username __anonymous__ is reserved."))
    if text.startswith("fs_"):
        return die(ui_text("测试用户名不能以 fs_ 开头（飞书主体保留前缀）。", "Test username cannot start with fs_ (reserved for Feishu principals)."))
    try:
        print(schema.normalize_username(text))
    except ValueError:
        return die(ui_text("测试用户名只能包含 1–64 个字母、数字、点、下划线或连字符。", "Test username must be 1-64 characters using letters, digits, ., _, or -."))
    return 0


def normalize_test_email(raw):
    text = str(raw).strip().lower()
    if text == "" or "," in text:
        return die(ui_text("请输入单个有效的测试账号邮箱。", "Enter a single valid email address for the test account."))
    try:
        print(schema.normalize_email_address(text))
    except ValueError:
        return die(ui_text("邮箱无效，需为不超过 320 个字符的 ASCII 邮箱。", "Enter an ASCII email address up to 320 characters long."))
    return 0


def normalize_test_password(raw):
    text = str(raw)
    if text == "":
        print("")
        return 0
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return die(ui_text("密码不能包含控制字符。", "Password cannot contain control characters."))
    try:
        print(schema.validate_account_password(text))
    except ValueError:
        return die(ui_text("密码长度需要为 8–128 个字符（留空将自动生成）。", "Password must be 8-128 characters long (leave empty to auto-generate)."))
    return 0


def _validate_ssh_pubkey_line(line):
    parts = line.strip().split(None, 2)
    if len(parts) < 2:
        raise ValueError(ui_text("SSH 公钥至少需要包含类型与 base64 主体。", "SSH public key must include key type and base64 body."))
    key_type, key_body = parts[0], parts[1]
    if key_type not in SSH_KEY_TYPES:
        raise ValueError(ui_text("不支持的 SSH 公钥类型：", "Unsupported SSH key type: ") + key_type)
    import base64
    try:
        decoded = base64.b64decode(key_body.encode("ascii"), validate=True)
    except Exception:
        raise ValueError(ui_text("SSH 公钥主体不是有效的 base64。", "SSH public key body is not valid base64."))
    if len(decoded) < 16:
        raise ValueError(ui_text("SSH 公钥内容过短。", "SSH public key data is too short."))
    return " ".join(parts)


def normalize_ssh_pubkey(raw, cwd=None):
    text = str(raw).strip()
    if text == "" or text.lower() in ("default", "-", "none", "跳过"):
        print("")
        return 0
    if any(ord(ch) < 32 for ch in text):
        return die(ui_text("SSH 公钥不能包含控制字符。", "SSH public key cannot contain control characters."))
    parts = text.split(None, 1)
    if len(parts) == 1 or text.startswith(("/", "./", "../", "~")):
        expanded = os.path.expanduser(text)
        if not expanded.startswith("/"):
            expanded = os.path.join(cwd or os.getcwd(), expanded)
        path = os.path.normpath(expanded)
        if not os.path.isfile(path):
            return die(ui_text("找不到 SSH 公钥文件：", "SSH public key file not found: ") + path)
        try:
            with open(path, encoding="utf-8") as handle:
                lines = [ln.strip() for ln in handle if ln.strip() and not ln.strip().startswith("#")]
        except OSError as exc:
            return die(ui_text("无法读取 SSH 公钥文件：", "Cannot read SSH public key file: ") + str(exc))
        if not lines:
            return die(ui_text("SSH 公钥文件为空：", "SSH public key file is empty: ") + path)
        text = lines[0]
    try:
        normalized = _validate_ssh_pubkey_line(text)
    except ValueError as error:
        return die(str(error))
    print(normalized)
    return 0


def generate_password():
    import secrets
    alphabet = string.ascii_letters + string.digits
    print("".join(secrets.choice(alphabet) for _ in range(16)))
    return 0


def check_tcp_ssh(host, port):
    import socket
    try:
        with socket.create_connection((host, int(port)), timeout=10) as sock:
            sock.settimeout(10)
            banner = sock.recv(64)
    except OSError as exc:
        return die(ui_text(f"SSH 端口连接失败（{host}:{port}）：{exc}", f"SSH connection failed ({host}:{port}): {exc}"))
    if not banner.startswith(b"SSH-2.0-"):
        return die(ui_text(f"SSH 端口未返回有效 SSH-2.0 横幅（{host}:{port}）。", f"SSH endpoint did not return an SSH-2.0 banner ({host}:{port})."))
    return 0


def _collect_user_groups(doc, user_euid):
    users = doc.get("users") or {}
    groups = doc.get("user_groups") or {}
    user_entry = users.get(user_euid) or {}
    visited = set()
    queue = deque(user_entry.get("parents") or [])
    while queue:
        gid = queue.popleft()
        if gid in visited:
            continue
        visited.add(gid)
        g_entry = groups.get(gid) or {}
        for parent in g_entry.get("parents") or []:
            if parent not in visited:
                queue.append(parent)
    return visited


def patch_cedar_project_push(raw_json, username):
    doc = json.loads(raw_json)
    if not isinstance(doc, dict):
        raise ValueError(ui_text("/.mega_cedar.json 必须是 JSON 对象。", "/.mega_cedar.json must be a JSON object."))
    for section in ("users", "repos", "user_groups"):
        if not isinstance(doc.get(section), dict):
            raise ValueError(ui_text(f"/.mega_cedar.json 缺少 {section} 对象。", f"/.mega_cedar.json is missing object section {section}."))
    users = doc["users"]
    repos = doc["repos"]
    user_groups = doc["user_groups"]

    user_euid = f'User::"{username}"'
    if user_euid == ADMIN_RESERVED:
        raise ValueError(ui_text("不能授予匿名保留主体权限。", "Cannot grant permissions to reserved anonymous principal."))

    root_repo = repos.get('Repository::"/"') or {}
    root_is_private = bool(root_repo.get("is_private", True))
    root_admins = str(root_repo.get("admins") or 'UserGroup::"admin"')
    root_maintainers = str(root_repo.get("maintainers") or 'UserGroup::"matainer"')

    proj_repo_euid = 'Repository::"/project"'
    proj_maint_default = 'UserGroup::"project-maintainers"'
    proj_read_default = 'UserGroup::"project-readers"'

    changed = False
    if proj_repo_euid not in repos:
        if root_admins not in user_groups:
            user_groups[root_admins] = {"euid": root_admins, "parents": []}
        if proj_read_default not in user_groups:
            user_groups[proj_read_default] = {"euid": proj_read_default, "parents": []}
        if proj_maint_default not in user_groups:
            user_groups[proj_maint_default] = {"euid": proj_maint_default, "parents": [proj_read_default]}
        repos[proj_repo_euid] = {
            "euid": proj_repo_euid,
            "is_private": root_is_private,
            "admins": root_admins,
            "maintainers": proj_maint_default,
            "readers": proj_read_default,
            "parents": [],
        }
        target_group = proj_maint_default
        changed = True
    else:
        proj_repo = repos[proj_repo_euid]
        target_group = str(proj_repo.get("maintainers") or proj_maint_default)
        if target_group not in user_groups:
            user_groups[target_group] = {"euid": target_group, "parents": []}
            changed = True

    proj_admins = str((repos.get(proj_repo_euid) or {}).get("admins") or root_admins)
    grant_sufficient = {target_group, proj_admins, root_maintainers, root_admins}
    member_groups = _collect_user_groups(doc, user_euid)

    if not changed and (member_groups & grant_sufficient):
        return False, raw_json

    if not (member_groups & grant_sufficient):
        user_obj = users.get(user_euid)
        if not isinstance(user_obj, dict):
            users[user_euid] = {"euid": user_euid, "parents": [target_group]}
            changed = True
        else:
            parents = list(user_obj.get("parents") or [])
            if target_group not in parents:
                parents.append(target_group)
                user_obj["parents"] = parents
                changed = True

    if not changed:
        return False, raw_json
    return True, json.dumps(doc, indent=2) + "\n"


def cmd_patch_cedar_project_push(input_path, output_path, username):
    with open(input_path, encoding="utf-8") as handle:
        raw_json = handle.read()
    try:
        changed, updated_json = patch_cedar_project_push(raw_json, username)
    except (ValueError, json.JSONDecodeError) as exc:
        return die(str(exc))
    if changed:
        with open(output_path, "w", encoding="utf-8") as handle:
            handle.write(updated_json)
        print("changed")
    else:
        print("unchanged")
    return 0


def _http_json(method, url, payload=None, headers=None, timeout=20):
    import urllib.error
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req_headers = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    elif method in ("POST", "PUT", "PATCH"):
        data = b""
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                parsed = raw
            return resp.status, resp.headers, parsed
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = raw
        return err.code, err.headers, parsed
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {url}: {exc.reason}")


def _extract_session_cookie(resp_headers):
    if resp_headers is None:
        return None
    cookies = resp_headers.get_all("Set-Cookie") or []
    found = {}
    for header in cookies:
        pair = header.split(";", 1)[0].strip()
        if "=" not in pair:
            continue
        name, val = pair.split("=", 1)
        if name in ("__Secure-better-auth.session_token", "better-auth.session_token"):
            found[name] = f"{name}={val}"
    if "__Secure-better-auth.session_token" in found:
        return found["__Secure-better-auth.session_token"]
    return found.get("better-auth.session_token")


def cmd_provision_test_account():
    web_url = spec_value("DL_WEB_URL").rstrip("/")
    mega2_url = spec_value("DL_MEGA2_URL").rstrip("/")
    auth_origin = spec_value("DL_AUTH_ORIGIN").rstrip("/") or web_url
    username = spec_value("DL_TEST_USER").strip()
    email = spec_value("DL_TEST_EMAIL").strip().lower()
    password = spec_value("DL_TEST_PASSWORD")
    ssh_pubkey = spec_value("DL_TEST_SSH_PUBKEY").strip()
    cred_file = spec_value("DL_CRED_FILE").strip()
    grant_cedar = spec_value("DL_GRANT_CEDAR") != "0"
    fresh_volume = spec_value("DL_FRESH_VOLUME") == "1"

    if not web_url or not mega2_url or not username or not email or not password or not cred_file:
        return die(ui_text("测试账号配置不完整。", "Test account provisioning parameters are incomplete."))

    origin_headers = {"Origin": auth_origin}
    status, hdrs, body = _http_json(
        "POST",
        web_url + "/api/auth/sign-up/email",
        payload={"name": username, "email": email, "password": password},
        headers=origin_headers,
    )
    cookie = _extract_session_cookie(hdrs)
    account_status = "created"
    if status != 200 or not cookie:
        if status in (400, 409, 422):
            si_status, si_hdrs, si_body = _http_json(
                "POST",
                web_url + "/api/auth/sign-in/email",
                payload={"email": email, "password": password},
                headers=origin_headers,
            )
            si_cookie = _extract_session_cookie(si_hdrs)
            if si_status == 200 and si_cookie:
                cookie = si_cookie
                account_status = "existing"
            else:
                msg = ui_text(
                    f"测试账号 {email} 已存在，但当前密码无法登录，已跳过更新（HTTP {si_status}）。",
                    f"Test account {email} already exists and sign-in failed with the configured password (HTTP {si_status}); skipping update.",
                )
                print(msg, file=sys.stderr)
                return 1 if fresh_volume else 2
        else:
            return die(ui_text(
                f"创建测试账号失败（HTTP {status}）：{body}",
                f"Failed to create test account (HTTP {status}): {body}",
            ))

    auth_headers = {"Cookie": cookie}

    if grant_cedar:
        b_status, _, b_body = _http_json(
            "GET",
            mega2_url + "/api/v1/blob?path=/.mega_cedar.json",
            headers=auth_headers,
        )
        if b_status != 200 or not isinstance(b_body, dict) or not b_body.get("req_result") or not isinstance(b_body.get("data"), str):
            return die(ui_text(
                f"读取 /.mega_cedar.json 失败（HTTP {b_status}）：{b_body}",
                f"Failed to read /.mega_cedar.json (HTTP {b_status}): {b_body}",
            ))
        changed, updated_json = patch_cedar_project_push(b_body["data"], username)
        if changed:
            e_status, _, e_body = _http_json(
                "POST",
                mega2_url + "/api/v1/edit/save",
                payload={
                    "path": "/.mega_cedar.json",
                    "content": updated_json,
                    "commit_message": f"chore(authz): grant /project push permission to {username}",
                    "skip_build": True,
                },
                headers=auth_headers,
            )
            cl_link = ((e_body.get("data") or {}).get("cl_link")) if isinstance(e_body, dict) else None
            if e_status != 200 or not isinstance(e_body, dict) or not e_body.get("req_result") or not cl_link:
                return die(ui_text(
                    f"更新 /.mega_cedar.json 失败（HTTP {e_status}）：{e_body}",
                    f"Failed to update /.mega_cedar.json (HTTP {e_status}): {e_body}",
                ))
            import urllib.parse
            m_status, _, m_body = _http_json(
                "POST",
                mega2_url + "/api/v1/cl/" + urllib.parse.quote(str(cl_link), safe="") + "/merge",
                payload=None,
                headers=auth_headers,
            )
            if m_status != 200 or not isinstance(m_body, dict) or not m_body.get("req_result"):
                return die(ui_text(
                    f"合并权限变更 CL {cl_link} 失败（HTTP {m_status}）：{m_body}",
                    f"Failed to merge authorization CL {cl_link} (HTTP {m_status}): {m_body}",
                ))

    http_token = ""
    cred_path = Path(cred_file)
    if account_status == "existing" and not fresh_volume and cred_path.exists():
        try:
            saved = json.loads(cred_path.read_text(encoding="utf-8"))
            if (
                isinstance(saved, dict)
                and saved.get("username") == username
                and saved.get("email") == email
                and saved.get("http_token")
            ):
                t_list_status, _, t_list_body = _http_json(
                    "GET", mega2_url + "/api/v1/user/token/list", headers=auth_headers
                )
                if (
                    t_list_status == 200
                    and isinstance(t_list_body, dict)
                    and t_list_body.get("req_result")
                    and (t_list_body.get("data") or [])
                ):
                    http_token = str(saved["http_token"])
        except Exception:
            pass

    if not http_token:
        t_status, _, t_body = _http_json(
            "POST",
            mega2_url + "/api/v1/user/token/generate",
            payload=None,
            headers=auth_headers,
        )
        if t_status != 200 or not isinstance(t_body, dict) or not t_body.get("req_result") or not t_body.get("data"):
            return die(ui_text(
                f"生成测试账号 HTTP 推送令牌失败（HTTP {t_status}）：{t_body}",
                f"Failed to generate HTTP push token for test account (HTTP {t_status}): {t_body}",
            ))
        http_token = str(t_body["data"])

    ssh_key_added = False
    if ssh_pubkey:
        pub_parts = ssh_pubkey.split()
        pub_body = pub_parts[1] if len(pub_parts) >= 2 else ""
        s_list_status, _, s_list_body = _http_json(
            "GET", mega2_url + "/api/v1/user/ssh/list", headers=auth_headers
        )
        already = False
        if s_list_status == 200 and isinstance(s_list_body, dict) and s_list_body.get("req_result"):
            for item in s_list_body.get("data") or []:
                existing_parts = str((item or {}).get("ssh_key") or "").split()
                if len(existing_parts) >= 2 and existing_parts[1] == pub_body:
                    already = True
                    break
        if already:
            ssh_key_added = True
        else:
            s_add_status, _, s_add_body = _http_json(
                "POST",
                mega2_url + "/api/v1/user/ssh",
                payload={"title": "deploy-local", "ssh_key": ssh_pubkey},
                headers=auth_headers,
            )
            if s_add_status != 200 or not isinstance(s_add_body, dict) or not s_add_body.get("req_result"):
                return die(ui_text(
                    f"绑定测试账号 SSH 公钥失败（HTTP {s_add_status}）：{s_add_body}",
                    f"Failed to attach SSH public key to test account (HTTP {s_add_status}): {s_add_body}",
                ))
            ssh_key_added = True

    cred_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {
        "username": username,
        "email": email,
        "password": password,
        "http_token": http_token,
        "project_path": "/project",
        "ssh_key_added": ssh_key_added,
    }
    os.umask(0o077)
    import tempfile
    fd, tmp_name = tempfile.mkstemp(prefix=".test-account-", dir=str(cred_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=2) + "\n")
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, str(cred_path))
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    print(json.dumps({
        "status": account_status,
        "username": username,
        "email": email,
        "password": password,
        "http_token": http_token,
        "ssh_key_added": ssh_key_added,
        "cred_file": str(cred_path),
    }))
    return 0


def cmd_parse_config(path):
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
    services = config.get("services") or {}
    cutover = services.get("mega2-snowflake-cutover")
    if cutover is not None and cutover.get("profiles") != ["upgrade"]:
        return die(ui_text("割接任务必须仅使用 upgrade 配置。", "The cutover job requires the upgrade profile exclusively."))
    print(config.get("name") or "")
    print(",".join(sorted(services)))
    return 0


def cmd_extract_ports(path, platform, mode, *, with_meta=False, ssh_enabled=False):
    cg = _import_compose_gen()
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
    try:
        found = _effective_role_endpoint_meta(
            config, platform, mode, strict_host=True, omit_unpublished_bridge=True, ssh_enabled=ssh_enabled
        )
    except (ValueError, cg.ConfigError) as exc:
        msg = exc.message if hasattr(exc, "message") else str(exc)
        return die(msg)
    for role in ("mega2", "web", "collab", "postgres", "redis", "rustfs"):
        if role in found:
            port_val, bind_ip, is_fixed = found[role]
            if with_meta:
                print(f"{role} {port_val} {bind_ip} {'1' if is_fixed else '0'}")
            else:
                print(role + " " + port_val)
    return 0


def cmd_running_ports(project):
    import subprocess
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


def _is_zero_replicas(service):
    if not isinstance(service, dict):
        return False
    for raw in (service.get("scale"), (service.get("deploy") or {}).get("replicas") if isinstance(service.get("deploy"), dict) else None):
        if raw is not None and str(raw).strip() == "0":
            return True
    return False


def _effective_network_mode(services, svc_name):
    if not isinstance(services, dict):
        return ""
    seen = set()
    cur = svc_name
    while cur:
        if cur in seen:
            return "container"
        seen.add(cur)
        cfg = services.get(cur)
        if not isinstance(cfg, dict):
            return "container"
        if cur != svc_name and _is_zero_replicas(cfg):
            return "container"
        raw_mode = str(cfg.get("network_mode") or "").strip()
        if not raw_mode:
            return ""
        if raw_mode == "host":
            return "host"
        if raw_mode.startswith("service:"):
            target = raw_mode[len("service:") :].strip()
            if not target:
                return "container"
            cur = target
            continue
        if raw_mode.startswith("container:"):
            return "container"
        return raw_mode
    return ""


def listen_updates(bucket, service, role, old, new, is_host_net=None):
    effective_host = ((service.get("network_mode") or "") == "host") if is_host_net is None else bool(is_host_net)
    if not effective_host or str(old) == str(new):
        return
    if role == "mega2":
        ep_argv = _split_argv_field(service.get("entrypoint"))
        raw_cmd = service.get("command")
        updated = _split_argv_field(raw_cmd)
        combined = ep_argv + updated
        peeled_idx = _peel_entrypoint_tail_index(combined)
        if ep_argv:
            if peeled_idx is not None:
                ep_tokens = _peel_mega2_argv(combined[peeled_idx : len(ep_argv)]) if peeled_idx < len(ep_argv) else []
            else:
                ep_peeled = _peel_entrypoint_tail(ep_argv)
                ep_tokens = _peel_mega2_argv(ep_peeled if ep_peeled is not None else ep_argv)
            if _argv_flag_value(ep_tokens, "-p") is not None or _argv_flag_value(ep_tokens, "--port") is not None:
                raise ValueError(ui_text(
                    "无法在不修改 mega2 entrypoint 的情况下调整监听端口。",
                    "Cannot rewrite mega2 listen port without modifying service entrypoint.",
                ))
        if updated or combined:
            cmd_start = 0 if peeled_idx is None else max(0, peeled_idx - len(ep_argv))
            scan_idx = cmd_start
            for idx in range(cmd_start, len(updated)):
                if updated[idx] == "--":
                    break
                if updated[idx] == "service":
                    scan_idx = idx + 1
                    break
            replaced_port = False
            i = scan_idx
            while i < len(updated):
                tok = updated[i]
                if tok == "--":
                    break
                if tok in ("-p", "--port"):
                    if i + 1 < len(updated) and updated[i + 1] == str(old):
                        updated[i + 1] = str(new)
                        replaced_port = True
                    i += 2
                    continue
                if tok.startswith("--port="):
                    if tok[7:] == str(old):
                        updated[i] = f"--port={new}"
                        replaced_port = True
                    i += 1
                    continue
                if tok.startswith("-p="):
                    if tok[3:] == str(old):
                        updated[i] = f"-p={new}"
                        replaced_port = True
                    i += 1
                    continue
                if tok.startswith("-p") and len(tok) > 2:
                    if tok[2:] == str(old):
                        updated[i] = f"-p{new}"
                        replaced_port = True
                    i += 1
                    continue
                i += 1
            if not replaced_port and combined:
                insert_at = next((idx for idx in range(scan_idx, len(updated)) if updated[idx] == "--"), len(updated))
                updated[insert_at:insert_at] = ["-p", str(new)]
                replaced_port = True
            if replaced_port or isinstance(raw_cmd, str):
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
    if is_host_net and role in ("web", "collab"):
        cg = _import_compose_gen()
        svc_name = ROLE_SERVICE[role]
        env_map = cg._env_as_dict(service.get("environment"))
        base_env = (
            {"MEGA_COLLAB_BIND": "0.0.0.0", **env_map}
            if svc_name == "megaui-collab" and "MEGA_COLLAB_BIND" not in env_map
            else env_map
        )
        kind, _eff_env, _ovr_all, overrides_port_env, _ovr_bind = cg._resolve_megaui_host_invocation(
            svc_name, base_env, service.get("command"), service.get("entrypoint"), svc_cfg=service, return_override_flags=True
        )
        port_key = "PORT" if role == "web" else "MEGA_COLLAB_PORT"
        is_plain_blank_port = (
            service.get("command") is None
            and service.get("entrypoint") is None
            and not service.get("volumes")
            and not _ovr_all
            and not str(_eff_env.get(port_key) or "").strip()
        )
        if kind not in ("server", "server_next_cli", "non_listening") and not is_plain_blank_port:
            raise ValueError(f"Cannot reassign host-network {role} port {old} -> {new}: unsupported command/entrypoint override.")
        if overrides_port_env:
            raise ValueError(f"Cannot reassign host-network {role} port {old} -> {new}: command wrapper overrides listener environment.")
    if role == "web":
        cur_port = current.get("PORT")
        if (cur_port is None and str(old) == "7001") or (cur_port is not None and str(cur_port) == str(old)):
            bucket.setenv("PORT", new)
    if role == "collab":
        cur_collab = current.get("MEGA_COLLAB_PORT")
        if (cur_collab is None and str(old) == "7002") or (cur_collab is not None and str(cur_collab) == str(old)):
            bucket.setenv("MEGA_COLLAB_PORT", new)


def _format_port_yaml_scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return yq(value)


def _render_port_entry(entry, new_published=None):
    host_ip, published, target, proto = _parse_port_entry(entry)
    used = published if new_published is None else str(new_published)
    did_change = used != published
    known_short_keys = {"host_ip", "published", "target", "protocol", "mode"}
    if isinstance(entry, dict):
        mode_val = entry.get("mode")
        extra_keys = set(entry.keys()) - known_short_keys
        is_short_compatible = (
            bool(used)
            and bool(host_ip)
            and ":" not in host_ip
            and (mode_val is None or str(mode_val).strip().lower() == "ingress")
            and not entry.get("name")
            and not entry.get("app_protocol")
            and not extra_keys
        )
        if not is_short_compatible:
            copied = dict(entry)
            if did_change:
                copied["published"] = used
            return copied, did_change
    if host_ip:
        spec = f"{host_ip}:{used}:{target}" if used else f"{host_ip}::{target}"
    else:
        spec = f"{used}:{target}" if used else f"{target}"
    if proto != "tcp":
        spec += f"/{proto}"
    return spec, did_change


def publish_updates(bucket, service, old, new, target_port=None):
    ports = service.get("ports") or []
    if not ports or str(old) == str(new):
        return
    rendered = []
    changed = False
    for entry in ports:
        _host_ip, published, target, proto = _parse_port_entry(entry)
        matches_target = target_port is None or str(target) == str(target_port)
        next_pub = str(new) if (proto == "tcp" and matches_target and published == str(old)) else None
        rendered_item, did_change = _render_port_entry(entry, next_pub)
        if did_change:
            changed = True
        rendered.append(rendered_item)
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
        if bucket.health_test is not None or bucket.initdb_grace:
            lines.append("    healthcheck:")
        if bucket.initdb_grace:
            lines.append("      start_period: 120s")
        if bucket.health_test is not None:
            lines.append("      test: [" + ", ".join(yq(item) for item in bucket.health_test) + "]")
        if bucket.ports is not None:
            lines.append("    ports: !override")
            for item in bucket.ports:
                if isinstance(item, dict):
                    tgt_val = item.get("target")
                    tgt_str = (
                        str(tgt_val)
                        if isinstance(tgt_val, int) and not isinstance(tgt_val, bool)
                        else yq(tgt_val if tgt_val is not None else "")
                    )
                    lines.append("      - target: " + tgt_str)
                    ordered_keys = ["published", "host_ip", "protocol", "mode", "name", "app_protocol"]
                    extra_keys = sorted(k for k in item.keys() if k not in ordered_keys and k != "target")
                    for k in ordered_keys + extra_keys:
                        val = item.get(k)
                        if val is None or (k == "published" and val == ""):
                            continue
                        lines.append(f"        {k}: " + _format_port_yaml_scalar(val))
                else:
                    lines.append("      - " + yq(item))
        if bucket.volumes is not None:
            lines.append("    volumes: !override")
            for item in bucket.volumes:
                if isinstance(item, dict):
                    lines.append("      - type: " + yq(item.get("type") or "volume"))
                    if item.get("source"):
                        lines.append("        source: " + yq(item["source"]))
                    lines.append("        target: " + yq(item["target"]))
                    if item.get("read_only") is True:
                        lines.append("        read_only: true")
                else:
                    lines.append("      - " + yq(item))
    if not wrote:
        return ""
    return "\n".join(lines) + "\n"


def environment_block(self):
    return bool(self.env)


ServiceOverride.environment_block = environment_block


def spec_value(name):
    return os.environ.get(name, "")


def normalize_volume_dir_value(raw, cwd=None):
    text = str(raw).strip()
    if text == "" or text.lower() in ("default", "-", "默认"):
        return ""
    if any(ord(ch) < 32 for ch in text):
        raise ValueError(ui_text("目录路径不能包含控制字符。", "Directory paths cannot contain control characters."))
    expanded = os.path.expanduser(text)
    if not expanded.startswith("/"):
        base = cwd or os.getcwd()
        expanded = os.path.join(base, expanded)
    normalized = os.path.normpath(expanded)
    if normalized.startswith("//"):
        normalized = "/" + normalized.lstrip("/")
    if not normalized.startswith("/"):
        raise ValueError(ui_text("目录路径必须是有效的绝对路径。", "Directory path must resolve to an absolute path."))
    if normalized == "/":
        raise ValueError(ui_text("不能使用根目录 / 作为数据卷目录。", "Cannot use root directory / as a volume directory."))
    if os.path.exists(normalized) and not os.path.isdir(normalized):
        raise ValueError(ui_text("该路径已存在且不是目录：", "Path exists and is not a directory: ") + normalized)
    return normalized


def cmd_normalize_volume_dir(raw, cwd):
    try:
        print(normalize_volume_dir_value(raw, cwd))
        return 0
    except ValueError as error:
        return die(str(error))


# [oci].max_upload_chunk_bytes caps one blob upload request; docker push sends a
# layer per request, so this is the largest pushable layer. The server default is 1 GiB.
OCI_MAX_UPLOAD_DEFAULT = 1024 ** 3


def parse_size(raw):
    text = str(raw).strip()
    if not schema.SIZE_RE.fullmatch(text):
        raise ValueError(ui_text("请输入大小，例如 1G、512M 或字节数。", "Enter a size such as 1G, 512M or a number of bytes."))
    try:
        return schema.parse_byte_size(text, minimum=1024 ** 2, maximum=64 * 1024 ** 3)
    except ValueError as exc:
        if "at most" in str(exc) or "between" in str(exc):
            raise ValueError(ui_text("单层上限需要在 1M 到 64G 之间。", "The layer limit must be between 1M and 64G.")) from None
        raise ValueError(ui_text("请输入大小，例如 1G、512M 或字节数。", "Enter a size such as 1G, 512M or a number of bytes.")) from None


def cmd_normalize_size(raw):
    try:
        print(parse_size(raw))
        return 0
    except ValueError as error:
        return die(str(error))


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
        if name not in services:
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
        targets = (service_name, *UPGRADE_SERVICES) if repo == "mega2" else (service_name,)
        for target in targets:
            if target in services and image and image != services[target].get("image", DEFAULT_IMAGES[repo]):
                bucket(target).image = image

    for feature in ("OCI", "ARTIFACTS"):
        enabled = spec_value(f"DL_{feature}_ENABLED")
        if enabled:
            if enabled not in ("true", "false"):
                return die(ui_text(f"{feature} 设置必须为 true 或 false。", f"{feature} must be true or false."))
            bucket("mega2").setenv(f"MEGA_{feature}__ENABLED", enabled)

    if spec_value("DL_OCI_ENABLED") == "true" and spec_value("DL_OCI_MAX_UPLOAD"):
        try:
            limit = parse_size(spec_value("DL_OCI_MAX_UPLOAD"))
        except ValueError as error:
            return die(str(error))
        current = env_of(services.get("mega2") or {}).get("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", str(OCI_MAX_UPLOAD_DEFAULT))
        if str(limit) != current.strip():
            bucket("mega2").setenv("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", limit)

    if mode == "storage":
        admin = spec_value("DL_ADMIN").strip()
        if admin and admin != "mega2":
            bucket("mega2").setenv("MEGA_MONOREPO__ADMIN", admin)

    if mode == "megaui" and "megaui-next" in services:
        web = bucket("megaui-next")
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
        for name, key in (("megaui-next", "HOSTNAME"), ("megaui-collab", "MEGA_COLLAB_BIND")):
            if _effective_network_mode(services, name) == "host" and env_of(services.get(name) or {}).get(key) != "127.0.0.1":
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
            is_owner_host = _effective_network_mode(services, owner_name) == "host"
            try:
                listen_updates(target, owner, role, old, new, is_host_net=is_owner_host)
            except ValueError as error:
                return die(str(error))
            publish_updates(target, owner, old, new, target_port=_role_target_port(owner, role, is_host=is_owner_host))
        for service_name, key in LOOPBACK_KEYS[role]:
            service = services.get(service_name)
            if service is None:
                continue
            current = env_of(service).get(key)
            if current is None:
                continue
            updated = rewrite_auto_loopback_env(key, current, old, new)
            if updated != current:
                bucket(service_name).setenv(key, updated)

    web_port = chosen_ports.get("web")
    if (
        web_port
        and web_port != originals.get("web")
        and "megaui-collab" in services
        and "megaui-next" in services
    ):
        collab = services["megaui-collab"]
        authz = env_of(collab).get("MEGA_COLLAB_AUTHZ_URL")
        if authz:
            parsed = urllib.parse.urlsplit(authz)
            if parsed.hostname not in ("localhost", "127.0.0.1", "megaui-next"):
                endpoint = parsed.netloc
            elif _effective_network_mode(services, "megaui-collab") == "host":
                endpoint = "127.0.0.1:" + web_port
            else:
                endpoint = "megaui-next:" + env_of(services["megaui-next"]).get("PORT", "7001")
            updated = parsed._replace(netloc=endpoint).geturl()
            if updated != authz:
                bucket("megaui-collab").setenv("MEGA_COLLAB_AUTHZ_URL", updated)

    collab_old = originals.get("collab") or "7002"
    collab_new = chosen_ports.get("collab") or ""
    if mode == "megaui" and collab_new and collab_new != collab_old:
        web_env = env_of(services.get("megaui-next") or {})
        if "MEGA_COLLAB_BROWSER_URL" not in web_env:
            if collab_new != "7002":
                bucket("megaui-next").setenv("MEGA_COLLAB_BROWSER_URL", "ws://127.0.0.1:" + collab_new)
        else:
            current_browser_url = web_env["MEGA_COLLAB_BROWSER_URL"]
            updated_browser_url = rewrite_auto_loopback_env(
                "MEGA_COLLAB_BROWSER_URL", current_browser_url, collab_old, collab_new
            )
            if updated_browser_url != current_browser_url:
                bucket("megaui-next").setenv("MEGA_COLLAB_BROWSER_URL", updated_browser_url)

    ssh_enabled = spec_value("DL_SSH_ENABLED").strip().lower() == "true"
    ssh_port = spec_value("DL_PORT_SSH").strip()
    if ssh_enabled:
        if not ssh_port.isdecimal() or not (1024 <= int(ssh_port) <= 65535):
            return die(ui_text("SSH 端口需要是 1024–65535 的整数。", "SSH port must be an integer from 1024 to 65535."))
        mega2_svc = services.get("mega2") or {}
        is_host = _effective_network_mode(services, "mega2") == "host"
        base_cmd = _split_argv_field(mega2_svc.get("command"))
        prefix = base_cmd[: base_cmd.index("service")] if "service" in base_cmd else []
        base_host = command_flag_value(mega2_svc, "--host") or ("127.0.0.1" if is_host else "0.0.0.0")
        base_http_port = _mega2_http_target_port(mega2_svc, is_host=is_host)
        http_old = originals.get("mega2", base_http_port)
        http_chosen = chosen_ports.get("mega2") or http_old
        http_cmd_port = http_chosen if is_host else base_http_port
        base_ssh_target = _mega2_ssh_target_port(mega2_svc)
        ssh_cmd_port = ssh_port if is_host else base_ssh_target
        desired_service_args = [
            "service", "multi", "http", "ssh",
            "--host", base_host,
            "-p", http_cmd_port,
            "--ssh-port", ssh_cmd_port,
        ]
        ep_argv = _split_argv_field(mega2_svc.get("entrypoint"))
        if ep_argv:
            ep_tail = _peel_entrypoint_tail(ep_argv)
            if ep_tail == []:
                desired_cmd = prefix + desired_service_args
            elif ep_tail == ["service"]:
                desired_cmd = desired_service_args[1:]
            elif ep_tail == ["service", "multi"]:
                desired_cmd = desired_service_args[2:]
            else:
                return die(ui_text(
                    "无法在不修改 mega2 entrypoint 的情况下启用 SSH。",
                    "Cannot rewrite mega2 command for SSH without modifying service entrypoint.",
                ))
        else:
            desired_cmd = prefix + desired_service_args
        if desired_cmd != base_cmd or isinstance(mega2_svc.get("command"), str):
            bucket("mega2").command = desired_cmd
        if not is_host:
            existing_ports = mega2_svc.get("ports") or []
            rendered_ports = []
            found_http = False
            found_ssh = False
            ports_changed = False
            old_http = first_published(mega2_svc, target=str(http_cmd_port))
            old_ssh = first_published(mega2_svc, target=str(ssh_cmd_port))
            for entry in existing_ports:
                _host_ip, entry_pub, entry_target, entry_proto = _parse_port_entry(entry)
                if entry_proto == "tcp" and entry_target == str(http_cmd_port) and old_http is not None and entry_pub == str(old_http):
                    found_http = True
                    item, did_change = _render_port_entry(entry, http_chosen)
                    rendered_ports.append(item)
                    if did_change:
                        ports_changed = True
                elif entry_proto == "tcp" and entry_target == str(ssh_cmd_port) and old_ssh is not None and entry_pub == str(old_ssh):
                    found_ssh = True
                    item, did_change = _render_port_entry(entry, ssh_port)
                    rendered_ports.append(item)
                    if did_change:
                        ports_changed = True
                else:
                    item, _ = _render_port_entry(entry, None)
                    rendered_ports.append(item)
            if not found_http:
                rendered_ports.insert(0, f"127.0.0.1:{http_chosen}:{http_cmd_port}")
                ports_changed = True
            if not found_ssh:
                rendered_ports.append(f"127.0.0.1:{ssh_port}:{ssh_cmd_port}")
                ports_changed = True
            if ports_changed:
                bucket("mega2").ports = rendered_ports
        mega_env = env_of(mega2_svc)
        desired_rp = "true" if mode == "megaui" else "false"
        if mega_env.get("MEGA_GIT__SSH_RECEIVE_PACK") != desired_rp:
            bucket("mega2").setenv("MEGA_GIT__SSH_RECEIVE_PACK", desired_rp)
        desired_lfs = f"http://127.0.0.1:{http_chosen}"
        if "MEGA_LFS__SSH__HTTP_URL" not in mega_env:
            bucket("mega2").setenv("MEGA_LFS__SSH__HTTP_URL", desired_lfs)
        else:
            current_lfs = mega_env["MEGA_LFS__SSH__HTTP_URL"]
            updated_lfs = rewrite_auto_loopback_env("MEGA_LFS__SSH__HTTP_URL", current_lfs, http_old, http_chosen)
            if updated_lfs != current_lfs:
                bucket("mega2").setenv("MEGA_LFS__SSH__HTTP_URL", updated_lfs)

    chosen_vols = {}
    seen_vol_dirs = {}
    for _, service_name, target_path, env_key, _ in VOLUME_SPECS:
        raw_vol = spec_value(env_key).strip()
        if not raw_vol:
            continue
        if service_name not in services:
            continue
        try:
            host_dir = normalize_volume_dir_value(raw_vol)
        except ValueError as error:
            return die(str(error))
        if not host_dir:
            continue
        if host_dir in seen_vol_dirs:
            other = seen_vol_dirs[host_dir]
            return die(ui_text(
                f"数据卷目录重复（{other} 与 {service_name} 不能共用 {host_dir}）。",
                f"Duplicate volume directory ({other} and {service_name} cannot share {host_dir}).",
            ))
        seen_vol_dirs[host_dir] = service_name
        chosen_vols[service_name] = (target_path, host_dir)

    if "mega2" in chosen_vols:
        for service_name in UPGRADE_SERVICES:
            if service_name not in services:
                continue
            mounts = services[service_name].get("volumes") or []
            if service_name == "mega2-data-migrate" or any(
                isinstance(v, dict) and v.get("target") == "/var/lib/mega2" for v in mounts
            ):
                chosen_vols[service_name] = chosen_vols["mega2"]

    for service_name, (target_path, host_dir) in chosen_vols.items():
        existing = services[service_name].get("volumes") or []
        already_same = any(
            isinstance(entry, dict)
            and entry.get("target") == target_path
            and entry.get("type") == "bind"
            and entry.get("source") == host_dir
            for entry in existing
        )
        if already_same:
            continue
        updated_vols = []
        replaced = False
        for entry in existing:
            if isinstance(entry, dict) and entry.get("target") == target_path:
                updated_vols.append({"type": "bind", "source": host_dir, "target": target_path})
                replaced = True
            else:
                updated_vols.append(entry)
        if not replaced:
            updated_vols.append({"type": "bind", "source": host_dir, "target": target_path})
        bucket(service_name).volumes = updated_vols

    # Keep the initdb grace in the saved override so Compose retains the same PG service hash.
    if spec_value("DL_INITDB_GRACE") == "1":
        bucket("postgres").initdb_grace = True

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
    import subprocess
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


def _preissued_leaf_matches(root, bind, domain):
    from deploy_local.py import secrets_mgr as sm
    from deploy_local.py import tls_gateway
    try:
        root_path = tls_gateway._validate_root_arg(root)
        tls_gateway._require_regular_file(root_path / "ca" / "ca.crt", "TLS_CA_INVALID")
        tls_gateway._require_regular_file(root_path / "ca" / "key.pem", "TLS_CA_INVALID")
        tls_gateway._require_regular_file(root_path / "tls" / "server.crt", "TLS_LEAF_CREATE_FAILED")
        tls_gateway._require_regular_file(root_path / "tls" / "key.pem", "TLS_LEAF_CREATE_FAILED")
        tls_gateway._validate_ca_dir_and_state(root_path)
        tls_gateway._validate_tls_releases_dir(root_path)
        tls_gateway._validate_tls_dir_targets(root_path / "tls")
        matched_release = tls_gateway._matching_auto_ca_release_dir(root_path)
        if matched_release is None:
            return False
        return tls_gateway._release_matches_request(root_path, matched_release, bind, domain or None)
    except (OSError, ValueError, sm.Refusal, schema.ConfigError):
        return False


def issue_certificate(root, release, bind, domain):
    """The signer never enters a container. Cert/key pairs are published together."""
    from deploy_local.py import tls_gateway
    tls_gateway.ensure_auto_ca(root, bind_ip=bind, domain=domain or None, dry_run=False)


# The gateway never mounts a host credential or the installer's state directory
# in the application. Each deployment gets a new pair of read-only volumes.
PRIVATE_LABEL = "ai.gitmega.deploy-local.private"
CONFIG_DIR = "/etc/mega2"
SECRET_DIR = "/run/secrets"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def private_source(path):
    info = path.lstat()
    require(
        stat.S_ISREG(info.st_mode)
        and info.st_uid == os.geteuid()
        and stat.S_IMODE(info.st_mode) in (0o400, 0o600)
        and info.st_size > 0,
        "Expected a nonempty private file owned by the installer user (0400 or 0600)",
    )


def _docker_cmd(*args):
    endpoint = os.environ.get("ENGINE_ENDPOINT", "").strip()
    return ["docker", "--host", endpoint, *args] if endpoint else ["docker", *args]


def engine(*args):
    return subprocess.check_output(_docker_cmd(*args), text=True, timeout=180).strip()


def inspect_resource(kind, ref):
    item, = json.loads(engine(kind, "inspect", ref))
    return item


def private_volumes(overlay):
    return {
        v["name"]
        for k, v in overlay.get("volumes", {}).items()
        if k in ("mega2-config", "mega2-secrets") and v.get("external")
    }


def retire_private(project, manifest):
    # Never enumerate or remove unrelated project volumes. A live reference
    # (including a stopped container) prevents deletion.
    path = Path(manifest)
    active = private_volumes(json.loads(path.read_text(encoding="utf-8"))) if path.is_file() else set()
    owned = engine("volume", "ls", "-q", "--filter", "label=" + PRIVATE_LABEL + "=" + project)
    for name in set(owned.splitlines()) - active:
        require(re.fullmatch(r"mega2-(config|secrets)-[a-f0-9]{32}", name), "Unexpected private volume name")
        labels = inspect_resource("volume", name).get("Labels") or {}
        require(
            labels.get(PRIVATE_LABEL) == project and labels.get(PRIVATE_LABEL + ".name") == name,
            "Unrecognized private volume",
        )
        if not engine("ps", "-aq", "--filter", "volume=" + name):
            engine("volume", "rm", name)
    return 0


def bind_arg(path, target):
    require("," not in str(path), "A bind path cannot contain commas")
    return "type=bind,source=" + str(path) + ",target=" + target


def isolated(image, user, mounts, script, *args):
    engine(
        "run", "--rm", "--network", "none", "--pull", "never", "--user", user,
        "--entrypoint", "/bin/sh", *mounts, image, "-ec", script, "installer", *args,
    )


def prepare_data(path, image):
    path = Path(path)
    require(
        path.is_absolute() and not path.is_symlink() and path.resolve() == path,
        "Use a dedicated data directory without symlinks",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        fresh = False
    else:
        fresh = True
    identity = path.lstat()
    require(path.is_dir() and not path.is_symlink(), "Invalid data directory")
    mount = ["--mount", bind_arg(path, "/target")]
    if fresh:
        # The nonce proves that the daemon sees the very directory just created.
        marker = ".install-" + secrets.token_hex(16)
        with (path / marker).open("x"):
            pass
        if os.geteuid() == 0:
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                require(
                    os.listdir(fd) == [marker] and os.path.samestat(identity, os.fstat(fd)),
                    "New data directory was replaced or populated",
                )
                os.unlink(marker, dir_fd=fd)
                os.fchown(fd, 10001, 10001)
            finally:
                os.close(fd)
        else:
            isolated(
                image, "0:0", mount,
                """
                cd /target
                test "$(ls -A)" = "$1"
                test -f "$1"
                test ! -L "$1"
                rm -- "$1"
                test -z "$(ls -A)"
                chown -h 10001:10001 /target
                """,
                marker,
            )
    isolated(
        image, "10001:10001", mount,
        'file=$(mktemp /target/.access.XXXXXXXX); rm -- "$file"',
    )
    require(os.path.samestat(identity, path.lstat()), "Data directory changed during installation")


def deliver_private(project, overlay, image):
    files = overlay["x-mega2-private"]
    config = overlay["volumes"]["mega2-config"]["name"]
    secret = overlay["volumes"]["mega2-secrets"]["name"]
    mounts = [
        "--mount", "type=volume,source=" + config + ",target=/config,volume-nocopy",
        "--mount", "type=volume,source=" + secret + ",target=/secrets,volume-nocopy",
    ]
    targets = []
    for name, source in files.items():
        private_source(Path(source))
        require(
            name in ("config.gateway.toml", "mega2-push-token", "admin-token", "rustfs-secret"),
            "Unexpected private input",
        )
        mounts.extend(["--mount", bind_arg(source, "/input/" + name) + ",readonly"])
        targets.append(("/config/" if name.endswith(".toml") else "/secrets/") + name)
    for name in (config, secret):
        require(name not in engine("volume", "ls", "-q").splitlines(), "Private volume collision")
        engine(
            "volume", "create",
            "--label", PRIVATE_LABEL + "=" + project,
            "--label", PRIVATE_LABEL + ".name=" + name,
            name,
        )
        labels = inspect_resource("volume", name)["Labels"]
        require(
            labels.get(PRIVATE_LABEL) == project and labels.get(PRIVATE_LABEL + ".name") == name,
            "Volume ownership mismatch",
        )
    isolated(
        image, "0:0", mounts,
        """
        umask 077
        publish() {
            test -f "$1"
            test -s "$1"
            test ! -L "$1"
            install -o 10001 -g 10001 -m 0400 "$1" "$2.tmp"
            mv -T "$2.tmp" "$2"
        }
        test -z "$(ls -A /config)"
        test -z "$(ls -A /secrets)"
        publish /etc/mega2/config.toml /config/config.toml
        publish /etc/mega2/config-review.toml /config/config-review.toml
        for target do publish "/input/${target##*/}" "$target"; done
        chmod 0500 /config /secrets
        chown 10001:10001 /config /secrets
        """,
        *targets,
    )
    readonly = ["--mount", mounts[1] + ",readonly", "--mount", mounts[3] + ",readonly"]
    isolated(
        image, "10001:10001", readonly,
        """
        for dir in /config /secrets; do test "$(stat -c %u:%g:%a "$dir")" = 10001:10001:500; done
        for f do
            test "$(stat -c %u:%g:%a "$f")" = 10001:10001:400
            test -s "$f"
            cat "$f" >/dev/null
        done
        """,
        "/config/config.toml", "/config/config-review.toml", *targets,
    )


def project_container(project, service):
    ids = engine(
        "ps", "-aq", "--no-trunc",
        "--filter", "label=com.docker.compose.project=" + project,
        "--filter", "label=com.docker.compose.service=" + service,
        "--filter", "label=com.docker.compose.oneoff=False",
    ).splitlines()
    if not ids:
        return None
    cid, = ids
    obj = inspect_resource("container", cid)
    require(obj["Id"] == cid, "Container identity changed")
    return obj


def mounted(config, service, target):
    mount, = (v for v in config["services"][service]["volumes"] if v["target"] == target)
    if mount["type"] == "volume":
        return "volume", config["volumes"][mount["source"]]["name"]
    require(mount["type"] == "bind", "Persistent storage required")
    return "bind", mount["source"]


def redis_state(config):
    project = config["name"]
    redis = project_container(project, "redis")
    postgres = project_container(project, "postgres")
    result = {}
    for service, obj, target in (("postgres", postgres, "/var/lib/postgresql"), ("redis", redis, "/data")):
        require(
            obj and obj["State"]["Running"] and obj["State"]["Health"]["Status"] == "healthy",
            "Start and verify PostgreSQL and persistent Redis before manual recovery",
        )
        kind, source = mounted(config, service, target)
        mount, = (m for m in obj["Mounts"] if m["Destination"] == target)
        require(
            mount["Type"] == kind
            and mount["Name" if kind == "volume" else "Source"] == source
            and mount["RW"],
            "Persistent mount changed",
        )
        if kind == "volume":
            labels = inspect_resource("volume", source)["Labels"] or {}
            require(labels.get("com.docker.compose.project") == project, "Unexpected volume owner")
        # Confirm that the jobs actually target this project's data plane.
        field = "MEGA_REDIS__URL" if service == "redis" else "MEGA_DATABASE__DB_URL"
        endpoint = env_of(config["services"]["mega2"])[field]
        require(
            endpoint == env_of(config["services"]["mega2-snowflake-cutover"])[field],
            "Application and migration endpoints differ",
        )
        url = urllib.parse.urlsplit(endpoint)
        port = 6379 if service == "redis" else 5432
        require(
            url.path in (("", "/0") if service == "redis" else ("/mega2",)),
            "Check the selected database",
        )
        if config["services"]["mega2"].get("network_mode") == "host":
            bindings = obj["NetworkSettings"]["Ports"][str(port) + "/tcp"]
            require(
                url.hostname == "127.0.0.1"
                and {"HostIp": url.hostname, "HostPort": str(url.port)} in bindings,
                "Use the running service ports for recovery",
            )
        else:
            require((url.hostname, url.port) == (service, port), "Use project-local service addresses")
        result[service] = [obj["Id"], kind, source]
    cid = redis["Id"]
    for field, value in (("appendonly", "yes"), ("appendfsync", "always"), ("maxmemory-policy", "noeviction")):
        setting = engine("exec", cid, "redis-cli", "--raw", "CONFIG", "GET", field)
        require(setting.splitlines() == [field, value], "Redis must use AOF, always and noeviction")
    info = engine("exec", cid, "redis-cli", "--raw", "INFO", "server")
    result["run_id"] = re.search(r"^run_id:([a-f0-9]{40})$", info, re.M)[1]
    return result


def matches_generation(state, db_id, generation):
    cid = state["redis"][0]

    def read(*cmd):
        return engine("exec", cid, "redis-cli", "--raw", *cmd)

    return (
        read("GET", "mega2:snowflake:allocator_version:" + db_id) == "v2"
        and read("GET", "mega2:snowflake:generation:" + db_id) == generation
        and int(read("HLEN", "mega2:snowflake:hwm:v2")) >= 66
    )


_VOLUME_RECREATE_PROMPT_RE = re.compile(
    r'^(?:Volume "[^"]+" exists but doesn\'t match configuration in compose file\. '
    r'Recreate \(data will be lost\)\?\s*)+'
)


def run_job(compose, project, service, image, *args):
    nonce = secrets.token_hex(16)
    label = "ai.gitmega.deploy-local.job=" + nonce

    def jobs():
        return engine("ps", "-aq", "--no-trunc", "--filter", "label=" + label).splitlines()

    require(not jobs(), "One-off job label collision")
    try:
        cid = compose(
            "--profile", "upgrade", "run", "-d", "--no-deps", "--pull", "never",
            "--label", label, service, *args,
        )
        cid = _VOLUME_RECREATE_PROMPT_RE.sub("", cid).strip()
        require(re.fullmatch("[0-9a-f]{64}", cid) and jobs() == [cid], "Unexpected one-off job")
        obj = inspect_resource("container", cid)
        require(obj["Image"] == image, "Job image mismatch")
        print(service, "image", image, flush=True)
        # A large retained volume can take much longer than a startup probe.
        status = subprocess.check_output(_docker_cmd("wait", cid), text=True).strip()
        if status != "0" or inspect_resource("container", cid)["State"]["OOMKilled"]:
            # Only log known error codes. Never copy raw service output into the install log.
            logs = subprocess.check_output(
                _docker_cmd("logs", "--tail", "100", cid),
                text=True, stderr=subprocess.STDOUT, timeout=30,
            )
            codes = re.findall(
                r"\bsnowflake_(?:recovery_(?:bound|busy|app_clock|redis_clock)|"
                r"history_bound_required|join_(?:generation|bound|leases|instance|rejected))\b",
                logs,
            )
            reason = codes[-1] if codes else "exit " + status
            raise ValueError(f"{service} failed ({reason}). Verify the backup, writer shutdown and recovery bound.")
        return engine("logs", cid)
    finally:
        for cid in jobs():
            obj = inspect_resource("container", cid)
            labels = obj["Config"]["Labels"]
            require(
                obj["Id"] == cid
                and labels["com.docker.compose.project"] == project
                and labels["com.docker.compose.service"] == service,
                "Unexpected job owner",
            )
            require(not obj["State"]["Running"], "Job still active. Inspect it before retrying: " + cid)
            engine("rm", "-v", cid)
        require(not jobs(), "Job cleanup incomplete")


def prepare_stack(state, gateway, pull, action, *cmd):
    os.umask(0o077)
    root = Path(state)
    receipt = root / "snowflake.json"

    def compose(*args):
        return subprocess.check_output(
            [*cmd, *args], stdin=subprocess.DEVNULL, text=True, timeout=600
        ).strip()

    config = json.loads(compose("--profile", "upgrade", "config", "--format", "json"))
    project = config["name"]
    services = config["services"]
    app_svc = services["mega2"]
    migration, cutover = UPGRADE_SERVICES
    writers = [s for s in ("megaui-next", "megaui-collab", "mega2") if s in services]
    containers = engine("ps", "-aq", "--filter", "label=com.docker.compose.project=" + project)
    require(
        not engine(
            "ps", "-q",
            "--filter", "label=com.docker.compose.project=" + project,
            "--filter", "label=ai.gitmega.deploy-local.job",
        ),
        "Wait for the active upgrade job",
    )
    require(all(s in services for s in UPGRADE_SERVICES), "Use an updated template with upgrade jobs")
    image = app_svc["image"]
    require(all(services[s]["image"] == image for s in UPGRADE_SERVICES), "Upgrade image mismatch")
    through = os.environ.get("MEGA2_DEPLOY_RECOVER_THROUGH_MS", "")
    join = os.environ.get("MEGA2_DEPLOY_JOIN_GENERATION", "")
    require(not join or through, "Joining a generation requires an audited upper bound")
    fresh = action in ("create", "wipe") and not containers and not through
    if receipt.exists() and action != "wipe":
        fresh = False
    volumes = set(engine("volume", "ls", "-q").splitlines())
    for service, target in (
        ("postgres", "/var/lib/postgresql"),
        ("redis", "/data"),
        ("mega2", "/var/lib/mega2"),
        ("rustfs", "/data"),
    ):
        kind, source = mounted(config, service, target)
        if kind == "volume" and source in volumes:
            fresh = False
        if kind == "bind" and fresh and os.path.lexists(source):
            try:
                fresh = not any(Path(source).iterdir())
            except PermissionError:
                sm = _import_secrets_mgr()
                try:
                    src_info = os.lstat(source)
                except OSError:
                    src_info = None
                if src_info is None or not sm._is_fresh_empty_bind(Path(source), src_info):
                    raise ValueError(f"Cannot verify an empty {service} directory. Inspect its owner and history.") from None
    if pull != "never":
        compose("pull", "--policy", pull, "mega2")
    iid = inspect_resource("image", image)["Id"]
    if gateway:
        require(
            inspect_resource("image", iid)["Config"]["User"] in ("10001", "10001:10001"),
            "Choose an image with non-root gateway support",
        )
        deliver_private(project, json.loads(Path(gateway).read_text(encoding="utf-8")), iid)
    kind, source = mounted(config, "mega2", "/var/lib/mega2")
    if app_svc.get("network_mode") == "host":
        rustfs_kind, rustfs_source = mounted(config, "rustfs", "/data")
        if rustfs_kind == "bind":
            prepare_data(rustfs_source, iid)
        if kind == "bind":
            prepare_data(source, iid)
    if not fresh:
        # Check the live binding first. An unsafe or unverifiable generation
        # must still be fenced, even when the preflight itself fails.
        try:
            before = redis_state(config)
            if not through:
                require(receipt.is_file(), "Recovery receipt missing")
                record = json.loads(receipt.read_text(encoding="utf-8"))
                require(
                    record["identity"]["postgres"] == before["postgres"],
                    "PostgreSQL container or data mount changed",
                )
                require(
                    record["identity"] == before and matches_generation(before, record["db"], record["generation"]),
                    "Redis identity or Snowflake generation changed",
                )
        finally:
            if containers:
                compose("stop", *writers)
        require(redis_state(config) == before, "Backing service changed while stopping writers")
        if not through:
            require(
                matches_generation(before, record["db"], record["generation"]),
                "Snowflake generation changed while stopping writers",
            )
    if fresh:
        compose("up", "-d", "--wait", "--pull", pull, "--no-deps", "postgres", "redis")
        before = redis_state(config)
    if kind == "volume":
        if source in volumes:
            labels = inspect_resource("volume", source).get("Labels") or {}
            require(labels.get("com.docker.compose.project") == project, "Unexpected data volume owner")
        require(mounted(config, migration, "/var/lib/mega2") == (kind, source), "Wrong migration volume")
        run_job(compose, project, migration, iid)
    if fresh or through:
        args = ["service", "migrate", "--confirm-snowflake-cutover"]
        if through:
            args += ["--recover-snowflake-through", through]
        if join:
            args += ["--join-snowflake-generation", join]
        output = run_job(compose, project, cutover, iid, *args)
        match = re.search(r"^snowflake_db_id=([0-9a-f]+) snowflake_generation=([0-9a-f-]{36})$", output, re.M)
        require(match and matches_generation(before, match[1], match[2]), "Cutover receipt mismatch")
        record = {"identity": before, "db": match[1], "generation": match[2]}
    require(redis_state(config) == before, "Backing service changed during cutover")
    tmp = root / ("receipt-" + secrets.token_hex(16))
    tmp.write_text(json.dumps(record) + "\n", encoding="utf-8")
    tmp.replace(receipt)
    compose("up", "-d", "--wait", "--pull", pull, "--no-deps", "rustfs")
    compose("up", "-d", "--wait", "--pull", pull, "--no-deps", "rustfs-init")
    require(redis_state(config) == before, "Redis identity changed before application startup")
    (root / "image.id").write_text(iid + "\n", encoding="utf-8")
    return 0


def verify_app(state, project):
    item = project_container(project, "mega2")
    require(
        item and item["Image"] == (Path(state) / "image.id").read_text(encoding="utf-8").strip(),
        "Running application image mismatch",
    )
    print("mega2 image", item["Image"])
    return 0


def gateway_overlay(
    config,
    dest,
    state,
    bind,
    domain,
    webport,
    gitport,
    objport,
    sshport="",
    *,
    reservation_id=None,
    owner_pid=None,
    install_lock=None,
    in_install_lock=False,
    install_lock_fd=None,
):
    import secrets
    import shutil
    import tempfile
    try:
        from deploy_local.py import tls_gateway
    except ImportError:
        from . import tls_gateway
    validate_address(bind, domain)
    os.umask(0o077)
    base = json.loads(Path(config).read_text())
    services_map = base.get("services") or {}
    platform = "linux" if _effective_network_mode(services_map, "mega2") == "host" else "macos"
    web = "megaui-next" in services_map
    role_meta = _effective_role_endpoint_meta(
        base, platform, "megaui" if web else "storage", strict_host=False, omit_unpublished_bridge=False
    )
    sshport = str(sshport).strip()
    entry_ports = ([webport] if web else []) + [gitport, objport] + ([sshport] if sshport else [])
    if (len(set(entry_ports)) != len(entry_ports)
            or not all(p.isdecimal() and 1024 <= int(p) <= 65535 for p in entry_ports)):
        raise ValueError(ui_text("对外端口无效或重复", "External ports must be valid and distinct."))
    root_path = tls_gateway._validate_root_arg(state)
    root = root_path
    eff_install_lock = install_lock
    eff_in_install_lock = bool(in_install_lock)
    eff_install_lock_fd = install_lock_fd
    if (
        not eff_in_install_lock
        and eff_install_lock is None
        and eff_install_lock_fd is None
        and os.environ.get("DL86_IN_INSTALL_LOCK") == "1"
    ):
        env_lock = (os.environ.get("DL86_INSTALL_LOCK") or "").strip()
        env_fd = (os.environ.get("DL86_INSTALL_LOCK_FD") or "").strip()
        env_fd_sig = env_fd.lstrip("0")
        if (
            not env_lock
            or not env_fd.isascii()
            or not env_fd.isdecimal()
            or not env_fd_sig
            or len(env_fd_sig) > 10
            or int(env_fd_sig, 10) < 3
        ):
            raise tls_gateway.sm.Refusal("TLS_ARGUMENT_INVALID")
        eff_install_lock = env_lock
        eff_in_install_lock = True
        eff_install_lock_fd = int(env_fd, 10)
    if owner_pid is not None:
        eff_owner_pid = tls_gateway._validate_owner_pid(owner_pid)
    elif "DL86_GATEWAY_OWNER_PID" not in os.environ:
        eff_owner_pid = os.getpid()
    else:
        eff_owner_pid = tls_gateway._validate_owner_pid(os.environ.get("DL86_GATEWAY_OWNER_PID"))
    dest_path = tls_gateway._validate_auto_ca_overlay_dest(root_path, dest, install_lock=eff_install_lock)
    tls_gateway.check_auto_ca_conflict(root_path)
    if os.path.lexists(root_path):
        tls_gateway._validate_reservations_dir(root_path)
    preissued = (
        os.environ.get("DL86_GATEWAY_PREISSUED") == "1"
        and _preissued_leaf_matches(root, bind, domain)
    )
    if not preissued and os.path.lexists(root_path):
        ca_state = tls_gateway._validate_ca_dir_and_state(root_path)
        tls_gateway._validate_tls_releases_dir(root_path)
        tls_gateway._validate_tls_dir_targets(root_path / tls_gateway.TLS_DIR_NAME)
        if ca_state == "present":
            tls_gateway._validate_existing_ca_crypto(
                root_path / tls_gateway.CA_DIR_NAME / tls_gateway.CA_CERT_NAME,
                root_path / tls_gateway.CA_DIR_NAME / tls_gateway.CA_KEY_NAME,
            )
    res_id = reservation_id or os.environ.get("DL86_GATEWAY_RESERVATION_ID") or secrets.token_hex(16)
    release_dir = tls_gateway.resolve_or_issue_auto_ca_release(
        root,
        bind_ip=bind,
        domain=domain or None,
        preissued=preissued,
        reservation_id=res_id,
        owner_pid=eff_owner_pid,
        overlay_path=dest_path,
        install_lock=eff_install_lock,
        in_install_lock=eff_in_install_lock,
        install_lock_fd=eff_install_lock_fd,
    )
    release = None
    overlay_bytes = None
    published = False
    try:
        with tls_gateway._tls_operation_locks(
            root,
            install_lock=eff_install_lock,
            in_install_lock=eff_in_install_lock,
            install_lock_fd=eff_install_lock_fd,
            blocking=True,
        ):
            release = Path(tempfile.mkdtemp(prefix="gateway-", dir=tls_gateway._validate_root_arg(root)))
            overlay_doc = tls_gateway.build_gateway_overlay_services(
                base, Path(release_dir).parents[1], release, bind, domain, webport, gitport, objport, sshport,
                tls_mounts=[tls_gateway._gateway_bind_mount(release_dir, "/etc/mega-tls")],
                platform=platform,
                role_meta=role_meta,
                return_document=True,
            )
            overlay_bytes = (json.dumps(overlay_doc, indent=2) + "\n").encode("utf-8")
            tls_gateway._validate_auto_ca_overlay_dest(root, dest_path, install_lock=eff_install_lock)
            staged = tls_gateway._stage_sibling_file(dest_path, overlay_bytes, mode=0o600)
            try:
                tls_gateway._publish_auto_ca_gateway_overlay_unlocked(
                    root, res_id, release_dir, staged, dest_path, install_lock=eff_install_lock
                )
                published = True
            finally:
                if staged.exists() or staged.is_symlink():
                    try:
                        staged.unlink()
                    except OSError:
                        pass
    except BaseException as exc:
        retain = bool(getattr(exc, "_retain_gateway_artifacts", False)) or published
        if not retain and overlay_bytes is not None:
            retain = tls_gateway._overlay_matches_expected_bytes(
                root,
                dest_path,
                overlay_bytes,
                install_lock=eff_install_lock,
                in_install_lock=eff_in_install_lock,
                install_lock_fd=eff_install_lock_fd,
            )
        if not retain:
            if release is not None:
                shutil.rmtree(release, ignore_errors=True)
            tls_gateway.release_auto_ca_reservation(
                root,
                res_id,
                expected_release_dir=release_dir,
                expected_pid=eff_owner_pid,
                expected_overlay_path=dest_path,
                install_lock=eff_install_lock,
                in_install_lock=eff_in_install_lock,
                install_lock_fd=eff_install_lock_fd,
            )
        raise


def audit_bindings(config):
    cg = _import_compose_gen()
    services = json.loads(Path(config).read_text())["services"]
    for name, service in services.items():
        if name == "nginx":
            continue
        if cg._compose_service_effective_replicas(service, service_name=name) <= 0:
            continue
        for port in service.get("ports", []):
            if port.get("host_ip") not in ("127.0.0.1", "::1"):
                raise ValueError(name + ui_text(" 有非回环宿主机端口，请先将它限制为回环", " has a published port outside loopback. Bind it to loopback first."))
        if _effective_network_mode(services, name) == "host":
            env = env_of(service)
            if name == "mega2":
                eff_argv = cg._effective_mega2_argv(service.get("command"), service.get("entrypoint"))
                if eff_argv and not cg._mega2_mounts_replace_runtime(eff_argv, svc_cfg=service):
                    try:
                        bindings, declares_complete = cg._parse_mega2_service_cmd_with_meta(eff_argv, strict=True)
                    except cg.ConfigError:
                        bindings, declares_complete = [], False
                    if declares_complete and all(b[2] in ("127.0.0.1", "::1") for b in bindings):
                        continue
            elif name in ("megaui-next", "megaui-collab"):
                base_env = {"MEGA_COLLAB_BIND": "0.0.0.0", **env} if name == "megaui-collab" and "MEGA_COLLAB_BIND" not in env else dict(env)
                kind, eff_env, _ov = cg._resolve_megaui_host_invocation(
                    name, base_env, service.get("command"), service.get("entrypoint"), svc_cfg=service
                )
                if kind == "non_listening":
                    continue
                if kind in ("server", "server_next_cli"):
                    try:
                        host_ip, _port = cg._resolve_megaui_host_endpoint(
                            name, eff_env, raise_on_invalid=True, next_cli=(kind == "server_next_cli")
                        )
                    except (ValueError, cg.ConfigError):
                        host_ip = None
                    if host_ip in ("127.0.0.1", "::1"):
                        continue
            elif name == "website-db-init":
                continue
            raise ValueError(name + ui_text(" 的 host 网络监听未限制为回环", " has a host-network listener outside loopback."))


# Terminal UI. The shell decides the mode once (MEGA2_TUI_MODE / MEGA2_TUI_COLOR):
# "rich" redraws menus and prompts in place on a left rail, "plain" writes the
# same structure line by line for dumb terminals, pipes and the wizard tests.
GLYPH = {"bar": "│", "end": "└", "active": "◆", "done": "◇", "cancel": "■", "warn": "▲",
         "info": "●", "on": "●", "off": "○"}
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def tui_config():
    mode = os.environ.get("MEGA2_TUI_MODE")
    if mode not in ("rich", "plain"):
        rich = (os.isatty(2) and os.environ.get("TERM", "dumb") not in ("", "dumb")
                and tui_columns(2) >= 60)
        mode = "rich" if rich else "plain"
    color = os.environ.get("MEGA2_TUI_COLOR")
    if color not in ("0", "1"):
        color = "1" if mode == "rich" and not os.environ.get("NO_COLOR") else "0"
    return mode == "rich", color == "1"


def tui_columns(*fds):
    for fd in fds or (2, 1, 0):
        try:
            return max(20, os.get_terminal_size(fd).columns)
        except OSError:
            continue
    return 80


class Paint:
    def __init__(self, enabled):
        self.enabled = enabled

    def __call__(self, code, text):
        if not self.enabled or not text:
            return text
        return "\033[" + code + "m" + text + "\033[0m"


def cell_width(ch):
    import unicodedata
    if unicodedata.combining(ch):
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def text_width(text):
    return sum(cell_width(ch) for ch in ANSI_RE.sub("", text))


def clip_text(text, width):
    if text_width(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        used += cell_width(ch)
        if used > width - 1:
            break
        out.append(ch)
    return "".join(out) + "…"


def screen_rows(lines, cols):
    return sum(max(1, -(-text_width(line) // cols)) for line in lines)


def split_hint(row):
    match = re.search(r"\s+·\s+", row)
    if not match:
        return row, ""
    return row[:match.start()], row[match.end():]


def read_key(fd):
    import select
    key = os.read(fd, 1)
    if key != b"\x1b":
        return key.decode("utf-8", "ignore")
    seq = b""
    while len(seq) < 8 and select.select([fd], [], [], 0.03)[0]:
        seq += os.read(fd, 8)
    if not seq:
        return "esc"
    return {b"[A": "up", b"OA": "up", b"[B": "down", b"OB": "down",
            b"[C": "right", b"OC": "right", b"[D": "left", b"OD": "left"}.get(seq, "")


def read_line(fd, echo=True):
    import termios
    before = termios.tcgetattr(fd)
    if not echo:
        quiet = termios.tcgetattr(fd)
        quiet[3] &= ~(termios.ECHO | termios.ECHONL)
        termios.tcsetattr(fd, termios.TCSANOW, quiet)
    try:
        data = b""
        while not data.endswith(b"\n"):
            chunk = os.read(fd, 4096)
            if not chunk:
                if not data:
                    raise SystemExit(1)
                break
            data += chunk
    finally:
        if not echo:
            termios.tcsetattr(fd, termios.TCSANOW, before)
    return data.decode("utf-8", "replace").rstrip("\n").rstrip("\r")


def interrupted():
    """Leave like an interrupted process so the shell runs its INT trap."""
    import signal
    sys.stderr.write("\033[?25h")
    sys.stderr.flush()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGINT)
    raise SystemExit(130)


class Rail:
    """One block on the rail: draw it, erase it, settle it into a summary."""

    def __init__(self):
        self.rich, color = tui_config()
        self.paint = Paint(color)
        self.out = sys.stderr
        self.rows = 0

    def cols(self):
        return tui_columns(2, 0)

    def bar(self, code="90"):
        return self.paint(code, GLYPH["bar"])

    def draw(self, lines, tail=""):
        """Write lines, then tail without a newline; the cursor stays after tail."""
        text = "\n".join(lines + [tail])
        self.out.write(text)
        self.out.flush()
        self.rows = screen_rows(lines + [tail], self.cols())

    def erase(self, rows=None):
        rows = self.rows if rows is None else rows
        self.out.write("\r" + ("\033[%dA" % (rows - 1) if rows > 1 else "") + "\033[J")

    def settle(self, title, value, state="done"):
        code, glyph = {"done": ("32", GLYPH["done"]), "cancel": ("31", GLYPH["cancel"])}[state]
        lines = [self.bar(), self.paint(code, glyph) + "  " + title,
                 self.bar() + "  " + self.paint("2", value)]
        self.out.write("\n".join(lines) + "\n")
        self.out.flush()
        return screen_rows(lines, self.cols())


def menu(title, default, rows):
    import termios
    import tty
    index = int(default)
    danger = [row.startswith("!") for row in rows]
    rows = [row[1:] if flag else row for row, flag in zip(rows, danger)]
    rail = Rail()
    paint = rail.paint
    fd = sys.stdin.fileno()
    chosen = os.environ.get("MEGA2_DEPLOY_LANG")
    digits = [str(i + 1) for i in range(len(rows))]
    if not rail.rich:
        while True:
            rail.out.write(GLYPH["bar"] + "\n" + GLYPH["active"] + "  " + title + "\n")
            for i, row in enumerate(rows):
                rail.out.write(GLYPH["bar"] + "  " + ("› " if i == index else "  ") + str(i + 1) + "  " + row + "\n")
            hint = ui_text("输入序号，回车使用选中项，q 退出 › ",
                           "Enter a number, press Enter for the selected item, or q to quit › ")
            rail.out.write(GLYPH["end"] + "  " + (hint if chosen else "1 中文 / 2 English [1] › "))
            rail.out.flush()
            key = sys.stdin.readline()
            if not key:
                raise SystemExit(130)
            key = key.strip()
            if key in ("q", "Q"):
                raise SystemExit(130)
            if key == "":
                return print(index + 1)
            if key in digits:
                return print(key)
            if key == "k":
                index = (index - 1) % len(rows)
            if key == "j":
                index = (index + 1) % len(rows)

    hint = (ui_text("↑↓ 移动 · Enter 确认 · 数字直选 · q 退出", "↑↓ move · Enter select · number to pick · q quit")
            if chosen else "↑↓ · Enter · 1 中文 / 2 English · q")
    width = len(digits[-1])

    def lines():
        cols = rail.cols()
        out = [rail.bar(), paint("36", GLYPH["active"]) + "  " + paint("1", title)]
        for i, row in enumerate(rows):
            label, note = split_hint(row)
            active = i == index
            tone = "31" if danger[i] else "36"
            radio = paint(tone, GLYPH["on"]) if active else paint("2", GLYPH["off"])
            prefix = rail.bar("36") + "  " + paint("2", digits[i].rjust(width)) + " " + radio + " "
            room = cols - 1 - text_width(prefix)
            label = clip_text(label, room)
            room -= text_width(label)
            if active:
                text = paint("1;31" if danger[i] else "1", label)
            else:
                text = paint("31", label) if danger[i] else label
            if note and room >= 8:
                text += "  " + paint("2", clip_text(note, room - 2))
            out.append(prefix + text)
        return out, paint("36", GLYPH["end"]) + "  " + paint("2", clip_text(hint, cols - 4))

    before = termios.tcgetattr(fd)
    choice = None
    try:
        rail.out.write("\033[?25l")
        tty.setcbreak(fd, termios.TCSANOW)
        rail.draw(*lines())
        while choice is None:
            key = read_key(fd)
            if key in ("q", "Q", "esc", "\x04"):
                rail.erase()
                rail.settle(title, ui_text("已退出", "Exited") if chosen else "已退出 / Exited", "cancel")
                raise SystemExit(130)
            if key in ("\r", "\n"):
                choice = index
            elif key in digits:
                choice = int(key) - 1
            elif key in ("up", "k", "left"):
                index = (index - 1) % len(rows)
            elif key in ("down", "j", "right", "\t"):
                index = (index + 1) % len(rows)
            else:
                continue
            rail.erase()
            if choice is None:
                rail.draw(*lines())
    except KeyboardInterrupt:
        rail.erase()
        rail.settle(title, ui_text("已中断", "Interrupted") if chosen else "已中断 / Interrupted", "cancel")
        termios.tcsetattr(fd, termios.TCSANOW, before)
        interrupted()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)
        rail.out.write("\033[?25h")
        rail.out.flush()
    rail.settle(title, split_hint(rows[choice])[0])
    print(choice + 1)


def prompt(kind, label, default, erase, error):
    """Ask for one line (text, secret) or a yes/no answer (confirm).

    Prints "<rows>:<reply>" where rows is the height of the settled block, so the
    shell can ask again in its place with a validation message after bad input.
    """
    rail = Rail()
    paint = rail.paint
    fd = sys.stdin.fileno()
    if not rail.rich:
        if kind == "confirm":
            label += " [y/N]"
        elif default:
            label += " [" + default + "]"
        rail.out.write(GLYPH["bar"] + "\n" + GLYPH["active"] + "  " + label + " › ")
        rail.out.flush()
        reply = read_line(fd, echo=kind != "secret")
        if kind == "secret":
            rail.out.write("\n")
        print("0:" + reply)
        return
    if int(erase or 0):
        rail.out.write("\033[%dA\r\033[J" % int(erase))
    tone = "33" if error else "36"
    head = paint(tone, GLYPH["warn"] if error else GLYPH["active"]) + "  " + paint("1", label)
    end = paint(tone, GLYPH["end"]) + ("  " + paint("33", error) if error else "")
    if kind == "confirm":
        reply = confirm(rail, head, end, label, tone)
        print("%d:%s" % (rail.settle(label, ui_text("是", "Yes") if reply else ui_text("否", "No")), "y" if reply else "n"))
        return
    lines = [rail.bar(), head]
    if default:
        lines.append(rail.bar(tone) + "  " + paint("2", clip_text(ui_text("回车使用 ", "Enter keeps ") + default, rail.cols() - 4)))
    field = rail.bar(tone) + "  " + paint(tone, "›") + " "
    rail.out.write("\n".join(lines + [field, end]))
    rail.out.write("\033[%dA\r\033[%dC" % (screen_rows([end], rail.cols()), text_width(field)))
    rail.out.flush()
    above = screen_rows(lines, rail.cols())
    try:
        reply = read_line(fd, echo=kind != "secret")
    except KeyboardInterrupt:
        rail.erase(above + 1)
        rail.settle(label, ui_text("已中断", "Interrupted"), "cancel")
        interrupted()
    if kind == "secret":
        rail.erase(above + 1)
        shown = "•" * min(len(reply), 8) if reply else ui_text("（未填写）", "(empty)")
    else:
        rail.erase(above + screen_rows([field + reply], rail.cols()) + 1)
        shown = reply.strip() or default or ui_text("（未填写）", "(empty)")
    print("%d:%s" % (rail.settle(label, shown), reply))


def confirm(rail, head, end, label, tone):
    import termios
    import tty
    paint = rail.paint
    fd = sys.stdin.fileno()
    value = False

    def lines():
        def option(text, on):
            return paint(tone, GLYPH["on"]) + " " + text if on else paint("2", GLYPH["off"] + " " + text)
        row = rail.bar(tone) + "  " + option(ui_text("是", "Yes"), value) + paint("2", "  /  ") + option(ui_text("否", "No"), not value)
        return [rail.bar(), head, row], end

    before = termios.tcgetattr(fd)
    try:
        rail.out.write("\033[?25l")
        tty.setcbreak(fd, termios.TCSANOW)
        rail.draw(*lines())
        while True:
            key = read_key(fd)
            if key in ("\r", "\n"):
                break
            if key in ("y", "Y"):
                value = True
                break
            if key in ("n", "N"):
                value = False
                break
            if key in ("q", "Q", "esc", "\x04"):
                rail.erase()
                rail.settle(label, ui_text("已退出", "Exited"), "cancel")
                raise SystemExit(130)
            if key in ("left", "right", "up", "down", "h", "l", "\t", " "):
                value = not value
                rail.erase()
                rail.draw(*lines())
    except KeyboardInterrupt:
        rail.erase()
        rail.settle(label, ui_text("已中断", "Interrupted"), "cancel")
        termios.tcsetattr(fd, termios.TCSANOW, before)
        interrupted()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, before)
        rail.out.write("\033[?25h")
    rail.erase()
    return value


def panel(kind, title, *cells):
    """Key/value card. Values may carry a state prefix: on:, off:, warn:, url:, dim:.

    A key that starts with # is a section heading; an empty key continues the
    previous row. Rich mode draws a box when it fits; otherwise the rail only.
    """
    rich, color = tui_config()
    paint = Paint(color)
    cols = tui_columns(1, 2, 0)
    pairs = list(zip(cells[0::2], cells[1::2]))
    keyw = max([text_width(k) for k, _ in pairs if k and not k.startswith("#")] or [0])

    def value_of(text):
        for prefix, code, glyph in (("on:", "32", GLYPH["on"]), ("off:", "2", GLYPH["off"]),
                                    ("warn:", "33", GLYPH["warn"]), ("url:", "36", ""), ("dim:", "2", "")):
            if text.startswith(prefix):
                text = text[len(prefix):]
                if not rich:
                    return text
                if prefix == "off:":
                    return paint(code, glyph + " " + text)
                return (paint(code, glyph) + " " + text) if glyph else paint(code, text)
        return text

    body = []
    for key, value in pairs:
        if key.startswith("#"):
            if body:
                body.append("")
            body.append(paint("1", key[1:]))
        elif key or value:
            body.append(paint("2", key + " " * (keyw - text_width(key))) + "  " + value_of(value) if keyw else value_of(value))
        else:
            body.append("")
    code, glyph = {"done": ("32", GLYPH["done"]), "info": ("36", GLYPH["info"]),
                   "ok": ("32", GLYPH["active"]), "warn": ("33", GLYPH["warn"])}[kind]
    head = paint(code, glyph) + "  " + paint("1", title)
    inner = max([text_width(row) for row in body] + [text_width(title) + 2])
    bar = paint("90", GLYPH["bar"])
    if rich and inner + 7 <= cols:
        lines = [bar, head + " " + paint("90", "─" * (inner + 1 - text_width(title)) + "╮"),
                 bar + " " * (inner + 4) + bar]
        lines += [bar + "  " + row + " " * (inner - text_width(row)) + "  " + bar for row in body]
        lines += [bar + " " * (inner + 4) + bar, paint("90", "├" + "─" * (inner + 4) + "╯")]
    else:
        lines = [bar, head] + [(bar + "  " + row) if row else bar for row in body]
    print("\n".join(lines))



def gateway_defaults(config):
    gateway = config.get("x-mega-gateway", {})
    ports = gateway.get("ports", {})
    return {
        "GATEWAY_IMAGE": gateway.get("image", "nginx:stable-alpine"),
        "PREFERRED_WEB": str(ports.get("web", 8443)),
        "PREFERRED_GIT": str(ports.get("git", 9443)),
        "PREFERRED_S3": str(ports.get("objects", 10443)),
        "PREFERRED_SSH": str(ports.get("ssh", 2222)),
    }


def _unescape_compose_env(mapping):
    return {k: v.replace("$$", "$") for k, v in mapping.items()}


def resolve_saved_compose_json(src_path, dst_path):
    """Resolve a standalone JSON Compose document and its raw env_files into a merged JSON model.

    Returns 0 on success, 3 when src_path is not a JSON Compose document (legacy YAML override),
    and 1 on validation/read errors.
    """
    sm = _import_secrets_mgr()
    cg = _import_compose_gen()
    src = Path(src_path)
    try:
        raw_text = sm.read_regular_text(src)
    except sm.Refusal as exc:
        return die(exc.code)
    if not raw_text.lstrip().startswith("{"):
        return 3
    try:
        doc = json.loads(raw_text)
    except ValueError as exc:
        return die(str(exc))
    if not isinstance(doc, dict) or not isinstance(doc.get("services"), dict):
        return die(ui_text("已保存的 Compose 配置格式无效。", "Saved Compose configuration is invalid."))
    services = doc["services"]
    if "website-next" in services and "megaui-next" not in services:
        services["megaui-next"] = services.pop("website-next")
    if (
        not any(isinstance(s, dict) and s.get("env_file") for s in services.values())
        and (not isinstance(services.get("mega2"), dict) or not services["mega2"].get("image"))
    ):
        return 3
    for svc_spec in services.values():
        if not isinstance(svc_spec, dict):
            continue
        inline_env = env_of(svc_spec)
        file_env = {}
        raw_env_files = svc_spec.get("env_file")
        if isinstance(raw_env_files, str):
            env_entries = [raw_env_files]
        elif isinstance(raw_env_files, list):
            env_entries = raw_env_files
        else:
            env_entries = []
        for entry in env_entries:
            if isinstance(entry, dict):
                raw_path = entry.get("path")
                is_required = entry.get("required", True) is not False
            elif isinstance(entry, str):
                raw_path = entry
                is_required = True
            else:
                continue
            if not isinstance(raw_path, str) or not raw_path:
                continue
            try:
                resolved_path = sm._resolve_compose_string(raw_path)
                env_path = Path(resolved_path)
                if not env_path.is_absolute():
                    env_path = src.parent / env_path
                if not os.path.lexists(env_path):
                    if is_required:
                        return die("INVALID_SERVICE_ENV")
                    continue
                for key, value in sm.read_env(env_path).items():
                    file_env[key] = value.replace("$", "$$")
            except sm.Refusal as exc:
                return die(exc.code)
        merged = dict(file_env)
        merged.update(inline_env)
        svc_spec["environment"] = merged
        svc_spec.pop("env_file", None)
    try:
        cg.write_generated(dst_path, json.dumps(doc, ensure_ascii=False, indent=2) + "\n", mode=0o600)
    except cg.ConfigError as exc:
        return die(exc.message if hasattr(exc, "message") else str(exc))
    return 0


OPERATOR_IMAGE_LABEL = "ai.gitmega.deploy-local.operator-image"


def _service_labels(service):
    labels = service.get("labels") or {}
    if isinstance(labels, dict):
        return labels
    parsed = {}
    if isinstance(labels, list):
        for item in labels:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                parsed[key] = value
    return parsed


def operator_image_ref(service):
    """Return the operator reference, restoring a tag that this installer pinned."""
    image = service.get("image") or ""
    saved = _service_labels(service).get(OPERATOR_IMAGE_LABEL)
    if isinstance(saved, str) and saved and "@sha256:" not in saved and image.startswith(saved + "@sha256:"):
        return saved
    return image


def load_choices(config, mode):
    config = json.loads(Path(config).read_text())
    services = config["services"]
    values = gateway_defaults(config)
    mega = services.get("mega2") or {}
    mega_img = operator_image_ref(mega)
    if mega_img:
        values["IMAGE_MEGA2"] = mega_img
    mega_env = _unescape_compose_env(env_of(mega))
    for feature in ("OCI", "ARTIFACTS"):
        values[f"{feature}_ENABLED"] = mega_env.get(f"MEGA_{feature}__ENABLED", "true").lower()
    values["OCI_MAX_UPLOAD"] = mega_env.get("MEGA_OCI__MAX_UPLOAD_CHUNK_BYTES", str(OCI_MAX_UPLOAD_DEFAULT)).strip()
    ssh_cmd = command_ssh_port(mega)
    values["SAVED_SSH_ACTIVE"] = "1" if ssh_cmd is not None else "0"
    is_host = _effective_network_mode(services, "mega2") == "host"
    ssh_target = ssh_cmd or _mega2_ssh_target_port(mega)
    ssh_pub = ssh_cmd if is_host else first_published(mega, target=ssh_target)
    if ssh_pub:
        values["SAVED_SSH_PORT"] = ssh_pub
    if mode == "megaui":
        web = _unescape_compose_env(env_of(services.get("megaui-next") or {}))
        is_feishu = (
            (web.get("AUTH_MODE") == "enterprise" and web.get("AUTH_PROVIDER") == "feishu")
            or bool(web.get("FEISHU_APP_ID"))
        )
        values["FEISHU_ENABLED"] = "1" if is_feishu else "0"
        fields = {"SITE_NAME": "MEGA_SITE_NAME", "GOOGLE_ID": "GOOGLE_CLIENT_ID",
                  "GOOGLE_SECRET": "GOOGLE_CLIENT_SECRET", "GITHUB_ID": "GITHUB_CLIENT_ID",
                  "GITHUB_SECRET": "GITHUB_CLIENT_SECRET", "EMAIL_PROVIDER": "EMAIL_PROVIDER",
                  "EMAIL_FROM": "EMAIL_DEFAULT_FROM", "SMTP_HOST": "SMTP_HOST", "SMTP_PORT": "SMTP_PORT",
                  "SMTP_USER": "SMTP_USER", "SMTP_PASS": "SMTP_PASS", "RESEND_KEY": "RESEND_API_KEY",
                  "ADMIN_EMAILS": "MEGAUI_SYSTEM_ADMIN_EMAILS", "AI_BASE": "AI_BASE_URL",
                  "AI_KEY": "AI_API_KEY", "AI_MODEL": "AI_MODEL"}
        values.update({k: web[v] for k, v in fields.items() if web.get(v)})
        for key, service in (("IMAGE_WEB", "megaui-next"), ("IMAGE_DBINIT", "website-db-init"),
                             ("IMAGE_COLLAB", "megaui-collab")):
            svc_img = operator_image_ref(services.get(service) or {})
            if svc_img:
                values[key] = svc_img
    else:
        values["FEISHU_ENABLED"] = "0"
        values["ADMIN_LIST"] = mega_env.get("MEGA_MONOREPO__ADMIN", "mega2")
    for _, service_name, target_path, _, choice_key in VOLUME_SPECS:
        service = services.get(service_name)
        if not service:
            continue
        for entry in service.get("volumes") or []:
            if isinstance(entry, dict) and entry.get("target") == target_path and entry.get("type") == "bind" and entry.get("source"):
                values[choice_key] = str(entry["source"]).replace("$$", "$")
                break
    for key, value in values.items():
        sys.stdout.buffer.write(key.encode() + b"\0" + value.encode() + b"\0")


def _manifest_mod():
    if __package__:
        from . import manifest as manifest_mod
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import manifest as manifest_mod
    return manifest_mod


def _manifest_cli(argv):
    return _manifest_mod().cli(argv)


def _unknown_deferred_command(command, err=None):
    message = "The subcommand is not registered."
    if err is None:
        sys.stderr.write(json.dumps({"error": {"code": "UNKNOWN_SUBCOMMAND", "message": message}}, sort_keys=True) + "\n")
        return 2
    return _write_error(err, "UNKNOWN_SUBCOMMAND", message)


def _deploy_images_from_state(state):
    values = (state or {}).get("values") or {}
    images = {}
    for role, key in (
        ("nginx", "images.nginx"),
        ("redis", "images.redis"),
        ("postgres", "images.postgres"),
        ("mega2", "images.mega2"),
    ):
        value = values.get(key)
        if value:
            images[role] = value
    return images or None


def _authority_session_required(docker=None):
    """Real installer entry and explicit doubles take the lock.

    In-process callers that do not inject a docker double keep the historical
    path. ``deploy-local.sh`` enters through ``main(['cli', ...])``.
    """
    manifest_mod = _manifest_mod()
    if docker is not None:
        return True
    if manifest_mod.DockerClient is not manifest_mod.REAL_DOCKER_CLIENT:
        return True
    return bool(_INSTALLER_ENTRY.get())


class _EnvironDockerClient:
    """`manifest.DockerClient` semantics, run with the CLI's own environment.

    `manifest.DockerClient()` takes no arguments and always inherits the
    process environment. An injected `environ` (and its PATH) must reach the
    authority probes too, so the CLI wraps the same `docker` invocation here.
    """

    def __init__(self, manifest_mod, environ):
        self._manifest = manifest_mod
        self._env = None if environ is None or environ is os.environ else dict(environ)

    def run(self, *args):
        try:
            proc = subprocess.run(
                ["docker", *[str(a) for a in args]],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                env=self._env,
            )
        except OSError as exc:
            raise self._manifest.AuthorityError(
                "DAEMON_UNREACHABLE",
                f"Docker daemon is unreachable: {exc}",
            )
        return proc.returncode, proc.stdout, proc.stderr


def _session_docker(docker, environ):
    manifest_mod = _manifest_mod()
    if docker is not None:
        return docker
    if manifest_mod.DockerClient is manifest_mod.REAL_DOCKER_CLIENT:
        return _EnvironDockerClient(manifest_mod, environ)
    return manifest_mod.DockerClient()


def _authority_probe_values(resolved_state, authority_root=None):
    """Merge saved service credentials into the option-schema values.

    Option state leaves ``database.password`` and ``secrets.*`` as None. The
    DL-33 probe needs the installed credentials from ``saved_values``.
    """
    from deploy_local.py import secrets_mgr

    values = dict((resolved_state or {}).get("values") or {})
    root = values.get("paths.secrets_dir") or authority_root
    if not root:
        return values
    root_path = Path(root)
    if not root_path.exists():
        return values
    try:
        saved = secrets_mgr.saved_values(root_path, validate_dsns=False)
    except secrets_mgr.Refusal:
        saved = {}
    for key, value in (saved or {}).items():
        if values.get(key) in (None, ""):
            values[key] = value
    if not values.get("database.password") and (root_path / "postgres.env").is_file():
        try:
            pg_env = secrets_mgr.read_env(root_path / "postgres.env")
            if pg_env.get("POSTGRES_PASSWORD"):
                values["database.password"] = pg_env["POSTGRES_PASSWORD"]
        except secrets_mgr.Refusal:
            pass
    return values


def _authority_live_probe(resolved_state):
    """Read-only DL-33 probe using saved credentials.

    A local stack calls ``secrets_mgr.live_probe`` with the saved database
    password. An external PostgreSQL stack has no local postgres container, so
    the probe uses the existing read-only external verifier instead.
    """
    from deploy_local.py import secrets_mgr

    def probe(**kwargs):
        eff_root = kwargs.get("authority_root")
        values = _authority_probe_values(resolved_state, authority_root=eff_root)
        project = kwargs.get("project") or values.get("deployment.project_name")
        root = values.get("paths.secrets_dir") or eff_root
        if values.get("database.mode") == "external":
            secrets_mgr._verify_external_with_migrator(values)
            return True
        if not values.get("database.password"):
            return False
        return bool(secrets_mgr.live_probe(project, values, read_only=True, root=root))

    return probe


def _authority_environ(environ, resolved_state=None):
    base = dict(os.environ if environ is None else environ)
    if not any(base.get(k) for k in ("MEGA2_DEPLOY_PULL_POLICY", "DL_PULL_POLICY", "DEPLOY_PULL_POLICY")):
        policy = ((resolved_state or {}).get("values") or {}).get("images.pull_policy")
        if isinstance(policy, str) and policy:
            base["DEPLOY_PULL_POLICY"] = policy
    return base


def _run_with_write_authority(op, project, environ, mutate, *, docker=None, deploy_dir=None, deploy_images=None, precommit=None, live_probe=None):
    manifest_mod = _manifest_mod()
    try:
        with manifest_mod.WriteAuthoritySession(
            op,
            project,
            docker=docker,
            environ=environ,
            deploy_dir=deploy_dir,
            deploy_images=deploy_images,
            precommit=precommit,
            live_probe=live_probe,
        ):
            return mutate()
    except manifest_mod.AuthorityError as exc:
        raise schema.ConfigError(exc.code, exc.message) from exc


def main(argv):
    if not argv:
        return die(ui_text("缺少子命令", "Missing subcommand"))
    command = argv[0]
    if command == "cli":
        token = _INSTALLER_ENTRY.set(True)
        try:
            return cli_main(argv[1:])
        finally:
            _INSTALLER_ENTRY.reset(token)
    if command == "restore":
        return _lifecycle_route(argv, stage=None, err=sys.stderr, stdout=sys.stdout)
    if command == "migrate":
        if __package__:
            from . import migrator
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import migrator
        return int(migrator.main(list(argv[1:])) or 0)
    if command == "image-check":
        return _unknown_deferred_command(command)
    if command in ("status", "authority"):
        return _manifest_cli(argv)
    if command == "manifest":
        return _manifest_cli(argv[1:])
    if command == "platform-preflight":
        rest = argv[1:]
        if not rest or rest[0] == "--dry-run":
            argv = ["platform", "resources", *rest]
        else:
            argv = ["platform", *rest]
        command = "platform"
    if command == "platform":
        from deploy_local.py import platform_probe
        return platform_probe.cli(argv[1:])
    if command == "choices":
        return load_choices(*argv[1:])
    if command == "resolve-saved-compose" and len(argv) == 3:
        return resolve_saved_compose_json(argv[1], argv[2])
    if command == "menu":
        return menu(argv[1], argv[2], argv[3:])
    if command == "prompt" and len(argv) == 6:
        return prompt(*argv[1:])
    if command == "panel" and len(argv) >= 3:
        return panel(*argv[1:])
    if command == "interface-ips":
        return interface_ips()
    if command == "validate-address":
        try:
            return validate_address(*argv[1:])
        except ValueError as error:
            return die(str(error))
    if command == "gateway":
        try:
            return gateway_overlay(*argv[1:])
        except schema.ConfigError as error:
            sys.stderr.write(json.dumps(error.as_dict(), sort_keys=True) + "\n")
            return 2
        except OSError as exc:
            code = getattr(exc, "code", None)
            if not (isinstance(code, str) and code):
                code = "TLS_LEAF_CREATE_FAILED"
            sys.stderr.write(json.dumps({"error": {"code": code, "message": str(exc)}}, sort_keys=True) + "\n")
            return 2
        except Exception as exc:
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code:
                sys.stderr.write(json.dumps({"error": {"code": code, "message": str(exc)}}, sort_keys=True) + "\n")
                return 2
            raise
    if command in ("prepare-stack", "verify-app", "retire-private"):
        try:
            return {
                "prepare-stack": prepare_stack,
                "verify-app": verify_app,
                "retire-private": retire_private,
            }[command](*argv[1:])
        except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as error:
            return die(str(error) if type(error) is ValueError else "Deployment check failed: " + type(error).__name__)
    if command == "audit-bindings":
        return audit_bindings(argv[1])
    if command == "normalize-image" and len(argv) == 3:
        return normalize_image(argv[1], argv[2])
    if command == "normalize-admins" and len(argv) == 2:
        return normalize_admins(argv[1])
    if command == "normalize-emails" and len(argv) == 2:
        return normalize_emails(argv[1])
    if command == "normalize-test-user" and len(argv) == 2:
        return normalize_test_user(argv[1])
    if command == "normalize-test-email" and len(argv) == 2:
        return normalize_test_email(argv[1])
    if command == "normalize-test-password" and len(argv) == 2:
        return normalize_test_password(argv[1])
    if command == "normalize-ssh-pubkey" and len(argv) == 3:
        return normalize_ssh_pubkey(argv[1], argv[2])
    if command == "generate-password" and len(argv) == 1:
        return generate_password()
    if command == "check-tcp-ssh" and len(argv) == 3:
        return check_tcp_ssh(argv[1], argv[2])
    if command == "patch-cedar-project-push" and len(argv) == 4:
        return cmd_patch_cedar_project_push(argv[1], argv[2], argv[3])
    if command == "provision-test-account" and len(argv) == 1:
        return cmd_provision_test_account()
    if command == "normalize-size" and len(argv) == 2:
        return cmd_normalize_size(argv[1])
    if command == "normalize-volume-dir" and len(argv) == 3:
        return cmd_normalize_volume_dir(argv[1], argv[2])
    if command == "parse-config" and len(argv) == 2:
        return cmd_parse_config(argv[1])
    if command == "extract-ports":
        with_meta = False
        ssh_enabled = False
        pos = []
        bad_flag = False
        for item in argv[1:]:
            if item == "--with-meta":
                with_meta = True
            elif item == "--ssh-enabled":
                ssh_enabled = True
            elif item.startswith("-"):
                bad_flag = True
                break
            else:
                pos.append(item)
        if not bad_flag and len(pos) == 3:
            return cmd_extract_ports(pos[0], pos[1], pos[2], with_meta=with_meta, ssh_enabled=ssh_enabled)
    if command == "running-ports" and len(argv) == 2:
        return cmd_running_ports(argv[1])
    if command == "build-override" and len(argv) == 3:
        return cmd_build_override(argv[1], argv[2])
    return die(ui_text("未知子命令", "Unknown subcommand"))


# ---------------------------------------------------------------------------
# DL-04: declarative option-schema read-only exports (`config defaults|show`
# and `--dump-defaults|--print-config`) reached through `run_py cli ...`.
# Every export is deterministic, read-only and never opens a terminal.
# ---------------------------------------------------------------------------

from deploy_local.py import config_loader
from deploy_local.py import options_schema as schema


def defaults_bytes():
    """The deterministic JSON Schema byte stream for `config defaults`."""
    return schema.json_bytes(schema.json_schema())


def state_document_with_drill_paths(state, *, redact=True):
    document = schema.state_document(state, redact=redact)
    paths = document.setdefault("paths", {})
    if "drill_runs_dir" not in paths:
        base = paths.get("project_dir") or paths.get("secrets_dir")
        if base:
            paths["drill_runs_dir"] = str(Path(base) / "drill-runs")
    return document


def show_bytes(environ=None, cli_values=None, redact=True):
    """The deterministic config document with `provenance` and `value_states`."""
    environment = os.environ if environ is None else environ
    state = schema.load_state(environ=environment, cli_values=cli_values, require_external_secrets=False)
    return schema.json_bytes(state_document_with_drill_paths(state, redact=redact))


def render(argv, environ=None, cli_values=None):
    """Render one read-only export: `config defaults|show`, `--dump-defaults|--print-config`."""
    if argv in (["--dump-defaults"], ["config", "defaults"]):
        return defaults_bytes()
    if argv in (["--print-config"], ["config", "show"]):
        return show_bytes(environ=environ, cli_values=cli_values)
    raise schema.ConfigError("UNKNOWN_ARGUMENT", "The requested read-only export is not registered.")


def format_config_error(exc):
    """Serialize a ConfigError as valid UTF-8 JSON even if `key` or `message` has surrogates."""
    body = json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True) + "\n"
    try:
        body.encode("utf-8")
    except UnicodeEncodeError:
        body = json.dumps(exc.as_dict(), ensure_ascii=True, sort_keys=True) + "\n"
    return body


# ---------------------------------------------------------------------------
# DL-42: strict CLI subcommand/argument dispatch, the central 13-gate
# `*_NOT_YET_ENABLED` registry and `--print-config`/`config show` redaction.
# ---------------------------------------------------------------------------

GATE_DELIVERY_ORDER = (128, 131, 115, 136, 32, 77, 93, 114, 94, 95, 112, 154)
GATE_DELIVERY_INDEX = {card: index for index, card in enumerate(GATE_DELIVERY_ORDER)}
DELIVERED_CLOSURES = frozenset({128, 131, 115, 136, 32, 77, 93, 114, 94, 95, 112, 154})
LIFECYCLE_HANDLERS = {}


class Gate:
    """One central lifecycle gate: its single machine code and unlock card."""

    __slots__ = ("code", "unlock")

    def __init__(self, code, unlock):
        self.code = code
        self.unlock = int(unlock)

    def __repr__(self):
        return "Gate(%r, %r)" % (self.code, self.unlock)

    def __eq__(self, other):
        return isinstance(other, Gate) and (self.code, self.unlock) == (other.code, other.unlock)

    def __hash__(self):
        return hash((self.code, self.unlock))


GATE_REGISTRY = tuple(Gate(code, unlock) for code, unlock in schema.CLI_GATE_METADATA.items())
GATES = {gate.code: gate for gate in GATE_REGISTRY}
LIFECYCLE_COMMANDS = ("test", "backup", "restore", "update", "migrate")
LEGACY_WIZARD_ARGUMENTS = ("megaui", "MegaUI", "MEGAUI", "storage", "storage-only", "STORAGE", "STORAGE-ONLY")
MIGRATE_FLAGS = {
    "export": {
        "--intent": "value",
        "--passphrase-file": "value",
        "--passphrase-fd": "value",
        "--from-backup": "value",
        "--output-dir": "value",
        "--quiesce-briefly": "flag",
    },
    "import": {
        "--intent": "value",
        "--passphrase-file": "value",
        "--passphrase-fd": "value",
        "--run-id": "value",
        "--drill-policy": "value",
        "--map-image": "value",
        "--grant-receipt": "value",
        # DL-97 AC4: a physically bound cutover archive names its rebind
        # target here; the migrator checks it before verify-clone.
        "--target-server-address": "value",
        "--dry-run": "flag",
    },
    "unfreeze": {"--revoke-receipt": "optional"},
    "drill-cleanup": {
        "--run-id": "value",
        "--drill-policy": "value",
        "--dry-run": "flag",
    },
    "prepare-target": {
        "--source-grant-key-sha256": "value",
        "--reprepare": "flag",
        "--abandon": "flag",
        "--wipe": "flag",
        "--confirm-wipe": "flag",
        "--dry-run": "flag",
    },
    "revoke-cutover": {"--abandon": "flag", "--wipe": "flag", "--confirm-wipe": "flag", "--dry-run": "flag"},
    "authorize-cutover": {"--grant-receipt": "value", "--dry-run": "flag"},
    "show-grant-pubkey": {"--dry-run": "flag"},
    "cutover": {},
}


def _normalize_unlock_card(card):
    if isinstance(card, str):
        text = card.strip().upper()
        if text.startswith("DL-"):
            text = text[3:]
        return int(text)
    return int(card)


def _resolved_unlocked_closures(stage=None, unlocked=None, delivered=None):
    """Return the set of unlocked DL card integers for delivery-order gate evaluation."""
    if unlocked is not None:
        return frozenset(_normalize_unlock_card(item) for item in unlocked)
    if stage is None:
        source = DELIVERED_CLOSURES if delivered is None else delivered
        return frozenset(_normalize_unlock_card(item) for item in source)
    card = _normalize_unlock_card(stage)
    if card in GATE_DELIVERY_INDEX:
        cutoff = GATE_DELIVERY_INDEX[card]
        return frozenset(GATE_DELIVERY_ORDER[: cutoff + 1])
    return frozenset()


def evaluate_gate(args, stage=None, unlocked=None):
    """Return only the registered closure error for a recognized lifecycle route."""
    code, refusal = _parse_lifecycle(args)
    if refusal is not None or code is None:
        return None
    gate = GATES[code]
    unlocked_cards = _resolved_unlocked_closures(stage=stage, unlocked=unlocked)
    return None if gate.unlock in unlocked_cards else code


def _write_error(stderr, code, message, status=2):
    body = json.dumps({"error": {"code": code, "message": message}}, ensure_ascii=False, sort_keys=True) + "\n"
    try:
        body.encode("utf-8")
    except UnicodeEncodeError:
        body = json.dumps({"error": {"code": code, "message": message}}, ensure_ascii=True, sort_keys=True) + "\n"
    stderr.write(body)
    return status


LEGACY_HOST_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def is_valid_legacy_http_url(raw):
    """Single canonical HTTP(S) legacy wizard URL predicate with IDN and NFKC checks."""
    import ipaddress
    import unicodedata
    import urllib.parse
    try:
        text = raw.encode("utf-8", "surrogateescape").decode("utf-8")
    except UnicodeDecodeError:
        return False
    if not text.lower().startswith(("http://", "https://")):
        return False
    if any(ch.isspace() or ord(ch) < 32 or 127 <= ord(ch) <= 159 for ch in text):
        return False
    try:
        parsed = urllib.parse.urlsplit(text)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        port = parsed.port
        if port is not None and not (0 <= port <= 65535):
            return False
        if any(
            ord(ch) > 127 and any(d in "/?#@:[]\\" or d.isspace() for d in unicodedata.normalize("NFKC", ch))
            for ch in parsed.netloc
        ):
            return False
        if "@" in parsed.netloc:
            userinfo, authority = parsed.netloc.rsplit("@", 1)
            if "[" in userinfo or "]" in userinfo:
                return False
        else:
            authority = parsed.netloc
        if "[" in authority or "]" in authority:
            if not authority.startswith("[") or "]" not in authority:
                return False
            end = authority.index("]")
            ipv6_host = authority[1:end]
            suffix = authority[end + 1:]
            if "[" in ipv6_host or "]" in ipv6_host or "%" in ipv6_host:
                return False
            if suffix and not (suffix.startswith(":") and len(suffix) > 1 and suffix[1:].isdigit()):
                return False
            ipaddress.IPv6Address(ipv6_host)
            return True
        host_part, sep, port_part = authority.partition(":")
        if not host_part or (sep and (not port_part or ":" in port_part or not port_part.isdigit())):
            return False
        if any(ord(ch) < 128 and not (ch.isalnum() or ch in "._-") for ch in host_part):
            return False
        if any(ord(ch) >= 128 for ch in host_part):
            puny = host_part.encode("idna").decode("ascii")
            return bool(LEGACY_HOST_RE.fullmatch(puny))
        return bool(LEGACY_HOST_RE.fullmatch(host_part))
    except (UnicodeError, ValueError):
        return False


def legacy_wizard_arguments(args):
    """True when the invocation belongs to the traditional wizard surface."""
    if not args:
        return True
    if len(args) != 1:
        return False
    value = args[0]
    if value.startswith("-"):
        return False
    if value == "":
        return True
    if value.lower().startswith(("http://", "https://")):
        return is_valid_legacy_http_url(value)
    if not any((ord(ch) < 32 and ch != "\t") or ord(ch) == 127 for ch in value):
        if value.strip(" \t") in LEGACY_WIZARD_ARGUMENTS:
            return True
    if value.endswith((".yml", ".yaml")):
        return not any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    return False


def _unregistered(token):
    if token.startswith("-"):
        return ("UNKNOWN_ARGUMENT", "The argument is not registered.")
    return ("UNKNOWN_SUBCOMMAND", "The subcommand is not registered.")


def _migrate_argv_without_passphrase_sources(args):
    """Return migrate argv with `--passphrase-file` and `--passphrase-fd` removed."""
    cleaned = []
    pending = list(args)
    while pending:
        token = pending.pop(0)
        name, has_equals, _inline = str(token).partition("=")
        if name in ("--passphrase-file", "--passphrase-fd"):
            if not has_equals and pending and not str(pending[0]).startswith("-"):
                pending.pop(0)
            continue
        cleaned.append(token)
    return cleaned


def _sanitize_migrate_child_argv(args):
    """Consume passphrase source options before any migrate child is launched.

    A well-formed export may name `--passphrase-file` or `--passphrase-fd`.
    After the lifecycle parser accepts the route, those tokens are removed and
    the bootstrap process re-execs once so the surviving argv carries neither
    the option nor the secret. Malformed routes are left intact so the parser
    can refuse them with a fixed diagnostic. `--passphrase` is not a source
    option and is never stripped.
    """
    rest = list(args)
    if len(rest) < 2 or rest[0] != "migrate" or rest[1] != "export":
        return rest
    if os.environ.get("MEGA2_MIGRATE_ARGV_SANITIZED") == "1":
        return rest
    _code, refusal = _parse_lifecycle(rest)
    if refusal is not None:
        return rest
    cleaned = _migrate_argv_without_passphrase_sources(rest)
    if cleaned == rest:
        return rest
    if sys.argv and str(sys.argv[0]).endswith("_bootstrap.py"):
        try:
            _stash_migrate_passphrase(rest)
        except Exception:
            return rest
        os.environ["MEGA2_MIGRATE_ARGV_SANITIZED"] = "1"
        rebuilt = ["cli"]
        original = list(sys.argv[2:] if len(sys.argv) > 1 and sys.argv[1] == "cli" else sys.argv[1:])
        if original and original[0] == "--non-interactive":
            rebuilt.append("--non-interactive")
        rebuilt.extend(cleaned)
        os.execve(sys.executable, [sys.executable, "-I", "-B", sys.argv[0], *rebuilt], os.environ)
    return rest


def _stash_migrate_passphrase(args):
    """Read the passphrase onto a private fd before the source option leaves argv."""
    if __package__:
        from . import migrator
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import migrator
    options = {"passphrase_file": None, "passphrase_fd": None}
    pending = list(args)
    while pending:
        token = pending.pop(0)
        name, has_equals, inline = str(token).partition("=")
        if name == "--passphrase-file":
            options["passphrase_file"] = inline if has_equals else (pending.pop(0) if pending else None)
        elif name == "--passphrase-fd":
            raw = inline if has_equals else (pending.pop(0) if pending else None)
            try:
                options["passphrase_fd"] = int(raw)
            except (TypeError, ValueError) as exc:
                raise migrator.MigrateError("PASSPHRASE_FD_INVALID", "--passphrase-fd needs an integer") from exc
    if not options["passphrase_file"] and options["passphrase_fd"] is None:
        return
    secret = migrator.resolve_export_passphrase(options)["passphrase"]
    read_fd, write_fd = os.pipe()
    os.write(write_fd, secret + b"\n")
    os.close(write_fd)
    os.set_inheritable(read_fd, True)
    os.environ["MEGA2_EXPORT_PASSPHRASE_FD"] = str(read_fd)


def _backup_gate_invocation(args):
    """Normalize a leading --non-interactive flag on the backup and restore routes."""
    rest = list(args)
    if len(rest) >= 2 and rest[0] == "--non-interactive" and rest[1] in ("backup", "restore", "update", "migrate"):
        return rest[1:]
    return rest


def _parse_lifecycle(args, *, migrate_options=None):
    """Parse and validate one lifecycle route, returning `(gate_code, refusal)`."""
    if not args:
        return (None, None)
    head = args[0]
    rest = list(args[1:])
    if head == "test":
        mode = None
        index = 0
        while index < len(rest):
            token = rest[index]
            if token in ("--dry-run", "--json", "--keep-test-data"):
                index += 1
                continue
            if token.partition("=")[0] in ("--config", "--run-id", "--events", "--state-dir"):
                if "=" in token:
                    if not token.partition("=")[2]:
                        return (None, ("UNKNOWN_ARGUMENT", "The option requires a value."))
                    index += 1
                elif index + 1 < len(rest) and rest[index + 1] and not rest[index + 1].startswith("-"):
                    index += 2
                else:
                    return (None, ("UNKNOWN_ARGUMENT", "The option requires a value."))
                continue
            if token == "--mode" or token.startswith("--mode="):
                if mode is not None:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                if token == "--mode":
                    if index + 1 >= len(rest) or rest[index + 1] == "" or rest[index + 1].startswith("-"):
                        return (None, ("UNKNOWN_ARGUMENT", "The --mode option requires a value."))
                    mode = rest[index + 1]
                    index += 2
                else:
                    mode = token.split("=", 1)[1]
                    if mode == "" or mode.startswith("-"):
                        return (None, ("UNKNOWN_ARGUMENT", "The --mode option requires a non-empty value."))
                    index += 1
            else:
                return (None, _unregistered(token))
        if mode is None:
            return (None, ("UNKNOWN_SUBCOMMAND", "The test subcommand is not registered without --mode."))
        if mode == "reversible-write":
            return ("REVERSIBLE_WRITE_NOT_YET_ENABLED", None)
        if mode == "full-disposable":
            # DL-18: the public mode is open. It is not one of the 13 lifecycle
            # gates, so dispatch owns it instead of a *_NOT_YET_ENABLED code.
            return (None, None)
        if mode == "read-only":
            return (None, ("UNKNOWN_SUBCOMMAND", "The requested test mode is not yet registered."))
        return (None, ("UNKNOWN_ARGUMENT", "The test mode is not registered."))
    if head == "backup":
        seen_verify = False
        seen_trial = False
        seen_dry = False
        seen_archive = False
        index = 0
        while index < len(rest):
            token = rest[index]
            if token == "verify":
                if seen_verify:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate subcommand is not accepted."))
                if seen_archive:
                    return (None, ("UNKNOWN_SUBCOMMAND", "The backup subcommand is not registered."))
                seen_verify = True
                index += 1
            elif token == "--trial-restore":
                if seen_trial:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_trial = True
                index += 1
            elif token == "--dry-run":
                if seen_dry:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_dry = True
                index += 1
            elif token == "--keep-stopped":
                index += 1
            elif token == "--target-server-address":
                if index + 1 >= len(rest) or rest[index + 1] == "" or rest[index + 1].startswith("-"):
                    return (None, ("UNKNOWN_ARGUMENT", "The --target-server-address option requires a value."))
                index += 2
            elif token == "--target-server-port":
                if index + 1 >= len(rest) or rest[index + 1] == "" or rest[index + 1].startswith("-"):
                    return (None, ("UNKNOWN_ARGUMENT", "The --target-server-port option requires a value."))
                index += 2
            elif token.startswith("-"):
                return (None, _unregistered(token))
            elif seen_archive or not os.path.isabs(token):
                return (None, ("UNKNOWN_SUBCOMMAND", "The backup subcommand is not registered."))
            else:
                seen_archive = True
                index += 1
        if seen_verify or seen_trial:
            return ("BACKUP_VERIFY_NOT_YET_ENABLED", None)
        return ("BACKUP_NOT_YET_ENABLED", None)
    if head == "restore":
        seen_confirm = False
        seen_yes = False
        seen_non_interactive = False
        seen_provenance = False
        seen_archive = False
        index = 0
        while index < len(rest):
            token = rest[index]
            if token == "--confirm-destroy":
                if seen_confirm:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_confirm = True
                index += 1
            elif token == "--yes":
                if seen_yes:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_yes = True
                index += 1
            elif token == "--non-interactive":
                if seen_non_interactive:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_non_interactive = True
                index += 1
            elif token == "--provenance-only":
                if seen_provenance:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_provenance = True
                index += 1
            elif token == "--target-server-address":
                if index + 1 >= len(rest) or not rest[index + 1] or rest[index + 1].startswith("-"):
                    return (None, ("UNKNOWN_ARGUMENT", "The --target-server-address option requires a value."))
                index += 2
            elif token.startswith("-"):
                return (None, _unregistered(token))
            else:
                if seen_archive:
                    return (None, ("UNKNOWN_SUBCOMMAND", "The restore subcommand is not registered."))
                seen_archive = True
                index += 1
        # DL-136 is the first public `restore --confirm-destroy` dispatch.
        return ("RESTORE_NOT_YET_ENABLED" if seen_confirm else None, None)
    if head == "update":
        seen_check = False
        seen_dry = False
        seen_non_interactive = False
        for token in rest:
            if token == "--check":
                if seen_check:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_check = True
            elif token == "--dry-run":
                if seen_dry:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_dry = True
            elif token == "--non-interactive":
                if seen_non_interactive:
                    return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
                seen_non_interactive = True
            else:
                return (None, _unregistered(token))
        return ("UPDATE_CHECK_NOT_YET_ENABLED" if seen_check else "UPDATE_NOT_YET_ENABLED", None)
    if head == "migrate":
        if not rest:
            return (None, ("UNKNOWN_SUBCOMMAND", "migrate requires a registered subcommand."))
        subcommand = rest[0]
        if subcommand not in MIGRATE_FLAGS:
            return (None, _unregistered(subcommand))
        allowed = MIGRATE_FLAGS[subcommand]
        seen = {}
        index = 1
        while index < len(rest):
            token = rest[index]
            if token == "--unencrypted" or token.startswith("--unencrypted="):
                return (None, ("UNENCRYPTED_REMOVED", "migrate export no longer accepts --unencrypted."))
            if not token.startswith("-"):
                if subcommand == "import" and token and "archive" not in seen:
                    seen["archive"] = token
                    index += 1
                    continue
                if subcommand == "export" and token and "archive" not in seen:
                    seen["archive"] = token
                    index += 1
                    continue
                if (
                    subcommand == "authorize-cutover"
                    and token
                    and "grant_receipt" not in seen
                    and "--grant-receipt" not in seen
                ):
                    seen["grant_receipt"] = token
                    index += 1
                    continue
                return (None, ("UNKNOWN_SUBCOMMAND", "The migrate argument is not registered."))
            name, has_equals, inline = token.partition("=")
            if name not in allowed:
                return (None, ("UNKNOWN_ARGUMENT", "The argument is not registered."))
            if name in seen:
                return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
            kind = allowed[name]
            if kind == "flag":
                if has_equals:
                    return (None, ("UNKNOWN_ARGUMENT", "The flag does not take a value."))
                seen[name] = True
                index += 1
            elif has_equals:
                if inline == "" or inline.startswith("-"):
                    return (None, ("UNKNOWN_ARGUMENT", "The option requires a non-empty value."))
                seen[name] = inline
                index += 1
            elif kind == "value":
                if index + 1 < len(rest) and (rest[index + 1] == "--unencrypted" or rest[index + 1].startswith("--unencrypted=")):
                    return (None, ("UNENCRYPTED_REMOVED", "migrate export no longer accepts --unencrypted."))
                if index + 1 >= len(rest) or rest[index + 1] == "" or rest[index + 1].startswith("-"):
                    return (None, ("UNKNOWN_ARGUMENT", "The option requires a value."))
                seen[name] = rest[index + 1]
                index += 2
            else:  # optional value
                if index + 1 < len(rest) and rest[index + 1] != "" and not rest[index + 1].startswith("-"):
                    seen[name] = rest[index + 1]
                    index += 2
                else:
                    seen[name] = None
                    index += 1
        if subcommand in ("export", "import") and seen.get("--intent") not in ("drill", "cutover"):
            return (None, ("UNKNOWN_ARGUMENT", "The --intent value is not registered."))
        if subcommand == "export" and "archive" in seen and seen.get("--intent") != "cutover":
            return (None, ("UNKNOWN_SUBCOMMAND", "The migrate argument is not registered."))
        if subcommand == "authorize-cutover" and "grant_receipt" in seen and "--grant-receipt" in seen:
            return (None, ("UNKNOWN_ARGUMENT", "Duplicate option is not accepted."))
        if migrate_options is not None:
            migrate_options["command"] = subcommand
            migrate_options.update({k.lstrip("-").replace("-", "_"): v for k, v in seen.items()})
        if subcommand == "show-grant-pubkey":
            return (None, None)
        if subcommand == "unfreeze" and "--revoke-receipt" in seen:
            # DL-94 owns this route. It goes through its registered gate and
            # handler like every other lifecycle command.
            return ("MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED", None)
        if subcommand == "unfreeze":
            return ("MIGRATE_UNFREEZE_NOT_YET_ENABLED", None)
        if subcommand == "export" and seen.get("--intent") == "cutover":
            return ("MIGRATE_CUTOVER_NOT_YET_ENABLED", None)
        if subcommand == "export" and seen.get("--intent") == "drill":
            has_backup = "--from-backup" in seen
            has_quiesce = "--quiesce-briefly" in seen
            if has_backup and has_quiesce:
                return (None, ("DRILL_SOURCE_CONFLICT", "choose --from-backup or --quiesce-briefly, not both."))
            if not has_backup and not has_quiesce:
                return (None, ("DRILL_CONSISTENT_SOURCE_REQUIRED", "migrate export --intent=drill needs --from-backup or --quiesce-briefly."))
            return ("MIGRATE_EXPORT_NOT_YET_ENABLED", None)
        if subcommand == "drill-cleanup" or (subcommand == "import" and seen.get("--intent") == "drill"):
            return ("MIGRATE_DRILL_NOT_YET_ENABLED", None)
        if subcommand == "prepare-target":
            return ("MIGRATE_TARGET_NOT_YET_ENABLED", None)
        if subcommand == "revoke-cutover":
            return ("MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED", None)
        if subcommand in ("authorize-cutover", "cutover") or (subcommand in ("export", "import") and seen.get("--intent") == "cutover"):
            return ("MIGRATE_CUTOVER_NOT_YET_ENABLED", None)
    return (None, None)


def _requested_test_mode(args):
    """Return the `--mode` value from a `test` invocation, if one was named."""
    if not args or args[0] != "test":
        return None
    mode = None
    index = 1
    while index < len(args):
        token = args[index]
        if token == "--mode" and index + 1 < len(args):
            mode = args[index + 1]
            index += 2
            continue
        if str(token).startswith("--mode="):
            mode = str(token).split("=", 1)[1]
        index += 1
    return mode


def _missing_revoke_receipt_operand(args):
    """True when `unfreeze --revoke-receipt` was named without a receipt path."""
    if len(args) < 2 or args[0] != "migrate" or args[1] != "unfreeze":
        return False
    rest = list(args[2:])
    index = 0
    while index < len(rest):
        token = str(rest[index])
        name, has_equals, inline = token.partition("=")
        if name != "--revoke-receipt":
            index += 1
            continue
        if has_equals:
            return inline == "" or inline.startswith("-")
        if index + 1 >= len(rest):
            return True
        nxt = str(rest[index + 1])
        return nxt == "" or nxt.startswith("-")
    return False


def _lifecycle_route(args, stage, err, unlocked=None, handlers=None, stdout=None, environment=None):
    """The central DL-42 gate table for one validated lifecycle command invocation."""
    code, refusal = _parse_lifecycle(args)
    if refusal is not None:
        return _write_error(err, refusal[0], refusal[1])
    if code is None and _requested_test_mode(args) == "full-disposable":
        return _full_disposable_handler(args, err, stdout, environment)
    if code is None and tuple(args[:2]) == ("migrate", "show-grant-pubkey"):
        return _migrate_lifecycle_handler(args, err, stdout)
    # The live drill handler resolves the source once. Admission consumes
    # descriptors, so reserve it for closed routes and other handlers.
    handler_map = LIFECYCLE_HANDLERS if handlers is None else handlers
    unlocked_cards = _resolved_unlocked_closures(stage=stage, unlocked=unlocked)
    live_drill = (
        code == "MIGRATE_EXPORT_NOT_YET_ENABLED"
        and GATES[code].unlock in unlocked_cards
        and handler_map.get(code) is _migrate_drill_export_handler
    )
    if tuple(args[:2]) == ("migrate", "export") and not live_drill:
        if __package__:
            from . import migrator
        else:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            import migrator
        try:
            migrator.admit_export_passphrase_sources(args, environ=environment)
        except migrator.MigrateError as exc:
            return _write_error(err, exc.code, exc.message)
    if code is not None:
        gate = GATES[code]
        if gate.unlock not in unlocked_cards:
            return _write_error(err, code, "The route is locked pending its designated safety closure.", 78)
        handler = handler_map.get(code)
        if handler is None:
            return _write_error(
                err,
                "ROUTE_HANDLER_NOT_REGISTERED",
                "The lifecycle route handler is not registered in this build.",
                78,
            )
        if live_drill or handler is _reversible_write_handler:
            return handler(args, err, stdout, environment)
        if code in (
            "BACKUP_NOT_YET_ENABLED",
            "BACKUP_VERIFY_NOT_YET_ENABLED",
            "RESTORE_NOT_YET_ENABLED",
            "MIGRATE_UNFREEZE_NOT_YET_ENABLED",
            "MIGRATE_EXPORT_NOT_YET_ENABLED",
            "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED",
            "MIGRATE_DRILL_NOT_YET_ENABLED",
            "MIGRATE_TARGET_NOT_YET_ENABLED",
            "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED",
            "MIGRATE_CUTOVER_NOT_YET_ENABLED",
        ):
            return int(handler(args, err, stdout) or 0)
        return int(handler(args, err) or 0)
    if args[0] == "restore" and "--confirm-destroy" not in args:
        return _write_error(err, "CONFIRM_DESTROY_REQUIRED", "Restore requires explicit destruction confirmation.")
    return _write_error(err, "ROUTE_HANDLER_NOT_REGISTERED", "The lifecycle route handler is not registered in this build.", 78)


def _take_cli_value(args, index, flag):
    if index + 1 >= len(args) or args[index + 1] == "" or args[index + 1].startswith("-"):
        return None, index, ("UNKNOWN_ARGUMENT", f"{flag} requires a non-empty value.")
    return args[index + 1], index + 2, None


def _render_dry_run_preview(state, environment, preview_parent, extra_protected_dirs=(), stderr=None):
    values = state["values"]
    auto_ca_status = None
    if values.get("access.scope") == "external" and (values.get("tls.mode") or "auto-ca") == "auto-ca":
        from deploy_local.py import tls_gateway

        try:
            report = tls_gateway.ensure_auto_ca(
                values["paths.secrets_dir"],
                bind_ip=values.get("access.bind_ip"),
                domain=values.get("access.domain"),
                dry_run=True,
                stderr=stderr,
            )
        except schema.ConfigError:
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            if isinstance(code, str) and code:
                raise schema.ConfigError(code, str(exc)) from exc
            raise
        auto_ca_status = report.get("status")
    parent = (
        preview_parent
        if preview_parent is not None
        else (environment.get("DL45_PREVIEW_PARENT") or environment.get("TMPDIR") or "/tmp")
    )
    existing_dir = environment.get("DL45_PREVIEW_DIR") if preview_parent is None else None
    with config_loader.DryRunPreview(
        parent,
        real_state_dir=state["values"]["deployment.deploy_dir"],
        extra_protected_dirs=extra_protected_dirs,
        existing_dir=existing_dir or None,
    ) as preview:
        payload = preview.write_config(state)
        if auto_ca_status:
            document = json.loads(payload.decode("utf-8"))
            document["auto_ca_status"] = auto_ca_status
            payload = schema.json_bytes(document)
        return payload


def _parse_cli_flags(args, err, environment):
    config_path = None
    cli_ops = []
    seen_secret_fds = set()
    has_override_input = False
    accept_drift = False
    confirm_wipe = False
    yes_flag = False
    non_interactive = False
    dry_run_flag = False
    regenerate_flag = False
    mode_seen = False
    action = None
    index = 0
    while index < len(args):
        value = args[index]
        if value == "--config":
            if config_path is not None:
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "Only one --config file is accepted.")
            config_path, index, refusal = _take_cli_value(args, index, value)
            if refusal is not None:
                return None, _write_error(err, refusal[0], refusal[1])
            has_override_input = True
        elif value.startswith("--config="):
            if config_path is not None:
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "Only one --config file is accepted.")
            inline = value.split("=", 1)[1]
            if inline == "" or inline.startswith("-"):
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "--config requires a non-empty path.")
            config_path = inline
            has_override_input = True
            index += 1
        elif value == "--set":
            item, index, refusal = _take_cli_value(args, index, value)
            if refusal is not None:
                return None, _write_error(err, refusal[0], refusal[1])
            cli_ops.append(("set", item))
            has_override_input = True
        elif value.startswith("--set="):
            inline = value.split("=", 1)[1]
            if inline == "" or inline.startswith("-"):
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "--set requires a KEY=VALUE operand.")
            cli_ops.append(("set", inline))
            has_override_input = True
            index += 1
        elif value == "--unset":
            item, index, refusal = _take_cli_value(args, index, value)
            if refusal is not None:
                return None, _write_error(err, refusal[0], refusal[1])
            cli_ops.append(("unset", item))
            has_override_input = True
        elif value.startswith("--unset="):
            inline = value.split("=", 1)[1]
            if inline == "" or inline.startswith("-"):
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "--unset requires a key operand.")
            cli_ops.append(("unset", inline))
            has_override_input = True
            index += 1
        elif value == "--secret-file":
            item, index, refusal = _take_cli_value(args, index, value)
            if refusal is not None:
                return None, _write_error(err, refusal[0], refusal[1])
            cli_ops.append(("secret-file", item))
            has_override_input = True
        elif value.startswith("--secret-file="):
            inline = value.split("=", 1)[1]
            if inline == "" or inline.startswith("-"):
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "--secret-file requires a KEY=PATH operand.")
            cli_ops.append(("secret-file", inline))
            has_override_input = True
            index += 1
        elif value == "--secret-fd":
            item, index, refusal = _take_cli_value(args, index, value)
            if refusal is not None:
                return None, _write_error(err, refusal[0], refusal[1])
            if "=" in item:
                fd_ref = item.split("=", 1)[1]
                if fd_ref in seen_secret_fds:
                    return None, _write_error(err, "CONFLICTING_ARGUMENT", "Duplicate secret file descriptor is not accepted.")
                if fd_ref:
                    seen_secret_fds.add(fd_ref)
            cli_ops.append(("secret-fd", item))
            has_override_input = True
        elif value.startswith("--secret-fd="):
            inline = value.split("=", 1)[1]
            if inline == "" or inline.startswith("-"):
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "--secret-fd requires a KEY=FD operand.")
            if "=" in inline:
                fd_ref = inline.split("=", 1)[1]
                if fd_ref in seen_secret_fds:
                    return None, _write_error(err, "CONFLICTING_ARGUMENT", "Duplicate secret file descriptor is not accepted.")
                if fd_ref:
                    seen_secret_fds.add(fd_ref)
            cli_ops.append(("secret-fd", inline))
            has_override_input = True
            index += 1
        elif value == "--mode":
            if mode_seen:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            item, index, refusal = _take_cli_value(args, index, value)
            if refusal is not None:
                return None, _write_error(err, refusal[0], refusal[1])
            mode_seen = True
            cli_ops.append(("cli_flag", ("deployment.mode", item)))
            has_override_input = True
        elif value.startswith("--mode="):
            if mode_seen:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            inline = value.split("=", 1)[1]
            if inline == "" or inline.startswith("-"):
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "--mode requires a non-empty value.")
            mode_seen = True
            cli_ops.append(("cli_flag", ("deployment.mode", inline)))
            has_override_input = True
            index += 1
        elif value == "--non-interactive":
            if non_interactive:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            non_interactive = True
            cli_ops.append(("cli_flag", ("deployment.non_interactive", True)))
            has_override_input = True
            index += 1
        elif value == "--dry-run":
            if dry_run_flag:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            dry_run_flag = True
            cli_ops.append(("cli_flag", ("deployment.dry_run", True)))
            has_override_input = True
            index += 1
        elif value == "--confirm-wipe":
            if confirm_wipe:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            confirm_wipe = True
            cli_ops.append(("cli_flag", ("deployment.confirm_wipe", True)))
            index += 1
        elif value == "--yes":
            if yes_flag:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            yes_flag = True
            index += 1
        elif value == "wipe":
            if action is not None:
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "Only one primary action is accepted.")
            action = "wipe"
            index += 1
        elif value == "--accept-image-drift":
            if accept_drift:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            accept_drift = True
            cli_ops.append(("cli_flag", ("deployment.accept_image_drift", True)))
            index += 1
        elif value == "--regenerate-secrets":
            if regenerate_flag:
                return None, _write_error(err, "UNKNOWN_ARGUMENT", "Duplicate option is not accepted.")
            regenerate_flag = True
            cli_ops.append(("cli_flag", ("deployment.regenerate_secrets", True)))
            has_override_input = True
            index += 1
        elif value in ("--print-config", "--dump-defaults"):
            if action is not None:
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "Only one export action is accepted.")
            action = value
            index += 1
        elif value == "config" and index + 1 < len(args) and args[index + 1] in ("show", "defaults"):
            if action is not None:
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "Only one export action is accepted.")
            action = "config " + args[index + 1]
            index += 2
        elif value == "config":
            return None, _write_error(err, "UNKNOWN_ARGUMENT", "The config action is not registered.")
        elif action is not None and not value.startswith("-"):
            return None, _write_error(err, "UNKNOWN_ARGUMENT", "Unexpected argument after action.")
        else:
            code, msg = _unregistered(value)
            return None, _write_error(err, code, msg)

    if dry_run_flag:
        for op, item in cli_ops:
            if op == "set" and isinstance(item, str) and "=" in item:
                raw_k, raw_v = item.split("=", 1)
                if schema.DEPRECATED_KEY_ALIASES.get(raw_k, raw_k) == "deployment.dry_run":
                    if not schema.coerce_value("deployment.dry_run", raw_v, environ=environment):
                        return None, _write_error(err, "CONFLICTING_ARGUMENT", "--dry-run cannot be disabled by --set or --unset.")
            elif op == "unset" and schema.DEPRECATED_KEY_ALIASES.get(item, item) == "deployment.dry_run":
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "--dry-run cannot be disabled by --set or --unset.")

    if regenerate_flag:
        for op, item in cli_ops:
            if op == "set" and isinstance(item, str) and "=" in item:
                raw_k, raw_v = item.split("=", 1)
                if schema.DEPRECATED_KEY_ALIASES.get(raw_k, raw_k) == "deployment.regenerate_secrets":
                    if not schema.coerce_value("deployment.regenerate_secrets", raw_v, environ=environment):
                        return None, _write_error(err, "CONFLICTING_ARGUMENT", "--regenerate-secrets cannot be disabled by --set or --unset.")
            elif op == "unset" and schema.DEPRECATED_KEY_ALIASES.get(item, item) == "deployment.regenerate_secrets":
                return None, _write_error(err, "CONFLICTING_ARGUMENT", "--regenerate-secrets cannot be disabled by --set or --unset.")

    return {
        "config_path": config_path,
        "cli_ops": cli_ops,
        "has_override_input": has_override_input,
        "accept_drift": accept_drift,
        "confirm_wipe": confirm_wipe,
        "yes_flag": yes_flag,
        "non_interactive": non_interactive,
        "dry_run_flag": dry_run_flag,
        "regenerate_flag": regenerate_flag,
        "action": action,
    }, None


def _fold_wipe_ops(cli_ops, dry_run_flag, environment):
    folded_confirm = False
    project_unset_last = False
    folded_dry_run = bool(dry_run_flag or config_loader._env_truthy(environment.get("DL45_DRY_RUN")))
    for op, item in cli_ops:
        if op == "cli_flag":
            canonical = schema.DEPRECATED_KEY_ALIASES.get(item[0], item[0])
            if canonical == "deployment.confirm_wipe":
                folded_confirm = bool(item[1])
            elif canonical == "deployment.project_name":
                project_unset_last = False
            elif canonical == "deployment.dry_run":
                folded_dry_run = bool(item[1])
        elif op == "set" and isinstance(item, str) and "=" in item:
            raw_key, raw_val = item.split("=", 1)
            canonical = schema.DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)
            if canonical == "deployment.confirm_wipe":
                folded_confirm = bool(schema.coerce_value(canonical, raw_val, environ=environment))
            elif canonical == "deployment.project_name":
                project_unset_last = False
            elif canonical == "deployment.dry_run":
                folded_dry_run = bool(schema.coerce_value(canonical, raw_val, environ=environment))
        elif op == "unset":
            canonical = schema.DEPRECATED_KEY_ALIASES.get(item, item)
            if canonical == "deployment.confirm_wipe":
                folded_confirm = False
            elif canonical == "deployment.project_name":
                project_unset_last = True
            elif canonical == "deployment.dry_run":
                folded_dry_run = bool(dry_run_flag or config_loader._env_truthy(environment.get("DL45_DRY_RUN")))
    return folded_confirm, project_unset_last, folded_dry_run


def precheck_dry_run_parent(argv, resolved_parent, explicit_dry=False, environ=None, stderr=None):
    """Validate CLI and canonical preview containment without touching state or TMPDIR."""
    args = list(sys.argv[1:] if argv is None else argv)
    err = sys.stderr if stderr is None else stderr
    environment = os.environ if environ is None else environ
    try:
        if legacy_wizard_arguments(args):
            return 13
        if args and args[0] in ("platform", "platform-preflight"):
            return 13
        life = _backup_gate_invocation(args)
        if life and life[0] in LIFECYCLE_COMMANDS:
            code, refusal = _parse_lifecycle(life)
            if refusal is not None:
                return _write_error(err, refusal[0], refusal[1])
            if code is not None:
                gate = GATES[code]
                unlocked_cards = _resolved_unlocked_closures()
                if gate.unlock not in unlocked_cards:
                    return _write_error(err, code, "The route is locked pending its designated safety closure.", 78)
                # Dry-run precheck unpacks only schema/config/app, so it never
                # runs a lifecycle handler. An open route runs later through
                # cli_main with the full module set, but a preview parent inside
                # the real deployment directory is refused here first.
            else:
                lrc = _lifecycle_route(life, None, err, unlocked=None, handlers=None, stdout=sys.stdout, environment=environment)
                if lrc != 0:
                    return lrc
            if not resolved_parent:
                raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The preview parent must exist.")
            rp_path = Path(resolved_parent)
            saved_pre = config_loader.resolve_saved_state_path(environ=environment, config_values=None, cli_ops=())
            if config_loader._path_inside_or_same(rp_path, saved_pre.parent):
                raise schema.ConfigError("INSECURE_PREVIEW", "Preview parent cannot reside inside the real deployment directory.")
            return 13
        parsed, err_rc = _parse_cli_flags(args, err, environment)
        if err_rc is not None:
            return err_rc
        config_path = parsed["config_path"]
        cli_ops = parsed["cli_ops"]
        has_override_input = parsed["has_override_input"]
        accept_drift = parsed["accept_drift"]
        confirm_wipe = parsed["confirm_wipe"]
        yes_flag = parsed["yes_flag"]
        non_interactive = parsed["non_interactive"]
        dry_run_flag = parsed["dry_run_flag"]
        regenerate_flag = parsed["regenerate_flag"]
        action = parsed["action"]

        if action in ("--dump-defaults", "config defaults"):
            if accept_drift or confirm_wipe or yes_flag:
                if has_override_input or confirm_wipe or yes_flag:
                    return _write_error(err, "CONFLICTING_ARGUMENT", "Schema defaults do not accept override inputs.")
                return _write_error(err, "UNKNOWN_ARGUMENT", "--accept-image-drift cannot be combined with schema defaults.")
            if has_override_input:
                return _write_error(err, "CONFLICTING_ARGUMENT", "Schema defaults do not accept override inputs.")
            return 0
        elif action == "wipe":
            if regenerate_flag:
                return _write_error(err, "CONFLICTING_ARGUMENT", "wipe cannot be combined with --regenerate-secrets.")
            config_loader.validate_wipe_request(True, confirm_wipe, yes=yes_flag)
            config_loader.prevalidate_cli_ops(cli_ops, environ=environment, non_interactive=non_interactive)
            folded_confirm, project_unset_last, folded_dry_run = _fold_wipe_ops(cli_ops, dry_run_flag, environment)
            config_loader.validate_wipe_request(True, bool(confirm_wipe and folded_confirm), yes=yes_flag)
            if project_unset_last and not folded_dry_run:
                raise schema.ConfigError(
                    "WIPE_PROJECT_REQUIRED",
                    "Wipe requires an explicit deployment.project_name (via --set, --config, or saved deploy-state.json) until logical project unification (DL-06) lands; schema default 'mega2' does not match the Compose project names.",
                    "deployment.project_name",
                )
        else:
            if action not in ("--print-config", "config show") and not has_override_input:
                if accept_drift or confirm_wipe or yes_flag:
                    return _write_error(err, "UNKNOWN_ARGUMENT", "The flag requires a registered action.")
                return _write_error(err, "UNKNOWN_SUBCOMMAND", "The subcommand is not registered.")
            config_loader.prevalidate_cli_ops(cli_ops, environ=environment, non_interactive=non_interactive)

        non_secret_ops = [op_pair for op_pair in cli_ops if op_pair[0] not in ("secret-file", "secret-fd")]
        _, _, folded_cli_dry = _fold_wipe_ops(non_secret_ops, dry_run_flag or explicit_dry, environment)

        parsed_cfg = None
        cfg_err = None
        if config_path is not None:
            try:
                parsed_cfg = config_loader.parse_config(config_path, environ=environment)
            except schema.ConfigError as exc:
                cfg_err = exc

        cfg_dry = bool((parsed_cfg or {}).get("deployment.dry_run"))
        has_dry_cli_set = any(
            (op == "cli_flag" and schema.DEPRECATED_KEY_ALIASES.get(it[0], it[0]) == "deployment.dry_run")
            or (op == "set" and isinstance(it, str) and "=" in it and schema.DEPRECATED_KEY_ALIASES.get(it.split("=", 1)[0], it.split("=", 1)[0]) == "deployment.dry_run")
            or (op == "unset" and schema.DEPRECATED_KEY_ALIASES.get(it, it) == "deployment.dry_run")
            for op, it in non_secret_ops
        )
        eff_dry = bool(folded_cli_dry if has_dry_cli_set else (dry_run_flag or explicit_dry or cfg_dry or config_loader._env_truthy(environment.get("DL45_DRY_RUN"))))
        if not eff_dry:
            if cfg_err is not None:
                raise cfg_err
            return 0

        if not resolved_parent:
            raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The preview parent must exist.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in str(resolved_parent)):
            raise schema.ConfigError("INSECURE_PREVIEW", "The preview parent path contains control characters.")

        rp_path = Path(resolved_parent)
        saved_path = config_loader.resolve_saved_state_path(environ=environment, config_values=parsed_cfg, cli_ops=non_secret_ops)
        saved_pre = config_loader.resolve_saved_state_path(environ=environment, config_values=parsed_cfg, cli_ops=())
        for prot in (saved_path.parent, saved_pre.parent):
            if config_loader._path_inside_or_same(rp_path, prot):
                raise schema.ConfigError("INSECURE_PREVIEW", "Preview parent cannot reside inside the real deployment directory.")
        if cfg_err is not None:
            raise cfg_err

        try:
            eff_saved = saved_path if config_loader.saved_state_exists(saved_path, environ=environment) else None
            state = config_loader.load_state(
                saved_path=eff_saved,
                environ=environment,
                config_values=parsed_cfg,
                cli_ops=non_secret_ops,
            )
            if config_loader._path_inside_or_same(rp_path, state["values"]["deployment.deploy_dir"]):
                raise schema.ConfigError("INSECURE_PREVIEW", "Preview parent cannot reside inside the real deployment directory.")
        except schema.ConfigError as exc:
            if exc.code == "INSECURE_PREVIEW":
                raise
            return 12
        return 12
    except schema.ConfigError as exc:
        err.write(format_config_error(exc))
        return 78 if exc.code == "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN" else 2
    except ValueError as exc:
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code:
            return _write_error(err, code, str(exc))
        return _write_error(err, "OPERATION_FAILED", "The operation could not be completed.")
    except Exception:
        return _write_error(err, "OPERATION_FAILED", "The operation could not be completed.")


def _require_cli_regenerate_flag(state, regenerate_flag):
    if state["values"].get("deployment.regenerate_secrets") and not regenerate_flag:
        raise schema.ConfigError(
            "CLI_FLAG_REQUIRED",
            "Credential regeneration requires the --regenerate-secrets flag.",
            "deployment.regenerate_secrets",
        )


def _require_derived_secrets_dir(state, *, fill=True, allow_empty=False):
    from deploy_local.py import secrets_mgr
    try:
        secrets_mgr.require_derived_secrets_dir(state["values"], fill=fill, allow_empty=allow_empty)
    except secrets_mgr.Refusal as exc:
        if exc.code in ("UNSAFE_PATH", "UNSAFE_SECRETS_DIR") and not getattr(exc, "message", None):
            msg = "Refusing a secrets directory that does not match the derived project path."
            key = "paths.secrets_dir"
        else:
            msg = getattr(exc, "message", None) or f"Credential preflight refused: {exc.code}."
            key = getattr(exc, "key", None)
        raise schema.ConfigError(exc.code, msg, key) from exc


def _run_secrets_dry_run_probe(resolved_state):
    from deploy_local.py import secrets_mgr
    values = resolved_state["values"]
    mode = values["deployment.mode"]
    is_external = values.get("database.mode") == "external"
    root = secrets_mgr.require_derived_secrets_dir(values)
    bind_keys = (
        secrets_mgr.EXTERNAL_ACTIVE_BIND_KEYS
        if is_external
        else ("paths.postgres_dir", "paths.rustfs_dir")
    )
    has_retained_bind = any(secrets_mgr.retained(values.get(k)) for k in bind_keys)
    try:
        verified = None
        if root.exists() or root.is_symlink():
            secrets_mgr.private_root(root, create=False)
            secrets_mgr._validate_publish_tx_read_only(root)
        if is_external:
            secrets_mgr._validate_external_mode_scope(values)
            if root.exists() and ((root / "postgres.env").exists() or secrets_mgr._has_pending_wal(root)):
                raise secrets_mgr.Refusal("EXTERNAL_PG_STATE_CONFLICT")
            verified = secrets_mgr._verify_external_with_migrator(values)
            ext_model = secrets_mgr._validate_external_mode_compose(
                values,
                require_source=True,
                include_yaml_volumes=True,
                state=resolved_state,
            )
            secrets_mgr._inspect_external_dry_run_storage(root, values, verified=verified, model=ext_model, state=resolved_state)
        if not (root.exists() or root.is_symlink() or has_retained_bind):
            return
        saved = (
            secrets_mgr.saved_values(root, validate_dsns=not is_external)
            if root.exists()
            else {}
        )
        gen_doc = secrets_mgr._read_generation(root) if root.exists() else None
        pg_address = secrets_mgr.local_pg_address(values, root)
        if (
            not is_external
            and (gen_doc is None or gen_doc.get("complete") is True)
            and saved
            and secrets_mgr.generation_complete(root, mode, address=pg_address)
        ):
            secrets_mgr.prepare(root, values, False, pg_address, dry_run=True, verified=verified)
            return
        has_cred_evidence = (
            secrets_mgr._has_project_credential_evidence(root)
            if root.exists()
            else False
        )
        has_legacy = (
            False
            if (is_external or not root.exists())
            else secrets_mgr._has_legacy_evidence(root, raise_on_probe_error=has_cred_evidence)
        )
        has_override = root.exists() and (
            (root / "deploy-local.compose.yml").exists()
            or (root / "deploy-local.compose.yml").is_symlink()
        )
        if (
            has_retained_bind
            or has_legacy
            or has_override
            or saved
            or gen_doc is not None
            or has_cred_evidence
        ):
            secrets_mgr.prepare(root, values, False, pg_address, dry_run=True, verified=verified)
    except secrets_mgr.Refusal as exc:
        raise schema.ConfigError(
            exc.code,
            getattr(exc, "message", None) or f"Credential preflight refused: {exc.code}.",
        ) from exc


def _reversible_write_handler(args, err, stdout=None, environ=None):
    if __package__:
        from . import test_runner
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_runner
    return test_runner.main(args[1:], stdout=stdout, environ=environ)


LIFECYCLE_HANDLERS["REVERSIBLE_WRITE_NOT_YET_ENABLED"] = _reversible_write_handler


def _full_disposable_handler(args, err, stdout=None, environ=None):
    """Public `test --mode=full-disposable`. Flags after `test` are forwarded intact."""
    if __package__:
        from . import test_runner
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import test_runner
    env = os.environ if environ is None else environ
    previous = env.get("DL_DISPOSABLE_ADAPTER")
    env["DL_DISPOSABLE_ADAPTER"] = "1"
    try:
        return test_runner.main(list(args[1:]), stdout=stdout, environ=env)
    finally:
        if previous is None:
            env.pop("DL_DISPOSABLE_ADAPTER", None)
        else:
            env["DL_DISPOSABLE_ADAPTER"] = previous


def _backup_lifecycle_handler(args, err, stdout=None):
    """Lifecycle handler for the opened public backup gate."""
    if __package__:
        from . import backup_restore
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import backup_restore
    return int(backup_restore.cli(list(args[1:]), out=stdout, err=err, drivers=backup_restore.site_drivers()) or 0)


LIFECYCLE_HANDLERS["BACKUP_NOT_YET_ENABLED"] = _backup_lifecycle_handler
def _restore_lifecycle_handler(args, err, stdout=None):
    """Lifecycle handler for the opened public restore gate (DL-136)."""
    if __package__:
        from . import backup_restore
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import backup_restore
    return int(backup_restore.restore_cli(list(args), out=stdout, err=err) or 0)


LIFECYCLE_HANDLERS["BACKUP_VERIFY_NOT_YET_ENABLED"] = _backup_lifecycle_handler
def _update_lifecycle_handler(args, err):
    """Lifecycle handler for the opened public `update --check` gate (DL-32)."""
    if __package__:
        from . import updater
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import updater
    return int(updater.cli(list(args)) or 0)


LIFECYCLE_HANDLERS["RESTORE_NOT_YET_ENABLED"] = _restore_lifecycle_handler
LIFECYCLE_HANDLERS["UPDATE_CHECK_NOT_YET_ENABLED"] = _update_lifecycle_handler
def _migrate_lifecycle_handler(args, err, stdout=None):
    """Dispatch imports and unfreeze routes already admitted by the lifecycle gates."""
    if _missing_revoke_receipt_operand(args):
        return _write_error(
            err,
            "REVOKE_RECEIPT_REQUIRED",
            "migrate unfreeze --revoke-receipt needs a receipt file",
        )
    if __package__:
        from . import migrator
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import migrator
    # Let the migrator validate required operands before selecting its handler.
    out = sys.stdout if stdout is None else stdout
    try:
        return int(migrator.migrate_cli(args[1:], out=out, err=err) or 0)
    except migrator.MigrateError as exc:
        return _write_error(err, exc.code, exc.message)


def _migrate_drill_export_handler(args, err, stdout=None, environment=None):
    if __package__:
        from . import migrator
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import migrator
    options = {}
    _, refusal = _parse_lifecycle(args, migrate_options=options)
    if refusal:
        return _write_error(err, *refusal)
    env = os.environ if environment is None else environment
    drivers = {}
    for key, source in (("passphrase_file", migrator.PASSPHRASE_FILE_ENV),
                        ("passphrase_fd", migrator.PASSPHRASE_FD_ENV)):
        value = env.pop(source, None)
        if value:
            if key in options:
                return _write_error(err, "PASSPHRASE_SOURCE_CONFLICT", "Use one passphrase source.")
            options[key] = value
    if "passphrase_file" in options or "passphrase_fd" in options:
        try:
            drivers["passphrase"] = migrator.resolve_export_passphrase(options)["passphrase"]
        except migrator.MigrateError as exc:
            return _write_error(err, exc.code, exc.message)
        options.pop("passphrase_file", None)
        options.pop("passphrase_fd", None)
    out = sys.stdout if stdout is None else stdout
    return int(migrator.export_command(options, drivers=drivers, out=out, err=err) or 0)


LIFECYCLE_HANDLERS["UPDATE_NOT_YET_ENABLED"] = _update_lifecycle_handler
LIFECYCLE_HANDLERS["MIGRATE_UNFREEZE_NOT_YET_ENABLED"] = _migrate_lifecycle_handler
LIFECYCLE_HANDLERS["MIGRATE_EXPORT_NOT_YET_ENABLED"] = _migrate_drill_export_handler
LIFECYCLE_HANDLERS["MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"] = _migrate_lifecycle_handler
LIFECYCLE_HANDLERS["MIGRATE_DRILL_NOT_YET_ENABLED"] = _migrate_lifecycle_handler
LIFECYCLE_HANDLERS["MIGRATE_TARGET_NOT_YET_ENABLED"] = _migrate_lifecycle_handler
LIFECYCLE_HANDLERS["MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"] = _migrate_lifecycle_handler
LIFECYCLE_HANDLERS["MIGRATE_CUTOVER_NOT_YET_ENABLED"] = _migrate_lifecycle_handler


def cli_main(argv=None, stage=None, unlocked=None, handlers=None, environ=None, stdout=None, stderr=None, wizard=None, state_saver=None, state_stat=None, wipe_runner=None, preview_parent=None, authority_docker=None):
    """Strict CLI dispatcher: gates, redacted exports, overrides, secret channels, wipe and dry-run."""
    args = list(sys.argv[1:] if argv is None else argv)
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    environment = os.environ if environ is None else environ
    if args and args[0] in ("platform", "platform-preflight"):
        return main(args)
    if args and args[0] == "manifest":
        return _manifest_cli(args[1:])
    if args and args[0] in ("status", "authority"):
        return _manifest_cli(args)
    if args and args[0] == "image-check":
        return _unknown_deferred_command(args[0], err)
    try:
        if legacy_wizard_arguments(args):
            if wizard is None:
                return _write_error(
                    err,
                    "WIZARD_UNAVAILABLE",
                    "The interactive wizard is only available through deploy-local.sh.",
                )
            return int(wizard(args) or 0)
        life = _backup_gate_invocation(args)
        if life and life[0] in LIFECYCLE_COMMANDS:
            life = _sanitize_migrate_child_argv(life)
            return _lifecycle_route(life, stage, err, unlocked=unlocked, handlers=handlers, stdout=out, environment=environment)

        parsed, err_rc = _parse_cli_flags(args, err, environment)
        if err_rc is not None:
            return err_rc
        config_path = parsed["config_path"]
        cli_ops = parsed["cli_ops"]
        has_override_input = parsed["has_override_input"]
        accept_drift = parsed["accept_drift"]
        confirm_wipe = parsed["confirm_wipe"]
        yes_flag = parsed["yes_flag"]
        non_interactive = parsed["non_interactive"]
        dry_run_flag = parsed["dry_run_flag"]
        regenerate_flag = parsed["regenerate_flag"]
        action = parsed["action"]

        if action in ("--dump-defaults", "config defaults"):
            if accept_drift or confirm_wipe or yes_flag:
                if has_override_input or confirm_wipe or yes_flag:
                    return _write_error(err, "CONFLICTING_ARGUMENT", "Schema defaults do not accept override inputs.")
                return _write_error(err, "UNKNOWN_ARGUMENT", "--accept-image-drift cannot be combined with schema defaults.")
            if has_override_input:
                return _write_error(err, "CONFLICTING_ARGUMENT", "Schema defaults do not accept override inputs.")
            payload = defaults_bytes()
        elif action == "wipe":
            if regenerate_flag:
                return _write_error(err, "CONFLICTING_ARGUMENT", "wipe cannot be combined with --regenerate-secrets.")
            config_loader.validate_wipe_request(True, confirm_wipe, yes=yes_flag)
            config_loader.prevalidate_cli_ops(cli_ops, environ=environment, non_interactive=non_interactive)

            folded_confirm, project_unset_last, folded_dry_run = _fold_wipe_ops(cli_ops, dry_run_flag, environment)
            config_loader.validate_wipe_request(True, bool(confirm_wipe and folded_confirm), yes=yes_flag)
            if project_unset_last and not folded_dry_run:
                raise schema.ConfigError(
                    "WIPE_PROJECT_REQUIRED",
                    "Wipe requires an explicit deployment.project_name (via --set, --config, or saved deploy-state.json) until logical project unification (DL-06) lands; schema default 'mega2' does not match the Compose project names.",
                    "deployment.project_name",
                )

            def _wipe_preflight():
                parsed_cfg = config_loader.parse_config(config_path, environ=environment) if config_path is not None else None
                saved_path = config_loader.resolve_saved_state_path(
                    environ=environment,
                    config_values=parsed_cfg,
                    cli_ops=cli_ops,
                )
                effective_saved = (
                    saved_path
                    if config_loader.saved_state_exists(saved_path, environ=environment, stat_fn=state_stat)
                    else None
                )
                try:
                    state = config_loader.load_state(
                        saved_path=effective_saved,
                        environ=environment,
                        config_values=parsed_cfg,
                        cli_ops=cli_ops,
                        require_external_secrets=False,
                    )
                except schema.ConfigError as exc:
                    if folded_dry_run and exc.code == "INVALID_SAVED_STATE":
                        raise schema.ConfigError(
                            "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN",
                            "Dry-run forbids image and container mutations.",
                        ) from exc
                    raise
                effective_confirm = bool(confirm_wipe and state["values"]["deployment.confirm_wipe"])
                config_loader.validate_wipe_request(True, effective_confirm, yes=yes_flag)
                if non_interactive:
                    config_loader.validate_non_interactive_mode(state["values"]["deployment.mode"])
                _require_cli_regenerate_flag(state, regenerate_flag)
                _require_derived_secrets_dir(state)
                if state["values"].get("deployment.regenerate_secrets"):
                    raise schema.ConfigError("CONFLICTING_ARGUMENT", "wipe cannot be combined with --regenerate-secrets.")
                dry_run = bool(dry_run_flag or state["values"]["deployment.dry_run"]) or config_loader._env_truthy(environment.get("DL45_DRY_RUN"))
                if not dry_run and state["provenance"]["deployment.project_name"] == "default":
                    raise schema.ConfigError(
                        "WIPE_PROJECT_REQUIRED",
                        "Wipe requires an explicit deployment.project_name (via --set, --config, or saved deploy-state.json) until logical project unification (DL-06) lands; schema default 'mega2' does not match the Compose project names.",
                        "deployment.project_name",
                    )
                project = state["values"]["deployment.project_name"]
                deploy_dir = state["values"].get("deployment.deploy_dir")
                return effective_confirm, project, dry_run, deploy_dir, _deploy_images_from_state(state), state

            def _wipe_mutate(effective_confirm, project, dry_run, deploy_dir, deploy_images, resolved_state=None):
                def _do_wipe():
                    return config_loader.wipe_managed(
                        True,
                        effective_confirm,
                        yes=yes_flag,
                        project=project,
                        dry_run=dry_run,
                        runner=wipe_runner,
                        environ=environment,
                    )

                if dry_run or not _authority_session_required(authority_docker):
                    return _do_wipe()
                manifest_mod = _manifest_mod()
                probe_docker = _session_docker(authority_docker, environment)

                def _recheck_wipe(_info):
                    root = manifest_mod.authority_root_for(project, environment, deploy_dir=deploy_dir)
                    if _info.get("state") == "first_claim" or not manifest_mod.wipe_target_visible(project, root, probe_docker):
                        raise manifest_mod.AuthorityError(
                            "WIPE_PROJECT_NOT_FOUND",
                            "No managed Compose resources were found for the specified project.",
                        )

                try:
                    manifest_mod.daemon_probe(probe_docker)
                    root = manifest_mod.authority_root_for(project, environment, deploy_dir=deploy_dir)
                    if not manifest_mod.wipe_target_visible(project, root, probe_docker):
                        raise manifest_mod.AuthorityError(
                            "WIPE_PROJECT_NOT_FOUND",
                            "No managed Compose resources were found for the specified project.",
                        )
                except manifest_mod.AuthorityError as exc:
                    raise schema.ConfigError(exc.code, exc.message) from exc
                return _run_with_write_authority(
                    "wipe",
                    project,
                    _authority_environ(environment, resolved_state),
                    _do_wipe,
                    docker=probe_docker,
                    deploy_dir=deploy_dir,
                    deploy_images=deploy_images,
                    precommit=_recheck_wipe,
                    live_probe=_authority_live_probe(resolved_state or {"values": {"deployment.project_name": project}}),
                )

            if non_interactive:
                resolved_holder = []

                def _capture_preflight():
                    resolved_holder.append(_wipe_preflight())

                config_loader.run_non_interactive(
                    _capture_preflight,
                    lambda: _wipe_mutate(*resolved_holder[0][:5], resolved_state=resolved_holder[0][5]),
                )
            else:
                wiped = _wipe_preflight()
                _wipe_mutate(*wiped[:5], resolved_state=wiped[5])
            return 0
        elif action in ("--print-config", "config show"):
            config_loader.prevalidate_cli_ops(cli_ops, environ=environment, non_interactive=non_interactive)
            parsed_cfg = config_loader.parse_config(config_path, environ=environment) if config_path is not None else None
            saved_path = config_loader.resolve_saved_state_path(
                environ=environment,
                config_values=parsed_cfg,
                cli_ops=cli_ops,
            )
            effective_saved = (
                saved_path
                if config_loader.saved_state_exists(saved_path, environ=environment, stat_fn=state_stat)
                else None
            )
            is_config_show_non_dry = (
                action == "config show"
                and not dry_run_flag
                and not config_loader._env_truthy(environment.get("DL45_DRY_RUN"))
            )
            state = config_loader.load_state(
                saved_path=effective_saved,
                environ=environment,
                config_values=parsed_cfg,
                cli_ops=cli_ops,
                require_external_secrets=not is_config_show_non_dry,
            )
            if is_config_show_non_dry and bool(state["values"]["deployment.dry_run"]):
                schema.derive_values(state, environ=environment, require_external_secrets=True)
            if non_interactive:
                config_loader.validate_non_interactive_mode(state["values"]["deployment.mode"])
            _require_cli_regenerate_flag(state, regenerate_flag)
            _require_derived_secrets_dir(state, fill=False, allow_empty=True)
            if action == "config show" and state["provenance"].get("database.mode") == "default":
                from deploy_local.py import secrets_mgr
                sec_root = Path(state["values"]["paths.secrets_dir"])
                if sec_root.exists() or sec_root.is_symlink():
                    try:
                        gen_doc = secrets_mgr._read_generation(sec_root)
                    except secrets_mgr.Refusal:
                        gen_doc = None
                    if isinstance(gen_doc, dict) and gen_doc.get("database_mode") == "external":
                        schema.apply_value(state, "database.mode", "external", "saved", environ=environment)
            is_effective_dry = (
                dry_run_flag
                or bool(state["values"]["deployment.dry_run"])
                or config_loader._env_truthy(environment.get("DL45_DRY_RUN"))
            )
            if (
                state["values"].get("database.mode") == "external"
                and (action != "config show" or is_effective_dry)
            ):
                from deploy_local.py import secrets_mgr
                try:
                    needs_mig = secrets_mgr._compose_has_mega2_migrator(state["values"])
                    secrets_mgr.external_plan(
                        state["values"],
                        state["values"]["deployment.mode"],
                        needs_mega2_migration=needs_mig,
                    )
                except secrets_mgr.Refusal as exc:
                    raise schema.ConfigError(exc.code, f"External PostgreSQL plan refused: {exc.code}.") from exc
            if is_effective_dry:
                if state["values"].get("database.mode") == "external":
                    _run_secrets_dry_run_probe(state)
                payload = _render_dry_run_preview(state, environment, preview_parent, extra_protected_dirs=(saved_path.parent,), stderr=err)
            else:
                if action == "--print-config" and any(
                    v in ("secret-file", "secret-fd") for v in (state.get("provenance") or {}).values()
                ):
                    schema._ensure_private_project_dir(
                        state["values"]["paths.secrets_dir"],
                        environ=environment,
                        state=state,
                    )
                payload = schema.json_bytes(state_document_with_drill_paths(state, redact=True))
        else:
            if not has_override_input:
                if accept_drift or confirm_wipe or yes_flag:
                    return _write_error(err, "UNKNOWN_ARGUMENT", "The flag requires a registered action.")
                return _write_error(err, "UNKNOWN_SUBCOMMAND", "The subcommand is not registered.")

            config_loader.prevalidate_cli_ops(cli_ops, environ=environment, non_interactive=non_interactive)

            def _resolve_and_validate():
                parsed_cfg = config_loader.parse_config(config_path, environ=environment) if config_path is not None else None
                saved_path = config_loader.resolve_saved_state_path(
                    environ=environment,
                    config_values=parsed_cfg,
                    cli_ops=cli_ops,
                )
                effective_saved = (
                    saved_path
                    if config_loader.saved_state_exists(saved_path, environ=environment, stat_fn=state_stat)
                    else None
                )
                state = config_loader.load_state(
                    saved_path=effective_saved,
                    environ=environment,
                    config_values=parsed_cfg,
                    cli_ops=cli_ops,
                    require_external_secrets=not bool(regenerate_flag),
                )
                if non_interactive:
                    config_loader.validate_non_interactive_mode(state["values"]["deployment.mode"])
                _require_cli_regenerate_flag(state, regenerate_flag)
                from deploy_local.py import secrets_mgr
                is_dry_resolve = (
                    dry_run_flag
                    or bool(state["values"].get("deployment.dry_run"))
                    or config_loader._env_truthy(environment.get("DL45_DRY_RUN"))
                )
                if (
                    not is_dry_resolve
                    and (regenerate_flag or state["values"].get("deployment.regenerate_secrets"))
                    and not (non_interactive or state["values"].get("deployment.non_interactive"))
                ):
                    raise schema.ConfigError("NON_INTERACTIVE_REQUIRED", "--regenerate-secrets requires --non-interactive.")
                is_mutation_target = (
                    not is_dry_resolve
                    and (
                        bool(regenerate_flag)
                        or bool(state["values"].get("deployment.regenerate_secrets"))
                        or state["values"].get("database.mode") == "external"
                    )
                )
                try:
                    secrets_mgr.resolve_legacy_default_project(
                        state,
                        environ=environment,
                        require_docker_inventory=is_mutation_target,
                    )
                except secrets_mgr.Refusal as exc:
                    raise schema.ConfigError(
                        exc.code,
                        getattr(exc, "message", None) or f"Project resolution refused: {exc.code}.",
                        getattr(exc, "key", None) or "deployment.project_name",
                    ) from exc
                _require_derived_secrets_dir(state)
                return saved_path, state

            def _pending_unset_keys():
                unset_keys = []
                final_ops = {}
                for op, item in cli_ops:
                    if op == "unset":
                        key = schema.DEPRECATED_KEY_ALIASES.get(item, item)
                        final_ops[key] = "unset"
                        if key not in unset_keys:
                            unset_keys.append(key)
                    elif op == "set" and isinstance(item, str) and "=" in item:
                        key = item.split("=", 1)[0]
                        final_ops[schema.DEPRECATED_KEY_ALIASES.get(key, key)] = "set"
                    elif op in ("secret-file", "secret-fd") and isinstance(item, str) and "=" in item:
                        key = item.split("=", 1)[0]
                        final_ops[schema.DEPRECATED_KEY_ALIASES.get(key, key)] = "set"
                    elif op == "cli_flag" and isinstance(item, tuple) and len(item) == 2:
                        final_ops[schema.DEPRECATED_KEY_ALIASES.get(item[0], item[0])] = "set"
                return [k for k in unset_keys if final_ops.get(k) == "unset"]

            def _commit_unsets(saved_path):
                commit_unsets = _pending_unset_keys()
                if commit_unsets:
                    config_loader.unset_saved_values(
                        saved_path,
                        commit_unsets,
                        environ=environment,
                        saver=state_saver,
                        stat_fn=state_stat,
                    )

            def _run_regenerate_secrets(resolved_state, *, dry_run=False, saved_path=None):
                from deploy_local.py import secrets_mgr
                project = resolved_state["values"]["deployment.project_name"]
                deploy_dir = resolved_state["values"].get("deployment.deploy_dir")

                def _regen():
                    return secrets_mgr.regenerate_from_state(
                        resolved_state,
                        dry_run=dry_run,
                        environ=environment,
                        saved_path=saved_path,
                    )

                try:
                    if dry_run or not _authority_session_required(authority_docker):
                        return _regen()
                    secrets_mgr.regenerate_from_state(
                        resolved_state,
                        dry_run=True,
                        environ=environment,
                        saved_path=saved_path,
                    )
                    locked_project = resolved_state["values"]["deployment.project_name"]
                    deploy_dir = resolved_state["values"].get("deployment.deploy_dir")

                    def _recheck_regenerate(_info):
                        secrets_mgr.regenerate_from_state(
                            resolved_state,
                            dry_run=True,
                            environ=environment,
                            saved_path=saved_path,
                        )
                        if resolved_state["values"]["deployment.project_name"] != locked_project:
                            raise _manifest_mod().AuthorityError(
                                "AUTHORITY_CONFLICT",
                                "project resolution changed while the write-authority lock was held",
                            )

                    return _run_with_write_authority(
                        "deploy",
                        locked_project,
                        _authority_environ(environment, resolved_state),
                        _regen,
                        docker=_session_docker(authority_docker, environment),
                        deploy_dir=deploy_dir,
                        deploy_images=_deploy_images_from_state(resolved_state),
                        precommit=_recheck_regenerate,
                        live_probe=_authority_live_probe(resolved_state),
                    )
                except secrets_mgr.Refusal as exc:
                    raise schema.ConfigError(exc.code, f"Secret regeneration refused: {exc.code}.") from exc

            def _run_external_install(resolved_state, *, saved_path=None, unset_keys=None):
                from deploy_local.py import secrets_mgr
                project = resolved_state["values"]["deployment.project_name"]
                deploy_dir = resolved_state["values"].get("deployment.deploy_dir")

                def _install():
                    return secrets_mgr.install_external_from_state(
                        resolved_state,
                        saved_path=saved_path,
                        state_saver=state_saver,
                        environ=environment,
                        unset_keys=unset_keys,
                    )

                def _check_install_target(_info):
                    # Keep pre-adoption checks for ordinary writes. A validated
                    # unresolved journal must instead be reconciled by the
                    # installer under install.lock before inspecting live files.
                    values = resolved_state["values"]
                    root = secrets_mgr.require_derived_secrets_dir(values)
                    if os.path.lexists(root / secrets_mgr.PUBLISH_TX):
                        secrets_mgr.private_root(root, create=False)
                        record = secrets_mgr._parse_and_validate_publish_tx(root, root / "deploy-local.compose.yml")
                        if record is not None and record[0] == "unresolved":
                            secrets_mgr._validate_external_mode_scope(values)
                            if (root / "postgres.env").exists() or secrets_mgr._has_pending_wal(root):
                                raise secrets_mgr.Refusal("EXTERNAL_PG_STATE_CONFLICT")
                            return
                    _run_secrets_dry_run_probe(resolved_state)

                try:
                    if not _authority_session_required(authority_docker):
                        # The installer verifies each enabled identity before
                        # opening the install lock, including during recovery.
                        return _install()
                    # Refuse invalid credentials before allocating authority
                    # state. Recheck the target under both authority locks.
                    _check_install_target(None)
                    return _run_with_write_authority(
                        "deploy",
                        project,
                        _authority_environ(environment, resolved_state),
                        _install,
                        docker=_session_docker(authority_docker, environment),
                        deploy_dir=deploy_dir,
                        deploy_images=_deploy_images_from_state(resolved_state),
                        precommit=_check_install_target,
                        live_probe=_authority_live_probe(resolved_state),
                    )
                except secrets_mgr.Refusal as exc:
                    raise schema.ConfigError(exc.code, f"External PostgreSQL install refused: {exc.code}.") from exc
                except subprocess.CalledProcessError as exc:
                    detail = getattr(exc, "_redacted_stderr_tail", None)
                    msg = (
                        f"Failed to start external PostgreSQL deployment: {detail}"
                        if detail
                        else "Failed to start external PostgreSQL deployment."
                    )
                    raise schema.ConfigError("COMPOSE_UP_FAILED", msg) from exc

            def _finalize_override(saved_path, resolved_state):
                is_dry = dry_run_flag or bool(resolved_state["values"]["deployment.dry_run"]) or config_loader._env_truthy(environment.get("DL45_DRY_RUN"))
                _require_cli_regenerate_flag(resolved_state, regenerate_flag)
                _require_derived_secrets_dir(resolved_state)
                is_regen = bool(regenerate_flag)
                pending_unsets = _pending_unset_keys() if is_regen else []
                if is_regen and pending_unsets and config_loader.saved_state_exists(saved_path, environ=environment, stat_fn=state_stat):
                    saved_keys = schema.read_saved_values(saved_path, environ=environment)
                    persisted_unsets = [k for k in pending_unsets if k in saved_keys]
                    if persisted_unsets:
                        raise schema.ConfigError(
                            "CONFLICTING_ARGUMENT",
                            "--unset of persisted settings cannot be combined with --regenerate-secrets.",
                            persisted_unsets[0],
                        )
                if is_dry:
                    if is_regen:
                        _run_regenerate_secrets(resolved_state, dry_run=True, saved_path=saved_path)
                    else:
                        _run_secrets_dry_run_probe(resolved_state)
                    preview_bytes = _render_dry_run_preview(resolved_state, environment, preview_parent, extra_protected_dirs=(saved_path.parent,), stderr=err)
                    if dry_run_flag:
                        if hasattr(out, "buffer"):
                            out.buffer.write(preview_bytes)
                            out.buffer.flush()
                        else:
                            out.write(preview_bytes.decode("utf-8"))
                    return
                if is_regen:
                    if not (non_interactive or resolved_state["values"].get("deployment.non_interactive")):
                        raise schema.ConfigError("NON_INTERACTIVE_REQUIRED", "--regenerate-secrets requires --non-interactive.")
                    _run_regenerate_secrets(resolved_state, dry_run=False, saved_path=saved_path)
                    _commit_unsets(saved_path)
                elif resolved_state["values"].get("database.mode") == "external":
                    if not (non_interactive or resolved_state["values"].get("deployment.non_interactive")):
                        raise schema.ConfigError("NON_INTERACTIVE_REQUIRED", "External database mode requires --non-interactive.")
                    _run_external_install(resolved_state, saved_path=saved_path, unset_keys=_pending_unset_keys())
                else:
                    _commit_unsets(saved_path)

            if non_interactive:
                resolved_holder = []
                config_loader.run_non_interactive(
                    lambda: resolved_holder.append(_resolve_and_validate()),
                    lambda: _finalize_override(resolved_holder[0][0], resolved_holder[0][1]),
                )
            else:
                saved_path, resolved_state = _resolve_and_validate()
                _finalize_override(saved_path, resolved_state)
            return 0

        if hasattr(out, "buffer"):
            out.buffer.write(payload)
            out.buffer.flush()
        else:
            out.write(payload.decode("utf-8"))
        return 0
    except schema.ConfigError as exc:
        err.write(format_config_error(exc))
        return 78 if exc.code == "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN" else 2
    except ValueError as exc:
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code:
            return _write_error(err, code, str(exc))
        return _write_error(err, "OPERATION_FAILED", "The operation could not be completed.")
    except Exception:
        return _write_error(err, "OPERATION_FAILED", "The operation could not be completed.")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
