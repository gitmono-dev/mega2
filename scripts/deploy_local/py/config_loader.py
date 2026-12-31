"""External configuration input and generic overrides (DL-05).

`--config PATH` accepts a nested JSON object or a static-AST validated `MEGA2_*`
dotenv file (never sourced or executed). `--set KEY=VALUE` and `--unset KEY`
only accept non-secret keys; plaintext secrets are rejected before any state
write and must use the out-of-band channels added by later cards. Every reader
refuses symlinked or non-regular inputs (FIFO/device/directory) without blocking.
"""

from __future__ import annotations

import ast
import atexit
import errno
import fcntl
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import sys
import threading
import time

from deploy_local.py import options_schema as schema


MAX_CONFIG_BYTES = 1024 * 1024
MAX_JSON_DEPTH = 64
DEFAULT_STATE_FILENAME = "deploy-state.json"
DOTENV_NAME = re.compile(r"^(?:MEGA2_[A-Z0-9_]+|NO_COLOR)$")
ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)[ \t]*=[ \t]*(.*)$")
EXPORT_PREFIX = re.compile(r"^export[ \t]+")

_ALL_DECLARED_KEYS = frozenset(schema.OPTIONS) | frozenset(schema.DEPRECATED_KEY_ALIASES)
_VALID_NAMESPACES = frozenset(
    ".".join(parts[:idx])
    for key in _ALL_DECLARED_KEYS
    for parts in (key.split("."),)
    for idx in range(1, len(parts))
)
_UNSET = object()


