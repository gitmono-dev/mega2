"""Single-page Rail overview: provenance, search, one confirm, ports, and masked secrets."""
import errno
import fcntl
import hashlib
import importlib
import json
import os
import pty
import select
import signal
import socket
import stat
import subprocess
import sys
import termios
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

sys.dont_write_bytecode = True


def load(name):
    if __package__:
        return importlib.import_module("." + name, __package__)
    package_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root = os.path.dirname(package_dir)
    if root not in sys.path:
        sys.path.insert(0, root)
    return importlib.import_module("deploy_local.py." + name)


schema = load("options_schema")
events = load("events")
config_loader = load("config_loader")
secrets_mgr = load("secrets_mgr")

QUICK_ZH = "按当前默认配置快速部署"
QUICK_EN = "Deploy now with the current defaults"
CONTROLS_ZH = "命令：search <词>  port <键> <端口>  secret [键]  quick  quit"
CONTROLS_EN = "Commands: search <query>  port <key> <port>  secret [key]  quick  quit"
ALIASES = {
    "端口": "port",
    "端口冲突": "port",
    "镜像": "image",
    "秘钥": "secret",
    "密钥": "secret",
    "密码": "password",
    "数据库密码": "database.password",
    "飞书": "feishu",
    "数据库": "database",
    "部署": "deploy",
    "项目": "project",
    "证书": "tls",
    "域名": "domain",
    "语言": "lang",
    "网关": "gateway",
    "gateway port": "ports.gateway",
    "存储": "paths",
    "对象存储": "rustfs",
    "管理员": "mega2.admin",
    "邮件": "megaui.email",
    "短信": "sms",
    "日志": "compose",
}
SEARCH_HINTS = {
    "database.password": "数据库密码 password",
    "secrets.rustfs_access_key": "对象存储 rustfs",
    "secrets.rustfs_secret_key": "对象存储 rustfs",
    "megaui.sms.enabled": "短信 sms",
    "megaui.sms.account_id": "短信 sms",
    "megaui.sms.auth_token": "短信 sms",
    "compose.file": "日志 compose",
    "compose.ref": "日志 compose",
    "compose.base_url": "日志 compose",
    "compose.source": "日志 compose",
    "ports.gateway_ssh": "gateway port 网关端口",
    "ports.gateway_web": "gateway port 网关端口",
    "ports.gateway_git": "gateway port 网关端口",
    "ports.gateway_object": "gateway port 网关端口",
}
ABSENT_REVISION = "absent"
_DSN_FILES = (
    ("mega2", "MEGA_DATABASE__DB_URL"),
    ("mega2", "MEGA_DATABASE__VIEWS_URL"),
    ("megaui-next", "DATABASE_URL"),
    ("website-db-init", "DATABASE_URL"),
    ("website-db-init", "DATABASE_ADMIN_URL"),
)
_WIZARD_HINTS = (
    "输入序号",
    "Enter a number",
    "1 中文 / 2 English",
)


def _state_path(env=None):
    env = os.environ if env is None else env
    explicit = env.get("HUB_STATE_FILE")
    if explicit:
        return Path(explicit).expanduser()
    return config_loader.resolve_saved_state_path(environ=env)


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _probe_state_file(path):
    """Return (status, bytes). status is absent, ok, or error."""
    if path is None:
        return "absent", None
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "absent", None
    except OSError as exc:
        return "error", str(exc)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "error", "state path is not a regular file"
    try:
        data = path.read_bytes()
    except OSError as exc:
        return "error", str(exc)
    return "ok", data


def _revision_of(status, data):
    if status == "absent":
        return ABSENT_REVISION
    if status == "ok" and data is not None:
        return _digest(data)
    return None


def _blank_failure(saved, message):
    state = schema.initial_state()
    state["_load_error"] = message
    state["_state_path"] = str(saved) if saved is not None else None
    state["_revision"] = None
    state["_dirty"] = False
    state["_project_ready"] = False
    return state


def _load_effective_state(environ=None):
    env = os.environ if environ is None else environ
    saved = _state_path(env)
    try:
        parent_ready = saved is not None and saved.parent.exists()
        if parent_ready:
            with schema.locked_saved_state(saved):
                return _load_locked(saved, env)
        return _load_locked(saved, env)
    except (schema.ConfigError, OSError, ValueError) as exc:
        return _blank_failure(saved, str(exc))


