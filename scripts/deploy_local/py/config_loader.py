"""External configuration input and generic overrides (DL-05).

`--config PATH` accepts a nested JSON object or a static-AST validated `MEGA2_*`
dotenv file (never sourced or executed). `--set KEY=VALUE` and `--unset KEY`
only accept non-secret keys; plaintext secrets are rejected before any state
write and must use the out-of-band channels added by later cards. Every reader
refuses symlinked or non-regular inputs (FIFO/device/directory) without blocking.
"""

from __future__ import annotations

import ast
import errno
import json
import os
from pathlib import Path
import re
import stat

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


def apply_unset(state, key, environ=None):
    """Clear a manual override and reactivate the schema derivation rule."""
    canonical = schema.DEPRECATED_KEY_ALIASES.get(key, key)
    schema.reset_value(state, canonical)
    return schema.derive_values(state, environ=environ)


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
):
    """Resolve `defaults < saved explicit < --config < env < CLI/--set/--unset/--secret-* < TUI`."""
    env = os.environ if environ is None else environ
    state = schema._blank_state()
    if saved_path is not None:
        apply_mapping(state, schema.read_saved_values(saved_path, environ=env), "saved", environ=env)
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
        else:
            raise schema.ConfigError("INVALID_SET", "Unknown CLI override operation.")
    if tui_values:
        apply_mapping(state, tui_values, "tui", environ=env)
    return schema.derive_values(state, environ=env)


def save_explicit_state(state, path, environ=None):
    schema.save_state(state, path, environ=environ)