def _read_text(path, environ=None):
    """Read one config file safely: no symlink (target or ancestor), regular file only, bounded."""
    if isinstance(path, bool) or not isinstance(path, (str, os.PathLike)):
        raise schema.ConfigError("INVALID_CONFIG", "Configuration path must be a non-empty string.")
    raw_path = os.fspath(path)
    if not isinstance(raw_path, str) or raw_path == "":
        raise schema.ConfigError("INVALID_CONFIG", "Configuration path must be a non-empty string.")
    target = schema._assert_no_symlink_path(raw_path, environ=environ)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise schema.ConfigError("UNSAFE_PATH", "Configuration path must not be a symlink.") from exc
        raise schema.ConfigError("CONFIG_READ_FAILED", "Configuration could not be read.") from exc
    fd_owned = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise schema.ConfigError("UNSAFE_PATH", "Configuration must be a regular file.")
        handle = os.fdopen(fd, "rb")
        fd_owned = True
    except BaseException:
        if not fd_owned:
            os.close(fd)
        raise
    try:
        with handle:
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except OSError as exc:
        raise schema.ConfigError("CONFIG_READ_FAILED", "Configuration could not be read.") from exc
    if len(raw) > MAX_CONFIG_BYTES:
        raise schema.ConfigError("CONFIG_TOO_LARGE", "Configuration exceeds the one MiB limit.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise schema.ConfigError("CONFIG_READ_FAILED", "Configuration must be valid UTF-8.") from exc


def _reject_json_constant(token):
    raise schema.ConfigError("INVALID_JSON", f"Non-standard JSON constant {token!r} is rejected.")


def _no_duplicate_object_pairs(pairs):
    mapping = {}
    for key, value in pairs:
        if key in mapping:
            raise schema.ConfigError("DUPLICATE_CONFIG_KEY", "Duplicate JSON keys are rejected.", key)
        mapping[key] = value
    return mapping


def _flatten_json(document, prefix=""):
    if not isinstance(document, dict):
        raise schema.ConfigError("INVALID_CONFIG", "JSON configuration must be an object.")
    result = {}
    for key, value in document.items():
        if not isinstance(key, str) or not key:
            raise schema.ConfigError("INVALID_CONFIG", "Configuration keys must be nonempty strings.")
        schema._reject_control(None, key)
        schema._validate_utf8_string(None, key)
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            canonical = schema.DEPRECATED_KEY_ALIASES.get(dotted, dotted)
            if canonical in schema.OPTIONS:
                raise schema.ConfigError("INVALID_VALUE", "Option value cannot be a JSON object.", dotted)
            if dotted not in _VALID_NAMESPACES:
                raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", dotted)
            if value:
                nested = _flatten_json(value, dotted)
                for sub_key, sub_val in nested.items():
                    if sub_key in result:
                        raise schema.ConfigError(
                            "DUPLICATE_CONFIG_KEY",
                            "Conflicting or duplicate configuration key.",
                            sub_key,
                        )
                    result[sub_key] = sub_val
        else:
            if dotted in result:
                raise schema.ConfigError(
                    "DUPLICATE_CONFIG_KEY",
                    "Conflicting or duplicate configuration key.",
                    dotted,
                )
            result[dotted] = value
    return result


def _validated(values, environ=None):
    result = {}
    for key, value in values.items():
        canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
        if canonical not in schema.OPTIONS:
            raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
        if canonical in result:
            raise schema.ConfigError("DUPLICATE_CONFIG_KEY", "Duplicate or aliased configuration key.", key)
        result[canonical] = schema.coerce_value(canonical, value, environ=environ)
    return result


def _check_json_depth(root, max_depth=MAX_JSON_DEPTH):
    stack = [(root, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            raise schema.ConfigError("INVALID_JSON", "Configuration is too deeply nested.")
        if isinstance(node, dict):
            for value in node.values():
                if isinstance(value, (dict, list)):
                    stack.append((value, depth + 1))
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    stack.append((item, depth + 1))


def parse_json_config(path, environ=None):
    """Decode a nested JSON configuration object and validate every key/type."""
    raw_text = _read_text(path, environ=environ)
    try:
        document = json.loads(
            raw_text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_no_duplicate_object_pairs,
        )
    except schema.ConfigError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise schema.ConfigError("INVALID_JSON", "Configuration is not valid JSON.") from exc
    _check_json_depth(document)
    try:
        schema._assert_json_utf8(document)
    except schema.ConfigError as exc:
        if exc.code == "INVALID_SAVED_STATE":
            raise schema.ConfigError(
                "INVALID_JSON",
                "Configuration contains invalid UTF-8 surrogate code points.",
                exc.key,
            ) from exc
        raise
    except RecursionError as exc:
        raise schema.ConfigError("INVALID_JSON", "Configuration is too deeply nested.") from exc
    if not isinstance(document, dict):
        raise schema.ConfigError("INVALID_CONFIG", "JSON configuration must be an object.")
    if set(document) == {"values"} and isinstance(document["values"], dict):
        document = document["values"]
    try:
        flattened = _flatten_json(document)
    except RecursionError as exc:
        raise schema.ConfigError("INVALID_JSON", "Configuration is too deeply nested.") from exc
    return _validated(flattened, environ=environ)


def _strip_comment(text):
    quote = None
    escaped = False
    output = []
    for index, char in enumerate(text):
        if quote is not None:
            output.append(char)
            if quote == '"' and char == "\\" and not escaped:
                escaped = True
                continue
            if char == quote and not escaped:
                quote = None
            escaped = False
            continue
        if char == "'" and (index == 0 or text[index - 1] in (" ", "\t", "=")):
            quote = "'"
            output.append(char)
        elif char == '"' and (index == 0 or text[index - 1] in (" ", "\t", "=")):
            quote = '"'
            output.append(char)
        elif char == "#" and (index == 0 or text[index - 1] in (" ", "\t")):
            break
        else:
            output.append(char)
    if quote is not None:
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv contains an unterminated quoted value.")
    return "".join(output).strip(" \t")


def _decode_single_quoted(raw):
    if len(raw) < 2 or raw.startswith("'''"):
        raise schema.ConfigError("UNSAFE_DOTENV", "Multiline triple-quoted dotenv values are forbidden.")
    for index in range(1, len(raw)):
        if raw[index] == "'":
            if index != len(raw) - 1:
                raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv line has unexpected trailing tokens after quote.")
            return raw[1:-1]
    raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv contains an unterminated single-quoted value.")


def _decode_double_quoted(raw):
    if len(raw) < 2 or raw.startswith('"""'):
        raise schema.ConfigError("UNSAFE_DOTENV", "Multiline triple-quoted dotenv values are forbidden.")
    decoded = []
    index = 1
    end_index = None
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            if index + 1 >= len(raw):
                raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv contains an unterminated escape.")
            nxt = raw[index + 1]
            if nxt not in ('"', "\\"):
                raise schema.ConfigError(
                    "UNSAFE_DOTENV",
                    "Only \\\" and \\\\ escapes are accepted in double-quoted dotenv values.",
                )
            decoded.append(nxt)
            index += 2
            continue
        if char == '"':
            end_index = index
            break
        decoded.append(char)
        index += 1
    if end_index is None:
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv contains an unterminated double-quoted value.")
    if end_index != len(raw) - 1:
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv line has unexpected trailing tokens after quote.")
    return "".join(decoded)


def _literal_assignment(name, raw):
    if any(char in raw for char in ("$", "`", "\x00")):
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv expansion and command substitution are forbidden.")
    if raw.startswith("'"):
        literal_val = _decode_single_quoted(raw)
    elif raw.startswith('"'):
        literal_val = _decode_double_quoted(raw)
    else:
        if any(char in raw for char in (";", "|", "&", "<", ">", "(", ")", "'", '"', "\\")):
            raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv shell operators, backslashes or stray quotes are forbidden.")
        literal_val = raw
    source = f"{name} = {literal_val!r}"
    try:
        tree = ast.parse(source, mode="exec")
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv value is not a static literal.") from exc
    allowed = (ast.Module, ast.Assign, ast.Name, ast.Load, ast.Store, ast.Constant)
    if any(not isinstance(node, allowed) for node in ast.walk(tree)):
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv contains a nonliteral expression.")
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.Assign):
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv must contain one assignment per line.")
    assignment = tree.body[0]
    if len(assignment.targets) != 1 or not isinstance(assignment.targets[0], ast.Name):
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv assignment target is invalid.")
    if assignment.targets[0].id != name or not isinstance(assignment.value, ast.Constant):
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv assignment is not a static literal.")
    value = assignment.value.value
    if not isinstance(value, str):
        raise schema.ConfigError("UNSAFE_DOTENV", "Dotenv literal type is not accepted.")
    return value


def parse_dotenv(path, environ=None):
    """Parse a literal `MEGA2_*` dotenv file with a static AST whitelist (never sourced)."""
    result = {}
    lines = re.split(r"\r\n|\n", _read_text(path, environ=environ))
    for line_number, original in enumerate(lines, 1):
        if any(
            (ord(ch) < 32 and ch != "\t")
            or ord(ch) == 127
            or (0x80 <= ord(ch) <= 0x9F)
            or ch in ("\u2028", "\u2029")
            for ch in original
        ):
            raise schema.ConfigError(
                "UNSAFE_DOTENV",
                f"Dotenv line {line_number} contains an unsafe control character or line separator.",
            )
        stripped = _strip_comment(original)
        if not stripped:
            continue
        stripped = EXPORT_PREFIX.sub("", stripped, count=1).lstrip(" \t")
        match = ASSIGNMENT.fullmatch(stripped)
        if not match:
            raise schema.ConfigError("UNSAFE_DOTENV", f"Dotenv line {line_number} is not one static assignment.")
        name, raw = match.groups()
        if not DOTENV_NAME.fullmatch(name):
            raise schema.ConfigError("UNKNOWN_OPTION", "Dotenv name is not a declared user alias.", name)
        if name in result:
            raise schema.ConfigError("DUPLICATE_DOTENV_KEY", "Duplicate dotenv assignments are rejected.", name)
        literal = _literal_assignment(name, raw.strip(" \t"))
        if name == "NO_COLOR":
            if literal == "":
                result[name] = False
            else:
                schema._reject_control("ui.no_color", literal)
                schema._validate_utf8_string("ui.no_color", literal)
                result[name] = True
        else:
            result[name] = literal
    canonical = {}
    for name, value in result.items():
        key = schema.LEGACY_ENV_ALIASES.get(name)
        if key is None:
            raise schema.ConfigError("UNKNOWN_OPTION", "Dotenv name is not declared.", name)
        canonical[key] = value
    return _validated(canonical, environ=environ)


def parse_config(path, environ=None):
    """Dispatch on the file suffix: `.json` uses the JSON parser, else the dotenv parser."""
    if isinstance(path, bool) or not isinstance(path, (str, os.PathLike)):
        raise schema.ConfigError("INVALID_CONFIG", "Configuration path must be a non-empty string.")
    raw_path = os.fspath(path)
    if not isinstance(raw_path, str) or raw_path == "":
        raise schema.ConfigError("INVALID_CONFIG", "Configuration path must be a non-empty string.")
    if Path(raw_path).suffix.lower() == ".json":
        return parse_json_config(raw_path, environ=environ)
    return parse_dotenv(raw_path, environ=environ)


def apply_mapping(state, values, provenance, environ=None):
    for key, value in values.items():
        canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
        schema.apply_value(state, canonical, value, provenance, environ=environ)


def apply_value(state, key, value, provenance, environ=None):
    schema.apply_value(state, schema.DEPRECATED_KEY_ALIASES.get(key, key), value, provenance, environ=environ)


def apply_set(state, assignment, environ=None):
    """Set a non-secret key to `explicit` from `KEY=VALUE`; reject secrets before any write."""
    if not isinstance(assignment, str) or "=" not in assignment:
        raise schema.ConfigError("INVALID_SET", "Expected KEY=VALUE.")
    key, value = assignment.split("=", 1)
    canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
    if canonical not in schema.OPTIONS:
        raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
    if schema.OPTIONS[canonical]["secret"]:
        raise schema.ConfigError(
            "SECRET_PLAINTEXT_FORBIDDEN",
            "Plaintext secret argv is rejected; use --secret-file, --secret-fd, a legacy environment alias, or the TTY secret prompt.",
            canonical,
        )
    schema.apply_value(state, canonical, value, "cli", environ=environ)


def apply_unset(state, key, environ=None, *, require_external_secrets=False):
    """Clear a manual override and reactivate the schema derivation rule."""
    canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
    schema.reset_value(state, canonical)
    return schema.derive_values(state, environ=environ, require_external_secrets=require_external_secrets)


def resolve_saved_state_path(environ=None, config_path=None, config_values=None, cli_ops=()):
    """Resolve `<effective deployment.deploy_dir>/deploy-state.json` from --set, env, --config, or default."""
    env = os.environ if environ is None else environ
    parsed_cfg = config_values
    if config_path is not None and parsed_cfg is None:
        parsed_cfg = parse_config(config_path, environ=env)
    candidate = None
    if parsed_cfg and "deployment.deploy_dir" in parsed_cfg:
        candidate = parsed_cfg["deployment.deploy_dir"]
    env_dir = env.get("MEGA2_DEPLOY_DIR", "")
    if env_dir != "":
        candidate = env_dir
    cli_dir = _UNSET
    for op, item in cli_ops:
        if op == "set" and isinstance(item, str) and "=" in item:
            key, val = item.split("=", 1)
            if schema.DEPRECATED_KEY_ALIASES.get(key, key) == "deployment.deploy_dir":
                cli_dir = val
        elif op == "cli_flag" and isinstance(item, tuple) and len(item) == 2:
            if schema.DEPRECATED_KEY_ALIASES.get(item[0], item[0]) == "deployment.deploy_dir":
                cli_dir = item[1]
    if cli_dir is not _UNSET:
        candidate = cli_dir
    elif candidate is None:
        candidate = schema.OPTIONS["deployment.deploy_dir"]["default"]
    resolved_dir = schema.coerce_value("deployment.deploy_dir", candidate, environ=env)
    return Path(resolved_dir) / DEFAULT_STATE_FILENAME


def saved_state_exists(path, environ=None, stat_fn=None):
    """Return True if saved state exists via lstat, False only on genuine absence, raising on EACCES/ELOOP."""
    expanded = Path(schema._expand_user_path(str(path), environ=environ))
    probe = os.lstat if stat_fn is None else stat_fn
    try:
        probe(expanded)
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise schema.ConfigError("UNSAFE_PATH", "Refusing to access state through a symlink loop.") from exc
        raise schema.ConfigError("CONFIG_READ_FAILED", "Saved state could not be accessed.") from exc


def unset_saved_values(path, keys, environ=None, saver=None, stat_fn=None):
    """Validate keys first and atomically remove persisted manual overrides from saved state."""
    canonical_keys = []
    for key in keys:
        canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
        if canonical not in schema.OPTIONS:
            raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
        if canonical not in canonical_keys:
            canonical_keys.append(canonical)
    if not canonical_keys:
        return False
    if not saved_state_exists(path, environ=environ, stat_fn=stat_fn):
        return False
    with schema.locked_saved_state(path, environ=environ):
        target = schema._assert_no_symlink_path(path, environ=environ)
        if not saved_state_exists(target, environ=environ, stat_fn=stat_fn):
            return False
        values = schema.read_saved_values(target, environ=environ)
        changed = False
        for canonical in canonical_keys:
            if canonical in values:
                values.pop(canonical, None)
                changed = True
        if not changed:
            return False
        state = schema._blank_state()
        apply_mapping(state, values, "saved", environ=environ)
        save_fn = schema.save_state if saver is None else saver
        save_fn(state, target, environ=environ)
        return True


def unset_saved_value(path, key, environ=None, saver=None, stat_fn=None):
    """Remove one persisted manual override from the saved state file."""
    unset_saved_values(path, (key,), environ=environ, saver=saver, stat_fn=stat_fn)


def load_state(
    saved_path=None,
    environ=None,
    config_path=None,
    config_values=None,
    cli_values=None,
    set_values=(),
    unset_values=(),
    cli_ops=(),
    tui_values=None,
    *,
    require_external_secrets=True,
):
    """Resolve `defaults < saved explicit < --config < env < CLI/--set/--unset/--secret-* < TUI`."""
    env = os.environ if environ is None else environ
    state = schema._blank_state()
    saved_values = {}
    if saved_path is not None:
        saved_values = schema.read_saved_values(saved_path, environ=env)
        apply_mapping(state, saved_values, "saved", environ=env)
    if config_path is not None:
        apply_mapping(state, parse_config(config_path, environ=env), "config", environ=env)
    if config_values:
        apply_mapping(state, _validated(config_values, environ=env), "config", environ=env)
    apply_mapping(state, schema.environment_values(env), "env", environ=env)
    if cli_values:
        apply_mapping(state, cli_values, "cli", environ=env)
    for assignment in set_values:
        apply_set(state, assignment, environ=env)
    for key in unset_values:
        canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
        schema.reset_value(state, canonical)
    for op, item in cli_ops:
        if op == "set":
            apply_set(state, item, environ=env)
        elif op == "unset":
            canonical = schema.DEPRECATED_KEY_ALIASES.get(item, item)
            schema.reset_value(state, canonical)
        elif op == "cli_flag":
            key, val = item
            canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            schema.apply_value(state, canonical, val, "cli", environ=env)
        elif op == "secret-file":
            key, _ = _secret_key(item)
            schema.apply_value(state, key, read_secret_file(item, environ=env), "secret-file", environ=env)
        elif op == "secret-fd":
            key, _ = _secret_key(item)
            schema.apply_value(state, key, read_secret_fd(item), "secret-fd", environ=env)
        else:
            raise schema.ConfigError("INVALID_SET", "Unknown CLI override operation.")
    if tui_values:
        apply_mapping(state, tui_values, "tui", environ=env)
    saved_project = saved_values.get("deployment.project_name")
    if saved_project and state["values"].get("deployment.project_name") != saved_project:
        is_external_switch = (
            saved_values.get("database.mode") == "external"
            or state["values"].get("database.mode") == "external"
        )
        topo_keys = ("database.mode", "database.external_prebuilt", "database.sslmode")
        if is_external_switch:
            topo_keys = ("deployment.mode", *topo_keys)
        for topo_key in topo_keys:
            if state["provenance"].get(topo_key) == "saved":
                schema.reset_value(state, topo_key)
    return schema.derive_values(state, environ=env, require_external_secrets=require_external_secrets)


def save_explicit_state(state, path, environ=None):
    schema.save_state(state, path, environ=environ)


# ---------------------------------------------------------------------------
# DL-35: `--secret-file` / `--secret-fd`, `--non-interactive` preflight,
# and `--yes` / `--confirm-wipe` safety guardrails.
# ---------------------------------------------------------------------------

MAX_SECRET_BYTES = 64 * 1024
MUTATING_DOCKER_VERBS = frozenset({
    "pull", "run", "create", "start", "stop", "restart", "rm", "down", "up",
    "build", "tag", "push", "exec", "compose", "kill", "pause", "unpause",
    "cp", "rename", "update", "commit", "import", "load", "save", "prune",
    "buildx", "swarm", "stack", "service", "secret", "config", "plugin",
})
_DOCKER_VALUE_GLOBAL_FLAGS = frozenset({
    "-H", "--host", "-c", "--context", "--config", "-l", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
})
_DOCKER_VALUE_LONG_PREFIXES = (
    "--host=", "--context=", "--config=", "--log-level=",
    "--tlscacert=", "--tlscert=", "--tlskey=",
)
_DOCKER_BOOL_LONG_FLAGS = frozenset({
    "--debug", "--tls", "--tlsverify", "--version", "--help",
})
_DOCKER_BOOL_LONG_PREFIXES = ("--debug=", "--tls=", "--tlsverify=")
_DOCKER_VALID_BOOLS = frozenset({
    "true", "false", "1", "0", "t", "f", "T", "F", "TRUE", "FALSE", "True", "False",
})
_DOCKER_SHORT_VALUE_CHARS = frozenset({"H", "c", "l"})
_DOCKER_SHORT_BOOL_CHARS = frozenset({"D", "v", "h"})
_DOCKER_READONLY_VERBS = frozenset({
    "version", "info", "ps", "images", "inspect", "logs",
    "stats", "top", "port", "diff", "history", "search", "events", "help",
})
_DOCKER_READONLY_GROUP_SUBVERBS = {
    "image": frozenset({"ls", "list", "inspect", "history"}),
    "container": frozenset({"ls", "list", "inspect", "logs", "top", "port", "stats", "diff"}),
    "volume": frozenset({"ls", "list", "inspect"}),
    "network": frozenset({"ls", "list", "inspect"}),
    "system": frozenset({"df", "info", "events"}),
    "context": frozenset({"ls", "list", "inspect", "show"}),
}


def _secret_key(spec):
    if not isinstance(spec, str) or "=" not in spec:
        raise schema.ConfigError("INVALID_SECRET_REFERENCE", "Expected key=path or key=fd.")
    raw_key, reference = spec.split("=", 1)
    key = schema.DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)
    if key not in schema.OPTIONS:
        raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", raw_key)
    if not schema.OPTIONS[key]["secret"]:
        raise schema.ConfigError("NOT_A_SECRET_OPTION", "Secret input requires a secret=True option.", key)
    if not reference:
        raise schema.ConfigError("INVALID_SECRET_REFERENCE", "The secret reference is empty.", key)
    return key, reference


def _decode_secret(data, key):
    if len(data) > MAX_SECRET_BYTES:
        raise schema.ConfigError("SECRET_TOO_LARGE", "Secret input exceeds 64 KiB.", key)
    if data.endswith(b"\n"):
        data = data[:-1]
        if data.endswith(b"\r"):
            data = data[:-1]
    try:
        value = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise schema.ConfigError("INVALID_SECRET_ENCODING", "Secret input must be UTF-8 on one line.", key) from exc
    if not value or any(
        ord(ch) < 32 or ord(ch) == 127 or (0x80 <= ord(ch) <= 0x9F) or ch in ("\u2028", "\u2029")
        for ch in value
    ):
        raise schema.ConfigError("INVALID_SECRET_ENCODING", "Secret input must be nonempty UTF-8 on one line.", key)
    return schema.coerce_value(key, value)


def _check_regular_file(info, key):
    if not stat.S_ISREG(info.st_mode):
        raise schema.ConfigError("INVALID_SECRET_FILE", "Secret input must be a regular file.", key)
    uid_fn = getattr(os, "geteuid", getattr(os, "getuid", None))
    if uid_fn is not None and info.st_uid != uid_fn():
        raise schema.ConfigError("INSECURE_SECRET_FILE", "Secret input must be owned by the current user.", key)
    if stat.S_IMODE(info.st_mode) & 0o7077:
        raise schema.ConfigError("INSECURE_SECRET_FILE", "Secret input must not grant group or other permissions.", key)


def read_secret_file(spec, environ=None):
    """Read one `secret=True` option from a current-user-owned `0600` regular file."""
    key, reference = _secret_key(spec)
    target = schema._assert_no_symlink_path(reference, environ=environ)
    flags = os.O_RDONLY
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise schema.ConfigError("UNSAFE_PATH", "Refusing symlinked secret file.", key) from exc
        raise schema.ConfigError("SECRET_FILE_OPEN_FAILED", "Secret file could not be opened safely.", key) from exc
    try:
        info = os.fstat(fd)
        _check_regular_file(info, key)
        if info.st_size > MAX_SECRET_BYTES:
            raise schema.ConfigError("SECRET_TOO_LARGE", "Secret input exceeds 64 KiB.", key)
        chunks = []
        remaining = MAX_SECRET_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(16384, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return _decode_secret(b"".join(chunks), key)
    finally:
        os.close(fd)


def _env_truthy(value):
    return isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on")


def _parse_secret_fd_number(reference, key):
    if not isinstance(reference, str) or not re.fullmatch(r"0|[1-9][0-9]{0,9}", reference):
        raise schema.ConfigError("INVALID_SECRET_FD", "Secret fd must be a non-negative base-10 descriptor.", key)
    source_fd = int(reference, 10)
    if source_fd in (1, 2) or source_fd > 0x7FFFFFFF:
        raise schema.ConfigError("INVALID_SECRET_FD", "Secret fd must be an allowed open descriptor.", key)
    return source_fd


def prevalidate_cli_ops(cli_ops, environ=None, non_interactive=False):
    """Validate independent CLI overrides, `--mode`, and env values in memory before any disk probe or open."""
    env = os.environ if environ is None else environ
    for op, item in cli_ops:
        if op == "cli_flag":
            key, val = item
            canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
            if canonical not in schema.OPTIONS:
                raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
            coerced = schema.coerce_value(canonical, val, environ=env)
            if non_interactive and canonical == "deployment.mode":
                validate_non_interactive_mode(coerced)
        elif op == "set":
            if "=" not in item:
                raise schema.ConfigError("INVALID_SET", "--set requires KEY=VALUE.")
            raw_key, raw_val = item.split("=", 1)
            canonical = schema.DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)
            if canonical not in schema.OPTIONS:
                raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", raw_key)
            if schema.OPTIONS[canonical]["secret"]:
                raise schema.ConfigError(
                    "SECRET_PLAINTEXT_FORBIDDEN",
                    "Secrets cannot be passed with --set or config files; use --secret-file, --secret-fd, an environment alias, or TTY prompt.",
                    raw_key,
                )
            coerced = schema.coerce_value(canonical, raw_val, environ=env)
            if non_interactive and canonical == "deployment.mode":
                validate_non_interactive_mode(coerced)
        elif op == "unset":
            canonical = schema.DEPRECATED_KEY_ALIASES.get(item, item)
            if canonical not in schema.OPTIONS:
                raise schema.ConfigError("UNKNOWN_OPTION", "The option is not declared.", item)
        elif op == "secret-file":
            key, reference = _secret_key(item)
            schema._reject_control(key, reference)
            schema._validate_utf8_string(key, reference)
            if reference == "~" or reference.startswith("~/"):
                expanded = schema._expand_user_path(reference, environ=env)
                schema._reject_control(key, expanded)
                schema._validate_utf8_string(key, expanded)
        elif op == "secret-fd":
            key, reference = _secret_key(item)
            _parse_secret_fd_number(reference, key)
        else:
            raise schema.ConfigError("INVALID_SET", "Unknown CLI override operation.")
    for env_key, env_val in schema.environment_values(env).items():
        schema.coerce_value(env_key, env_val, environ=env)


class _DarwinUnlimitedSelectSelector:
    """Single-fd read selector using macOS select$DARWIN_EXTSN for fd >= FD_SETSIZE (1024)."""

    def __init__(self):
        import ctypes

        class _Timeval(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int32)]

        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        fn = getattr(lib, "select$DARWIN_EXTSN")
        fn.argtypes = [
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_Timeval),
        ]
        fn.restype = ctypes.c_int
        self._ctypes = ctypes
        self._timeval = _Timeval
        self._select_fn = fn
        self._fd = None

    def register(self, fd, events):
        if events != selectors.EVENT_READ or not isinstance(fd, int) or fd < 0:
            raise ValueError("Unsupported descriptor or event mask.")
        self._fd = fd

    def select(self, timeout=None):
        fd = self._fd
        if fd is None:
            return []
        ctypes = self._ctypes
        nwords = (fd // 32) + 1
        word = fd // 32
        bit = 1 << (fd % 32)
        buf = (ctypes.c_uint32 * nwords)()
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        while True:
            if deadline is None:
                tv_ptr = None
            else:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return []
                sec = int(rem)
                usec = int((rem - sec) * 1_000_000)
                if sec == 0 and usec == 0:
                    usec = 1
                tv = self._timeval(sec, usec)
                tv_ptr = ctypes.byref(tv)
            buf[word] = bit
            rc = self._select_fn(fd + 1, ctypes.byref(buf), None, None, tv_ptr)
            if rc < 0:
                err = ctypes.get_errno()
                if err == errno.EINTR:
                    continue
                raise OSError(err, os.strerror(err))
            if rc > 0 and (buf[word] & bit):
                return [(fd, selectors.EVENT_READ)]
            return []

    def close(self):
        self._fd = None


def _open_pipe_selector(fd):
    # macOS kqueue/poll do not report EOF on named FIFOs after the writer closes;
    # SelectSelector (< 1024) and select$DARWIN_EXTSN (>= 1024) report EOF reliably.
    if sys.platform == "darwin":
        if fd < 1024:
            return selectors.SelectSelector()
        return _DarwinUnlimitedSelectSelector()
    return selectors.DefaultSelector()


def read_secret_fd(spec, timeout=5.0):
    """Read one `secret=True` option from an already-open regular file or pipe fd."""
    key, reference = _secret_key(spec)
    source_fd = _parse_secret_fd_number(reference, key)
    try:
        if hasattr(fcntl, "F_DUPFD_CLOEXEC"):
            fd = fcntl.fcntl(source_fd, fcntl.F_DUPFD_CLOEXEC, 0)
        else:
            fd = os.dup(source_fd)
            os.set_inheritable(fd, False)
    except (OSError, OverflowError, ValueError) as exc:
        raise schema.ConfigError("INVALID_SECRET_FD", "Secret fd must be a valid open descriptor.", key) from exc
    try:
        fd_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        if (fd_flags & os.O_ACCMODE) == os.O_WRONLY:
            raise schema.ConfigError("INVALID_SECRET_FD", "Secret fd must be open for reading.", key)
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode):
            _check_regular_file(info, key)
            if info.st_size > MAX_SECRET_BYTES:
                raise schema.ConfigError("SECRET_TOO_LARGE", "Secret input exceeds 64 KiB.", key)
            chunks = []
            total = 0
            while total <= MAX_SECRET_BYTES:
                chunk = os.read(fd, min(16384, MAX_SECRET_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            return _decode_secret(b"".join(chunks), key)
        if not stat.S_ISFIFO(info.st_mode):
            raise schema.ConfigError("INVALID_SECRET_FD", "Secret fd must be a regular file or pipe.", key)
        chunks = []
        total = 0
        deadline = time.monotonic() + timeout
        selector = _open_pipe_selector(fd)
        try:
            selector.register(fd, selectors.EVENT_READ)
            while total <= MAX_SECRET_BYTES:
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    raise schema.ConfigError("SECRET_FD_TIMEOUT", "Timed out while reading secret fd.", key)
                try:
                    events = selector.select(remaining_time)
                except OSError as exc:
                    raise schema.ConfigError("SECRET_FD_READ_FAILED", "Secret fd could not be polled.", key) from exc
                if not events:
                    raise schema.ConfigError("SECRET_FD_TIMEOUT", "Timed out while reading secret fd.", key)
                try:
                    chunk = os.read(fd, min(16384, MAX_SECRET_BYTES + 1 - total))
                except BlockingIOError:
                    continue
                except OSError as exc:
                    if exc.errno in (errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN)):
                        continue
                    raise schema.ConfigError("SECRET_FD_READ_FAILED", "Secret fd could not be read.", key) from exc
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
        finally:
            selector.close()
        return _decode_secret(b"".join(chunks), key)
    finally:
        os.close(fd)


def apply_secret_inputs(state, file_specs=(), fd_specs=(), environ=None, *, require_external_secrets=False):
    """Apply out-of-band secret inputs with `secret-file` / `secret-fd` provenance."""
    for spec in file_specs:
        key, _ = _secret_key(spec)
        value = read_secret_file(spec, environ=environ)
        schema.apply_value(state, key, value, "secret-file", environ=environ)
    for spec in fd_specs:
        key, _ = _secret_key(spec)
        value = read_secret_fd(spec)
        schema.apply_value(state, key, value, "secret-fd", environ=environ)
    return schema.derive_values(state, environ=environ, require_external_secrets=require_external_secrets)


def run_non_interactive(preflight, operation, tty_available=False):
    """Run preflight once, never open a terminal, and stop before operation on error."""
    preflight()
    return operation()


def validate_non_interactive_mode(mode):
    """Validate the deployment mode before state-dir or container side effects."""
    if mode not in ("storage-only", "megaui"):
        raise schema.ConfigError(
            "INVALID_VALUE",
            "Noninteractive mode must be storage-only or megaui.",
            "deployment.mode",
        )


def validate_wipe_request(existing_volumes, confirm_wipe, yes=False):
    """Require explicit `--confirm-wipe` for existing-volume deletion; `--yes` never suffices."""
    if existing_volumes and not confirm_wipe:
        raise schema.ConfigError(
            "WIPE_CONFIRMATION_REQUIRED",
            "Existing-volume wipe requires --confirm-wipe; --yes is not a substitute.",
        )


def _forbid_docker_mutation():
    raise schema.ConfigError(
        "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN",
        "Dry-run forbids image and container mutations.",
    )


def guard_docker_command(argv, *, dry_run=False):
    """Fail closed via a strict read-only allowlist when dry-run is active."""
    parts = [str(part) for part in (argv or ())]
    if not dry_run:
        return parts
    idx = 1
    saw_help_or_version = False
    while idx < len(parts):
        tok = parts[idx]
        if tok in _DOCKER_VALUE_GLOBAL_FLAGS:
            if idx + 1 >= len(parts):
                _forbid_docker_mutation()
            idx += 2
            continue
        if tok.startswith(_DOCKER_VALUE_LONG_PREFIXES):
            _, val = tok.split("=", 1)
            if not val:
                _forbid_docker_mutation()
            idx += 1
            continue
        if tok.startswith(_DOCKER_BOOL_LONG_PREFIXES):
            _, val = tok.split("=", 1)
            if val not in _DOCKER_VALID_BOOLS:
                _forbid_docker_mutation()
            idx += 1
            continue
        if tok in _DOCKER_BOOL_LONG_FLAGS:
            if tok in ("--version", "--help"):
                saw_help_or_version = True
            idx += 1
            continue
        if tok.startswith("--"):
            _forbid_docker_mutation()
        if tok.startswith("-") and len(tok) > 1:
            short = tok[1:]
            j = 0
            consumed_next = False
            while j < len(short):
                ch = short[j]
                if ch in _DOCKER_SHORT_BOOL_CHARS:
                    if ch in ("v", "h"):
                        saw_help_or_version = True
                    j += 1
                elif ch in _DOCKER_SHORT_VALUE_CHARS:
                    if j + 1 >= len(short):
                        if idx + 1 >= len(parts):
                            _forbid_docker_mutation()
                        consumed_next = True
                    break
                else:
                    _forbid_docker_mutation()
            idx += 2 if consumed_next else 1
            continue
        if tok in _DOCKER_READONLY_VERBS:
            return parts
        if tok in _DOCKER_READONLY_GROUP_SUBVERBS:
            if idx + 1 >= len(parts):
                _forbid_docker_mutation()
            sub = parts[idx + 1]
            if sub in _DOCKER_READONLY_GROUP_SUBVERBS[tok]:
                return parts
            if sub in ("--help", "-h") and idx + 1 == len(parts) - 1:
                return parts
            _forbid_docker_mutation()
        _forbid_docker_mutation()
    if not saw_help_or_version:
        _forbid_docker_mutation()
    return parts


def _classify_wipe_failure(decoded_output, verification=False):
    prefix = "Managed wipe verification failed" if verification else "Managed wipe command failed"
    lowered = (decoded_output or "").lower()
    if "permission denied" in lowered:
        return f"{prefix}: permission denied."
    if "cannot connect to the docker daemon" in lowered or "is the docker daemon running" in lowered:
        return f"{prefix}: Docker daemon unavailable."
    if "executable file not found" in lowered or "command not found" in lowered:
        return f"{prefix}: Docker CLI unavailable."
    return f"{prefix}."


def wipe_managed(
    existing_volumes,
    confirm_wipe,
    yes=False,
    project=None,
    runner=None,
    environ=None,
    dry_run=None,
    config_values=None,
    cli_ops=(),
    state_stat=None,
):
    """Confirmed wipe: Compose `down -v` for the resolved project only; host bind data is untouched."""
    validate_wipe_request(existing_volumes, confirm_wipe, yes=yes)
    if not existing_volumes:
        return []
    if dry_run is True:
        guard_docker_command(["docker", "compose", "-p", str(project or "mega2"), "down", "-v"], dry_run=True)
    env = os.environ if environ is None else environ
    if project is None or dry_run is None:
        saved_path = resolve_saved_state_path(environ=env, config_values=config_values, cli_ops=cli_ops)
        effective_saved = (
            saved_path if saved_state_exists(saved_path, environ=env, stat_fn=state_stat) else None
        )
        state = load_state(
            saved_path=effective_saved,
            environ=env,
            config_values=config_values,
            cli_ops=cli_ops,
            require_external_secrets=False,
        )
        if dry_run is None:
            dry_run = bool(state["values"]["deployment.dry_run"]) or _env_truthy(env.get("DL45_DRY_RUN"))
        if dry_run:
            guard_docker_command(
                ["docker", "compose", "-p", str(project or state["values"]["deployment.project_name"]), "down", "-v"],
                dry_run=True,
            )
        if project is None:
            if state["provenance"]["deployment.project_name"] == "default":
                raise schema.ConfigError(
                    "WIPE_PROJECT_REQUIRED",
                    "Wipe requires an explicit deployment.project_name (via --set, --config, or saved deploy-state.json) until logical project unification (DL-06) lands; schema default 'mega2' does not match the Compose project names.",
                    "deployment.project_name",
                )
            project = state["values"]["deployment.project_name"]
    command = guard_docker_command(["docker", "compose", "-p", str(project), "down", "-v"], dry_run=dry_run)
    if runner is None:
        import subprocess

        secret_env_keys = {
            alias
            for spec in schema.OPTIONS.values()
            if spec["secret"]
            for alias in spec.get("aliases", ())
        } | {
            spec["env"]
            for spec in schema.OPTIONS.values()
            if spec["secret"] and spec.get("env")
        }
        wipe_env = {k: v for k, v in env.items() if k not in secret_env_keys}
        wipe_env["COMPOSE_DISABLE_ENV_FILE"] = "1"
        try:
            proc = subprocess.run(command, env=wipe_env, stdin=subprocess.DEVNULL, capture_output=True)
        except OSError as exc:
            raise schema.ConfigError("WIPE_FAILED", "Managed wipe command could not be started.") from exc
        out_txt = (proc.stdout or b"").decode("utf-8", errors="replace")
        err_txt = (proc.stderr or b"").decode("utf-8", errors="replace")
        combined = f"{out_txt}\n{err_txt}".lower()
        if proc.returncode != 0:
            raise schema.ConfigError("WIPE_FAILED", _classify_wipe_failure(f"{err_txt}\n{out_txt}", verification=False))
        if "still in use" in combined:
            raise schema.ConfigError(
                "WIPE_INCOMPLETE",
                "Managed wipe left project resources still in use.",
                "deployment.project_name",
            )
        if "no resource found to remove" in combined:
            raise schema.ConfigError(
                "WIPE_PROJECT_NOT_FOUND",
                "No managed Compose resources were found for the specified project.",
                "deployment.project_name",
            )
        label_filter = f"label=com.docker.compose.project={project}"
        for check_cmd in (
            ["docker", "ps", "-aq", "--filter", label_filter],
            ["docker", "volume", "ls", "-q", "--filter", label_filter],
        ):
            try:
                chk = subprocess.run(check_cmd, env=wipe_env, stdin=subprocess.DEVNULL, capture_output=True)
            except OSError as exc:
                raise schema.ConfigError("WIPE_FAILED", "Managed wipe verification command could not be started.") from exc
            chk_out = (chk.stdout or b"").decode("utf-8", errors="replace")
            chk_err = (chk.stderr or b"").decode("utf-8", errors="replace")
            if chk.returncode != 0:
                raise schema.ConfigError("WIPE_FAILED", _classify_wipe_failure(f"{chk_err}\n{chk_out}", verification=True))
            if chk_out.strip():
                raise schema.ConfigError(
                    "WIPE_INCOMPLETE",
                    "Managed wipe completed with remaining project containers or named volumes.",
                    "deployment.project_name",
                )
    else:
        runner(command)
    return command


# ---------------------------------------------------------------------------
# DL-45: `--dry-run` renders only into a private `0700` mktemp preview and
# clears it via context exit / signal trap without touching real state.
# ---------------------------------------------------------------------------


_ACTIVE_PREVIEWS = set()
_ATEXIT_REGISTERED = False


def _cleanup_active_previews():
    for preview in list(_ACTIVE_PREVIEWS):
        preview.cleanup()


def _ensure_preview_atexit():
    global _ATEXIT_REGISTERED
    if not _ATEXIT_REGISTERED:
        atexit.register(_cleanup_active_previews)
        _ATEXIT_REGISTERED = True


def _path_inside_or_same(resolved_parent, protected_root):
    """Return True if resolved_parent equals or resides inside protected_root."""
    try:
        dep_p = Path(os.path.abspath(os.fspath(protected_root))).resolve()
    except OSError:
        return True
    if resolved_parent == dep_p or dep_p in resolved_parent.parents:
        return True
    try:
        if dep_p.exists():
            for cand in (resolved_parent, *resolved_parent.parents):
                if os.path.samefile(cand, dep_p):
                    return True
    except OSError:
        return True
    return False


class DryRunPreview:
    """Private current-user `0700` preview root cleaned up on exit/interrupt."""

    def __init__(self, parent, real_state_dir=None, extra_protected_dirs=(), existing_dir=None):
        self._owns_dir = existing_dir is None
        self._prev_sigterm = None
        self.path = None
        if isinstance(parent, bool) or not isinstance(parent, (str, os.PathLike)):
            raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The private preview parent must be a directory path.")
        raw_parent = os.fspath(parent)
        if not isinstance(raw_parent, str) or raw_parent == "":
            raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The private preview parent must be a non-empty path.")
        schema._reject_control("TMPDIR", raw_parent)
        schema._validate_utf8_string("TMPDIR", raw_parent)
        try:
            resolved_parent = Path(raw_parent).resolve(strict=True)
        except OSError as exc:
            raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The private preview parent must already exist.") from exc
        if not resolved_parent.is_dir():
            raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The private preview parent must be a directory.")
        try:
            pstat = os.lstat(resolved_parent)
        except OSError as exc:
            raise schema.ConfigError("PREVIEW_PARENT_MISSING", "The private preview parent could not be inspected.") from exc
        uid_fn = getattr(os, "geteuid", getattr(os, "getuid", None))
        euid = uid_fn() if uid_fn is not None else None
        if euid is not None and pstat.st_uid not in (euid, 0):
            raise schema.ConfigError("INSECURE_PREVIEW", "The preview parent directory owner is invalid.")
        p_mode = stat.S_IMODE(pstat.st_mode)
        if (p_mode & 0o022) != 0 and (p_mode & 0o1000) == 0:
            raise schema.ConfigError("INSECURE_PREVIEW", "The preview parent directory is group or world writable without sticky bit.")
        self._parent = resolved_parent
        self.real_state_dir = Path(real_state_dir).resolve() if real_state_dir is not None else None
        protected_roots = []
        if real_state_dir is not None:
            protected_roots.append(real_state_dir)
        for extra in extra_protected_dirs or ():
            if extra is not None:
                protected_roots.append(extra)
        for prot in protected_roots:
            if _path_inside_or_same(resolved_parent, prot):
                raise schema.ConfigError("INSECURE_PREVIEW", "Preview parent cannot reside inside the real deployment directory.")

        if existing_dir is not None:
            raw_existing = os.fspath(existing_dir)
            if not isinstance(raw_existing, str) or raw_existing == "":
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory is invalid.")
            schema._reject_control("DL45_PREVIEW_DIR", raw_existing)
            schema._validate_utf8_string("DL45_PREVIEW_DIR", raw_existing)
            existing_path = Path(raw_existing)
            try:
                info = os.lstat(existing_path)
            except OSError as exc:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory could not be inspected.") from exc
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory type is invalid.")
            if euid is not None and info.st_uid != euid:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory owner is invalid.")
            if stat.S_IMODE(info.st_mode) != 0o700:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory mode is invalid.")
            resolved_existing = existing_path.resolve(strict=True)
            if resolved_existing.parent != self._parent or not resolved_existing.name.startswith("mega2-preview."):
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory hierarchy is invalid.")
            self.path = resolved_existing
            return

        _ensure_preview_atexit()
        is_main = threading.current_thread() is threading.main_thread()
        self._prev_sigint = None
        self._prev_sigterm = None
        if is_main:
            old_int = signal.getsignal(signal.SIGINT)
            old_term = signal.getsignal(signal.SIGTERM)
            self._prev_sigint = old_int
            self._prev_sigterm = old_term
            pending = []

            def _defer(signum, frame):
                pending.append(signum)

            def _on_sigterm(signum, frame):
                _cleanup_active_previews()
                signal.signal(signal.SIGTERM, signal.SIG_DFL if old_term in (None, signal.SIG_IGN) else old_term)
                if callable(old_term):
                    old_term(signum, frame)
                else:
                    os.kill(os.getpid(), signal.SIGTERM)

            def _on_sigint(signum, frame):
                _cleanup_active_previews()
                if old_int == signal.SIG_IGN:
                    return
                if callable(old_int):
                    signal.signal(signal.SIGINT, old_int)
                    old_int(signum, frame)
                else:
                    signal.signal(signal.SIGINT, signal.SIG_DFL)
                    os.kill(os.getpid(), signal.SIGINT)

            signal.signal(signal.SIGINT, _defer)
            signal.signal(signal.SIGTERM, _defer)
            try:
                import tempfile

                self.path = Path(tempfile.mkdtemp(prefix="mega2-preview.", dir=self._parent))
                _ACTIVE_PREVIEWS.add(self)
            finally:
                signal.signal(signal.SIGTERM, _on_sigterm if self.path is not None else old_term)
                signal.signal(signal.SIGINT, _on_sigint if (self.path is not None and old_int != signal.SIG_IGN) else old_int)
            if signal.SIGTERM in pending:
                if self.path is not None:
                    _on_sigterm(signal.SIGTERM, None)
                elif callable(old_term):
                    old_term(signal.SIGTERM, None)
                else:
                    os.kill(os.getpid(), signal.SIGTERM)
            elif signal.SIGINT in pending:
                if self.path is not None:
                    _on_sigint(signal.SIGINT, None)
                else:
                    self.cleanup()
                    if callable(old_int) and old_int is not signal.default_int_handler:
                        old_int(signal.SIGINT, None)
                    raise KeyboardInterrupt()
        else:
            import tempfile

            self.path = Path(tempfile.mkdtemp(prefix="mega2-preview.", dir=self._parent))
            _ACTIVE_PREVIEWS.add(self)
        try:
            os.chmod(self.path, 0o700)
            info = os.lstat(self.path)
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory type is invalid.")
            if euid is not None and info.st_uid != euid:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory owner is invalid.")
            if stat.S_IMODE(info.st_mode) != 0o700:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview directory mode is invalid.")
        except BaseException:
            self.cleanup()
            raise

    def write_config(self, state):
        payload = schema.json_bytes(schema.state_document(state, redact=True))
        target = self.path / "config.json"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        is_main = threading.current_thread() is threading.main_thread()
        pending = []
        old_int = old_term = None
        if is_main:
            old_int = signal.getsignal(signal.SIGINT)
            old_term = signal.getsignal(signal.SIGTERM)

            def _defer_sig(signum, frame):
                pending.append(signum)

            if old_int != signal.SIG_IGN:
                signal.signal(signal.SIGINT, _defer_sig)
            if old_term != signal.SIG_IGN:
                signal.signal(signal.SIGTERM, _defer_sig)
        fd = -1
        try:
            fd = os.open(target, flags, 0o600)
            os.fchmod(fd, 0o600)
            finfo = os.fstat(fd)
            uid_fn = getattr(os, "geteuid", getattr(os, "getuid", None))
            euid = uid_fn() if uid_fn is not None else None
            if not stat.S_ISREG(finfo.st_mode) or stat.S_IMODE(finfo.st_mode) != 0o600:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview file mode is invalid.")
            if euid is not None and finfo.st_uid != euid:
                raise schema.ConfigError("INSECURE_PREVIEW", "The preview file owner is invalid.")
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            try:
                if fd >= 0:
                    try:
                        os.close(fd)
                    finally:
                        fd = -1
            finally:
                if is_main:
                    if old_term != signal.SIG_IGN:
                        signal.signal(signal.SIGTERM, old_term)
                    if old_int != signal.SIG_IGN:
                        signal.signal(signal.SIGINT, old_int)
                    if pending:
                        if signal.SIGTERM in pending:
                            if callable(old_term):
                                old_term(signal.SIGTERM, None)
                            else:
                                os.kill(os.getpid(), signal.SIGTERM)
                        elif signal.SIGINT in pending:
                            if callable(old_int):
                                old_int(signal.SIGINT, None)
                            else:
                                os.kill(os.getpid(), signal.SIGINT)
        return payload

    def cleanup(self):
        if not getattr(self, "_owns_dir", True):
            _ACTIVE_PREVIEWS.discard(self)
            return
        is_main = threading.current_thread() is threading.main_thread()
        old_int = old_term = None
        if is_main:
            old_int = signal.signal(signal.SIGINT, signal.SIG_IGN)
            old_term = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        prev_int = prev_term = None
        try:
            prev_int = getattr(self, "_prev_sigint", None)
            self._prev_sigint = None
            prev_term = getattr(self, "_prev_sigterm", None)
            self._prev_sigterm = None
            path = getattr(self, "path", None)
            if path is not None and path.name.startswith("mega2-preview.") and path.parent == self._parent and not path.is_symlink():
                import shutil

                shutil.rmtree(path, ignore_errors=True)
            _ACTIVE_PREVIEWS.discard(self)
        finally:
            if is_main:
                signal.signal(signal.SIGTERM, prev_term if prev_term is not None else old_term)
                signal.signal(signal.SIGINT, prev_int if prev_int is not None else old_int)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.cleanup()
        return False