def _load_locked(saved, env):
    status, payload = _probe_state_file(saved)
    if status == "error":
        return _blank_failure(saved, payload)
    if status == "absent":
        loaded = schema.load_state(None, environ=env, require_external_secrets=False)
        loaded["_state_path"] = str(saved) if saved is not None else None
        loaded["_revision"] = ABSENT_REVISION
        loaded["_dirty"] = False
        loaded["_project_ready"] = bool(loaded["values"].get("deployment.project_name"))
        return loaded
    loaded = schema.load_state(saved, environ=env, require_external_secrets=False)
    again, again_payload = _probe_state_file(saved)
    if again != "ok" or again_payload != payload:
        return _blank_failure(saved, "state changed while loading")
    loaded["_state_path"] = str(saved)
    loaded["_revision"] = _digest(payload)
    loaded["_dirty"] = False
    loaded["_project_ready"] = bool(loaded["values"].get("deployment.project_name"))
    return loaded


def overview(state):
    rows = []
    for key, spec in schema.OPTIONS.items():
        section = schema.hub_section(key)
        titles = {item[0]: item for item in schema.HUB_SECTIONS}
        _sid, zh, en = titles.get(section, (section, section, section))
        secret = bool(spec.get("secret")) or section == "secrets"
        value = state["values"].get(key)
        rows.append({
            "key": key,
            "section": section,
            "section_zh": zh,
            "section_en": en,
            "description": spec.get("description") or key,
            "provenance": state["provenance"].get(key, "default"),
            "secret": secret,
            "value": "<redacted>" if secret else value,
        })
    return rows


def search(state, query):
    rows = overview(state)
    text = (query or "").strip()
    if not text:
        return rows
    needle = text.lower()
    expanded = ALIASES.get(text, ALIASES.get(needle, text)).lower()
    hits = []
    for row in rows:
        hay = " ".join([
            row["key"], row["description"], row["section"], row["section_zh"],
            row["section_en"], row["provenance"], str(row["value"]),
            SEARCH_HINTS.get(row["key"], ""),
        ]).lower()
        if needle in hay or expanded in hay or needle in row["key"].lower():
            hits.append(row)
    return hits


def quick_deploy(state):
    return {
        "confirmations": 1,
        "label": QUICK_ZH,
        "label_en": QUICK_EN,
        "values": state["values"],
        "applied": False,
    }


def _installer_is_bundle(path):
    try:
        head = Path(path).read_bytes()[:180]
    except OSError:
        return False
    return b"Generated by scripts/deploy_local/build.py" in head


def _drive_wizard(installer, env, stdout):
    """Run the interactive installer on a nested PTY and accept default menus."""
    pid, fd = pty.fork()
    if pid == 0:
        os.environ.clear()
        os.environ.update(env)
        os.execv("/bin/bash", ["bash", installer])
        os._exit(127)
    data = bytearray()
    answered = 0
    deadline = time.monotonic() + 300
    status = None
    try:
        while True:
            if time.monotonic() >= deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                return 124
            ready, _, _ = select.select([fd], [], [], 0.2)
            if ready:
                try:
                    chunk = os.read(fd, 8192)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    chunk = b""
                if chunk:
                    data.extend(chunk)
                    if stdout is not None:
                        stdout.write(chunk.decode("utf-8", "replace"))
                        stdout.flush()
                    text = data.decode("utf-8", "replace")
                    hint_at = max(text.rfind(hint) for hint in _WIZARD_HINTS)
                    if hint_at >= answered:
                        os.write(fd, b"\n")
                        answered = len(text)
                else:
                    waited, status = os.waitpid(pid, 0)
                    if waited:
                        break
            waited, status = os.waitpid(pid, os.WNOHANG)
            if waited:
                while True:
                    ready, _, _ = select.select([fd], [], [], 0)
                    if not ready:
                        break
                    try:
                        chunk = os.read(fd, 8192)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    data.extend(chunk)
                    if stdout is not None:
                        stdout.write(chunk.decode("utf-8", "replace"))
                        stdout.flush()
                break
        if status is None:
            _, status = os.waitpid(pid, 0)
        return os.waitstatus_to_exitcode(status)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def start_deploy(state, stdout=None):
    """Persist the edited state, then run the installer once and wait for it."""
    action = quick_deploy(state)
    if state.get("_load_error"):
        action["error"] = "state load failed: " + str(state["_load_error"])
        state["_deploy_error"] = 2
        return action
    if not _persist(state, force=True):
        action["error"] = state.get("_save_error") or "state save failed"
        state["_deploy_error"] = 2
        return action
    installer = os.environ.get("HUB_INSTALLER")
    if not installer:
        action["error"] = "HUB_INSTALLER is not set"
        state["_deploy_error"] = 2
        return action
    resolved = os.path.abspath(os.path.expanduser(installer))
    env = dict(os.environ)
    if state.get("_state_path"):
        env["MEGA2_DEPLOY_DIR"] = str(Path(state["_state_path"]).parent)
    lang = env.get("MEGA2_DEPLOY_LANG") or "zh"
    env["MEGA2_DEPLOY_LANG"] = lang if lang in ("zh", "en") else "zh"
    try:
        if _installer_is_bundle(resolved):
            returncode = _drive_wizard(resolved, env, stdout)
        else:
            completed = subprocess.run(
                ["bash", resolved, "--non-interactive", "--yes"], env=env, check=False,
            )
            returncode = completed.returncode
    except OSError as exc:
        action["error"] = str(exc)
        state["_deploy_error"] = 2
        return action
    action["returncode"] = returncode
    action["applied"] = returncode == 0
    if returncode != 0:
        action["error"] = "installer exited {0}".format(returncode)
        state["_deploy_error"] = returncode
    return action


def port_occupied(port, host="127.0.0.1"):
    host = host or "127.0.0.1"
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.bind((host, int(port)))
    except OSError as exc:
        return exc.errno == errno.EADDRINUSE
    finally:
        sock.close()
    return False


def _canonical_port_key(state, key):
    if key != "ssh.port":
        return key
    scope = (state.get("values") or {}).get("access.scope") or "local"
    return "ports.gateway_ssh" if scope == "external" else "ports.mega2_ssh"


def _active_binding(state, key):
    canon = _canonical_port_key(state, key)
    try:
        bindings = schema.resolve_port_bindings(state)
    except (schema.ConfigError, ValueError, OSError, TypeError):
        return None
    for item in bindings:
        if item.get("key") == canon and item.get("active"):
            return item
    for item in bindings:
        if item.get("key") == canon:
            return item
    return None


def _valid_port_key(key):
    if not isinstance(key, str) or key not in schema.OPTIONS:
        return False
    if key not in getattr(schema, "PORT_ROLE_KEYS", set()) and key != "ssh.port":
        return False
    return schema.OPTIONS[key].get("type") == "port"


def edit_port(state, key, port, occupied=None):
    occupied = port_occupied if occupied is None else occupied
    if not _valid_port_key(key):
        return {
            "saved": False, "conflict": False, "invalid": True,
            "port": port, "key": key, "message": "not a port option",
        }
    try:
        coerced = schema.coerce_value(key, port, schema=schema.OPTIONS)
    except (schema.ConfigError, ValueError, OverflowError, TypeError) as exc:
        return {
            "saved": False, "conflict": False, "invalid": True,
            "port": port, "key": key, "message": str(exc),
        }
    current = state["values"].get(key)
    canon = _canonical_port_key(state, key)
    current_canon = state["values"].get(canon)
    if current == coerced or current_canon == coerced:
        return {
            "saved": True, "conflict": False, "port": coerced, "key": key,
            "previous": current, "unchanged": True,
        }
    trial = {
        "values": dict(state["values"]),
        "value_states": dict(state.get("value_states") or {}),
        "provenance": dict(state.get("provenance") or {}),
    }
    try:
        trial, _report = schema.apply_port_updates(trial, {key: coerced}, provenance="tui")
        schema.validate_port_bindings(trial)
    except (schema.ConfigError, ValueError, OverflowError, TypeError) as exc:
        return {
            "saved": False, "conflict": True, "invalid": False,
            "port": coerced, "key": key, "message": str(exc), "previous": current,
        }
    binding = _active_binding(trial, key)
    host = "127.0.0.1"
    probe_port = coerced
    if binding:
        host = binding.get("bind_ip") or host
        probe_port = binding.get("host_port", coerced)
    try:
        if _accepts_host(occupied):
            conflict = bool(occupied(probe_port, host))
        else:
            conflict = bool(occupied(probe_port))
    except TypeError:
        conflict = bool(occupied(probe_port))
    except OverflowError as exc:
        return {
            "saved": False, "conflict": False, "invalid": True,
            "port": coerced, "key": key, "message": str(exc), "previous": current,
        }
    if conflict:
        return {
            "saved": False, "conflict": True, "port": coerced, "key": key,
            "previous": current, "message": "port is already in use on {0}".format(host),
        }
    before = state["values"].get(key)
    state["values"] = trial["values"]
    state["value_states"] = trial["value_states"]
    state["provenance"] = trial["provenance"]
    state["_dirty"] = True
    return {"saved": True, "conflict": False, "port": coerced, "key": key, "previous": before}


def _accepts_host(occupied):
    try:
        return occupied.__code__.co_argcount >= 2
    except AttributeError:
        return False


def render_port(result, *, columns, no_color, term, tty):
    if result.get("invalid"):
        label = "invalid {0}".format(result.get("key"))
    else:
        label = "{0} {1}".format(result["key"], result["port"])
    if result.get("conflict"):
        label = "conflict " + label
        if result.get("message"):
            label = label + " " + str(result["message"])
    elif result.get("message") and result.get("invalid"):
        label = label + " " + str(result["message"])
    return events.render_human(
        label, columns=columns, no_color=no_color, term=term, tty=tty, conflict=result.get("conflict", False),
    )


def confirm_secret(existing, entered):
    if entered is None or entered == "":
        return existing
    return entered


def _write_private(path, text):
    """Locked, unique, private temp file; complete write loop; atomic replace."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_fd = os.open(str(path.with_name(path.name + ".lock")), os.O_WRONLY | os.O_CREAT, 0o600)
    staged = None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        for _attempt in range(16):
            candidate = path.with_name(".{0}.{1}.tmp".format(path.name, os.urandom(8).hex()))
            try:
                fd = os.open(str(candidate), flags, 0o600)
            except FileExistsError:
                continue
            staged = candidate
            break
        else:
            raise OSError("cannot allocate a unique secret temp file")
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short secret write")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.chmod(staged, 0o600)
        os.replace(staged, path)
        staged = None
        os.chmod(path, 0o600)
    finally:
        if staged is not None:
            try:
                staged.unlink()
            except OSError:
                pass
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def read_secret_line(fd, pending=b""):
    """Read one secret only from a fresh protected terminal line."""
    if b"\n" in pending or not os.isatty(fd):
        return None, pending
    attr = termios.tcgetattr(fd)
    hidden = termios.tcgetattr(fd)
    hidden[3] = hidden[3] & ~termios.ECHO
    termios.tcsetattr(fd, termios.TCSADRAIN, hidden)
    try:
        chunks = []
        while True:
            piece = os.read(fd, 128)
            if not piece:
                break
            chunks.append(piece)
            if b"\n" in piece:
                break
        return b"".join(chunks).split(b"\n", 1)[0].decode("utf-8", "replace"), b""
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, attr)


def _canonical_secret_key(key):
    aliases = getattr(schema, "DEPRECATED_KEY_ALIASES", {})
    return aliases.get(key, key)


def _credential_targets():
    targets = {}
    for service, mapping in secrets_mgr.BINDINGS.items():
        for env_name, key in mapping.items():
            targets.setdefault(key, []).append((service, env_name))
    return targets


def supported_secret_key(key):
    canon = _canonical_secret_key(key)
    if canon == "secrets.push_token":
        return True
    return canon in _credential_targets()


def _secrets_root(state):
    return secrets_mgr.require_derived_secrets_dir(state["values"], fill=False, allow_empty=True)


def _generation_complete(root):
    path = Path(root) / secrets_mgr.GENERATION_FILE
    if not path.is_file() or path.is_symlink():
        return False
    try:
        doc = json.loads(secrets_mgr.read_private(path))
    except (OSError, ValueError, secrets_mgr.Refusal):
        return False
    return isinstance(doc, dict) and doc.get("complete") is True


def _snapshot_files(paths):
    saved = {}
    for path in paths:
        path = Path(path)
        if path.exists() or path.is_symlink():
            saved[path] = path.read_bytes()
        else:
            saved[path] = None
    return saved


def _restore_files(saved):
    for path, data in saved.items():
        if data is None:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        secrets_mgr.atomic_write(path, data)


def _rewrite_dsn(value, password):
    uri = urlsplit(value)
    user = unquote(uri.username or "")
    host = uri.hostname or ""
    if ":" in host and not host.startswith("["):
        host_text = "[" + host + "]"
    else:
        host_text = host
    auth = quote(user, safe="") + ":" + quote(password, safe="") + "@" + host_text
    if uri.port is not None:
        auth += ":" + str(uri.port)
    return urlunsplit((uri.scheme, auth, uri.path, uri.query, uri.fragment))


def _env_body(values):
    return "".join("{0}={1}\n".format(name, values[name]) for name in sorted(values))


def update_secret(state, key, entered):
    """Write one managed credential. Empty input keeps it and writes nothing."""
    if entered is None or entered == "":
        return "kept"
    if state.get("_load_error") or not state.get("_project_ready"):
        raise secrets_mgr.Refusal("STATE_LOAD_FAILED", "credential writes require a valid loaded project")
    canon = _canonical_secret_key(key)
    if not supported_secret_key(canon):
        raise ValueError("unsupported credential key")
    secrets_mgr.checked(entered)
    root = Path(_secrets_root(state))
    if not _generation_complete(root):
        raise secrets_mgr.Refusal(
            "GENERATION_REQUIRED",
            "run the installer before editing credentials",
        )
    with secrets_mgr._install_lock(root, create=False):
        if canon == "secrets.push_token":
            path = root / "push-token"
            if not path.is_file():
                raise secrets_mgr.Refusal("GENERATION_REQUIRED", "push token is not in the managed generation")
            snap = _snapshot_files([path])
            try:
                secrets_mgr.atomic_write(path, entered)
            except Exception:
                _restore_files(snap)
                raise
            return "updated"
        targets = _credential_targets().get(canon) or []
        paths = []
        for service, _env_name in targets:
            path = root / (service + ".env")
            if path.exists() or path.is_symlink():
                paths.append(path)
        if canon == "database.password":
            for service, env_name in _DSN_FILES:
                path = root / (service + ".env")
                if (path.exists() or path.is_symlink()) and path not in paths:
                    paths.append(path)
        if not paths:
            raise secrets_mgr.Refusal("GENERATION_REQUIRED", "credential file is not in the managed generation")
        snap = _snapshot_files(paths)
        try:
            for path in paths:
                values = dict(secrets_mgr.read_env(path))
                service = path.name[:-4]
                mapping = secrets_mgr.BINDINGS.get(service) or {}
                for env_name, bound in mapping.items():
                    if bound == canon and env_name in values:
                        values[env_name] = entered
                if canon == "database.password":
                    for env_name in list(values):
                        if env_name in secrets_mgr.DB_KEYS:
                            values[env_name] = _rewrite_dsn(values[env_name], entered)
                secrets_mgr.atomic_write(path, _env_body(values))
            secrets_mgr.saved_values(root)
        except Exception:
            _restore_files(snap)
            raise
    return "updated"


def render_screen(state, *, lang, columns, no_color, term, tty):
    lines = []
    for row in overview(state):
        title = row["section_zh"] if lang == "zh" else row["section_en"]
        shown = "<redacted>" if row["secret"] else row["value"]
        lines.append("[{0}] {1} source={2} value={3}".format(title, row["key"], row["provenance"], shown))
    action = quick_deploy(state)
    lines.append(CONTROLS_ZH if lang == "zh" else CONTROLS_EN)
    lines.append(action["label"] if lang == "zh" else action["label_en"])
    text = "\n".join(lines)
    return events.render_human(text, columns=columns, no_color=no_color, term=term, tty=tty)


def _persist(state, force=False):
    if not force and not state.get("_dirty"):
        return True
    if state.get("_load_error"):
        state["_save_error"] = "state load failed; refusing to save"
        return False
    path = Path(state["_state_path"]) if state.get("_state_path") else _state_path()
    if path is None:
        state["_save_error"] = "no state path"
        return False
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with schema.locked_saved_state(path):
            status, payload = _probe_state_file(path)
            current = _revision_of(status, payload)
            if current != state.get("_revision"):
                state["_save_error"] = "state changed by another writer"
                return False
            schema.save_state(state, path)
            status, payload = _probe_state_file(path)
            state["_revision"] = _revision_of(status, payload)
    except (schema.ConfigError, OSError, ValueError) as exc:
        state["_save_error"] = str(exc)
        return False
    state["_state_path"] = str(path)
    state["_dirty"] = False
    state.pop("_save_error", None)
    return True


def _columns():
    try:
        value = int(os.environ.get("COLUMNS", "80") or "80")
    except (TypeError, ValueError):
        return 80
    return value if value > 0 else 80


def _emit_search(stdout, state, query, *, columns, no_color, term, tty):
    hits = search(state, query)
    if not hits:
        stdout.write("none\n")
        return
    for hit in hits:
        shown = "<redacted>" if hit["secret"] else hit["value"]
        stdout.write(events.render_human(
            "{0} source={1} value={2}\n".format(hit["key"], hit["provenance"], shown),
            columns=columns, no_color=no_color, term=term, tty=tty,
        ))


def _handle_line(line, state, stdout, source, pending, *, lang, columns, no_color, term, tty):
    if line in ("quick", "确认"):
        action = quick_deploy(state)
        stdout.write((action["label"] if lang == "zh" else action["label_en"]) + "\n")
        result = start_deploy(state, stdout=stdout)
        if result.get("error"):
            stdout.write("deploy failed: {0}\n".format(result["error"]))
        return pending, False
    if line == "search" or line.startswith("search "):
        query = line.split(" ", 1)[1] if " " in line else ""
        _emit_search(stdout, state, query, columns=columns, no_color=no_color, term=term, tty=tty)
        return pending, False
    if line.startswith("port "):
        parts = line.split()
        if len(parts) != 3:
            stdout.write("invalid\n")
        else:
            _word, key, raw_port = parts
            result = edit_port(state, key, raw_port)
            stdout.write(render_port(result, columns=columns, no_color=no_color, term=term, tty=tty) + "\n")
        return pending, False
    if line == "secret" or line.startswith("secret "):
        parts = line.split()
        key = parts[1] if len(parts) > 1 else "database.password"
        if state.get("_load_error") or not state.get("_project_ready"):
            stdout.write("secret failed: state load failed\n")
            return pending, False
        if not supported_secret_key(key):
            stdout.write("secret failed: unsupported credential key\n")
            return pending, False
        fd = source.fileno()
        if not os.isatty(fd) or b"\n" in pending:
            stdout.write("secret requires a fresh terminal line\n")
            return pending, False
        attr = termios.tcgetattr(fd)
        hidden = termios.tcgetattr(fd)
        hidden[3] = hidden[3] & ~termios.ECHO
        termios.tcsetattr(fd, termios.TCSADRAIN, hidden)
        discarded = False
        entered = None
        try:
            os.set_blocking(fd, False)
            try:
                while True:
                    try:
                        if not os.read(fd, 4096):
                            break
                        discarded = True
                    except (BlockingIOError, InterruptedError):
                        break
            finally:
                os.set_blocking(fd, True)
            if not discarded:
                stdout.write("secret> ")
                stdout.flush()
                entered, pending = read_secret_line(fd, pending)
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, attr)
        if entered is None:
            stdout.write("secret requires a fresh terminal line\n")
        else:
            try:
                override = os.environ.get("HUB_SECRET_FILE")
                if override:
                    if entered == "":
                        outcome = "kept"
                    else:
                        _write_private(override, entered)
                        outcome = "updated"
                else:
                    outcome = update_secret(state, key, entered)
            except (OSError, ValueError, secrets_mgr.Refusal) as exc:
                stdout.write("secret failed: {0}\n".format(getattr(exc, "code", None) or str(exc) or "write failed"))
            else:
                stdout.write(outcome + "\n")
        return pending, False
    if line in ("quit", "q"):
        if not _persist(state):
            stdout.write("save failed: {0}\n".format(state.get("_save_error")))
        return pending, True
    stdout.write("unknown\n")
    return pending, False


def _echo_utf8(stdout, pending, piece):
    """Echo one complete character; hold an unfinished UTF-8 sequence."""
    pending.extend(piece)
    shown = []
    while pending:
        try:
            text = bytes(pending).decode("utf-8")
        except UnicodeDecodeError as exc:
            if exc.start:
                shown.append(bytes(pending[:exc.start]).decode("utf-8"))
                del pending[:exc.start]
                continue
            if exc.reason == "unexpected end of data":
                break
            shown.append("\ufffd")
            del pending[0]
            continue
        shown.append(text)
        pending.clear()
        break
    if shown:
        stdout.write("".join(shown))
        stdout.flush()


def _read_tty_line(fd, stdout, state, *, columns, no_color, term, tty_flag):
    buf = bytearray()
    pending = bytearray()
    shown_query = None
    while True:
        piece = os.read(fd, 1)
        if not piece:
            return None
        if piece == b"\x03":
            raise KeyboardInterrupt
        if piece in (b"\n", b"\r"):
            stdout.write("\n")
            stdout.flush()
            return buf.decode("utf-8", "replace").strip()
        if piece in (b"\x7f", b"\b"):
            pending.clear()
            if buf:
                text = buf.decode("utf-8", "replace")
                removed = text[-1]
                buf[:] = text[:-1].encode("utf-8")
                width = events.display_width(removed)
                stdout.write("\b \b" * max(width, 1))
                stdout.flush()
            continue
        buf.extend(piece)
        _echo_utf8(stdout, pending, piece)
        text = buf.decode("utf-8", "replace")
        if text.startswith("search "):
            query = text.split(" ", 1)[1]
            if query != shown_query:
                shown_query = query
                stdout.write("\n")
                _emit_search(stdout, state, query, columns=columns, no_color=no_color, term=term, tty=tty_flag)
                stdout.write("hub> " + text)
                stdout.flush()


def session(stdin, stdout, state=None, lang=None):
    state = _load_effective_state() if state is None else state
    lang = lang or os.environ.get("MEGA2_DEPLOY_LANG", "zh") or "zh"
    columns = _columns()
    no_color = bool(os.environ.get("NO_COLOR"))
    term = os.environ.get("TERM", "xterm")
    tty_flag = stdin.isatty()
    session_attr = None
    fd = None
    interrupted = False
    try:
        if tty_flag:
            fd = stdin.fileno()
            session_attr = termios.tcgetattr(fd)
            raw = termios.tcgetattr(fd)
            raw[3] = raw[3] & ~termios.ECHO
            raw[3] = raw[3] & ~termios.ICANON
            raw[6][termios.VMIN] = 1
            raw[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSADRAIN, raw)
        try:
            if state.get("_load_error"):
                stdout.write("state load failed: {0}\n".format(state["_load_error"]))
            stdout.write(render_screen(state, lang=lang, columns=columns, no_color=no_color, term=term, tty=tty_flag))
            stdout.write("\nhub> ")
            stdout.flush()
            pending = b""
            while True:
                if tty_flag:
                    try:
                        line = _read_tty_line(
                            fd, stdout, state, columns=columns, no_color=no_color, term=term, tty_flag=tty_flag,
                        )
                    except KeyboardInterrupt:
                        interrupted = True
                        break
                    if line is None:
                        break
                else:
                    if b"\n" not in pending:
                        try:
                            piece = os.read(stdin.fileno(), 1024)
                        except OSError:
                            piece = b""
                        if not piece:
                            break
                        pending += piece
                        continue
                    raw_line, pending = pending.split(b"\n", 1)
                    try:
                        line = raw_line.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        stdout.write("invalid\n")
                        stdout.write("hub> ")
                        stdout.flush()
                        continue
                pending, done = _handle_line(
                    line, state, stdout, stdin, pending,
                    lang=lang, columns=columns, no_color=no_color, term=term, tty=tty_flag,
                )
                if done:
                    break
                stdout.write("hub> ")
                stdout.flush()
            if state.get("_dirty"):
                stdout.write("unsaved edits were not written\n")
                state["_save_error"] = state.get("_save_error") or "unsaved edits"
        except KeyboardInterrupt:
            # Ctrl-C can arrive while the prompt is still flushing, or during
            # secret input, before the command reader is waiting.
            interrupted = True
            if state.get("_dirty"):
                stdout.write("unsaved edits were not written\n")
                state["_save_error"] = state.get("_save_error") or "unsaved edits"
        if interrupted:
            stdout.write("interrupted\n")
            try:
                stdout.flush()
            except KeyboardInterrupt:
                pass
    finally:
        if session_attr is not None and fd is not None:
            termios.tcsetattr(fd, termios.TCSANOW, session_attr)
    return state


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in ("hub", "-h", "--help"):
        sys.stderr.write("usage: tui_hub.py hub\n")
        return 2
    if argv and argv[0] in ("-h", "--help"):
        sys.stderr.write("usage: tui_hub.py hub\n")
        return 0
    try:
        state = session(sys.stdin, sys.stdout)
    except (termios.error, OSError):
        return 1
    if state.get("_load_error") or state.get("_save_error") or state.get("_deploy_error"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
