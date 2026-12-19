"""Declarative installer options, value state, provenance, and persistence."""

from __future__ import annotations

import copy
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit


VALUE_STATES = ("unset", "explicit", "explicit-empty", "auto")
PROVENANCE = (
    "default",
    "saved",
    "config",
    "env",
    "secret-file",
    "secret-fd",
    "cli",
    "tui",
)
PRECEDENCE = ("default", "saved", "config", "env", "cli", "tui")
CLI_PROVENANCE = ("cli", "secret-file", "secret-fd")
REDACTED = "<redacted>"
MIN_OCI_SIZE_BYTES = 1024 ** 2
MAX_OCI_SIZE_BYTES = 64 * 1024 ** 3
MAX_SIZE_BYTES = MAX_OCI_SIZE_BYTES

# Unlock metadata is declarative in DL-04; executable routing belongs to DL-42.
CLI_GATE_METADATA = {
    "REVERSIBLE_WRITE_NOT_YET_ENABLED": 128,
    "BACKUP_NOT_YET_ENABLED": 131,
    "BACKUP_VERIFY_NOT_YET_ENABLED": 115,
    "RESTORE_NOT_YET_ENABLED": 136,
    "UPDATE_CHECK_NOT_YET_ENABLED": 32,
    "UPDATE_NOT_YET_ENABLED": 77,
    "MIGRATE_UNFREEZE_NOT_YET_ENABLED": 93,
    "MIGRATE_EXPORT_NOT_YET_ENABLED": 114,
    "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED": 94,
    "MIGRATE_DRILL_NOT_YET_ENABLED": 95,
    "MIGRATE_TARGET_NOT_YET_ENABLED": 112,
    "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED": 112,
    "MIGRATE_CUTOVER_NOT_YET_ENABLED": 154,
}


class ConfigError(ValueError):
    """A structured, pre-write configuration rejection."""

    def __init__(self, code, message, key=None):
        super().__init__(message)
        self.code = code
        self.key = key
        self.message = message

    def as_dict(self):
        error = {"code": self.code, "message": self.message}
        if self.key is not None:
            error["key"] = self.key
        return {"error": error}


def _option(kind, default, description, **extra):
    result = {
        "type": kind,
        "default": default,
        "description": description,
        "secret": False,
        "persist": True,
        "aliases": [],
    }
    result.update(extra)
    return result


def _build_options():
    options = {}


    def add(key, kind, default, description, **extra):
        if key in options:
            raise RuntimeError(f"duplicate option: {key}")
        options[key] = _option(kind, default, description, **extra)

    add("ui.lang", "enum", "zh", "Installer language.", choices=["zh", "en"], env="MEGA2_DEPLOY_LANG")
    add("ui.no_color", "boolean", False, "Disable terminal colors.")
    add("compose.ref", "string", "main", "Official Compose repository ref.", env="MEGA2_COMPOSE_REF")
    add("compose.base_url", "url", "https://raw.githubusercontent.com/gitmono-dev/mega2/main", "Compose download base URL.", env="MEGA2_COMPOSE_BASE_URL", derive="compose_base_url", strip_trailing_slash=True)
    add("compose.file", "string", None, "Optional local Compose file.")
    add("compose.source", "string", None, "Optional Compose source URL.")
    add("deployment.mode", "enum", "megaui", "Deployment feature set.", choices=["megaui", "storage-only"])
    add("deployment.platform", "enum", "linux", "Target container platform.", choices=["linux", "macos"])
    add("deployment.deploy_dir", "path", "~/.mega2", "Deployment state root.", env="MEGA2_DEPLOY_DIR", derive="deploy_dir")
    add("deployment.project_name", "string", "mega2", "Logical Compose project name.")
    add("deployment.accept_image_drift", "boolean", False, "Approve explicitly reviewed image drift.", cli="--accept-image-drift", persist=False)
    add("deployment.non_interactive", "boolean", False, "Forbid terminal prompts.", cli="--non-interactive", persist=False)
    add("deployment.dry_run", "boolean", False, "Render only in a private preview.", cli="--dry-run", persist=False)
    add("deployment.confirm_wipe", "boolean", False, "Authorize managed volume deletion.", cli="--confirm-wipe", persist=False)

    add("images.pull_policy", "enum", "always", "Image pull policy.", choices=["always", "missing", "never"], env="MEGA2_DEPLOY_PULL_POLICY")
    add("images.mega2", "string", "genedna/mega2:latest", "Mega2 image reference.")
    add("images.megaui", "string", "genedna/megaui:latest", "MegaUI web image reference.")
    add("images.megaui_db_init", "string", "genedna/megaui-db-init:latest", "MegaUI database init image.")
    add("images.megaui_collab", "string", "genedna/megaui-collab:latest", "MegaUI collaboration image.")
    add("images.postgres", "string", "postgres:18.7-alpine3.24", "PostgreSQL image reference.")
    add("images.redis", "string", "redis:8.10.1-alpine3.23", "Redis image reference.")
    add("images.rustfs", "string", "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "RustFS image reference.")
    add("images.gateway", "string", "nginx:stable-alpine", "Gateway image reference.")
    add("images.restart_policy", "enum", None, "Service restart policy.", choices=["always", "unless-stopped", "no"])

    add("paths.data_dir", "path", None, "Optional shared host data root.", env="MEGA2_DATA_DIR")
    add("paths.rustfs_dir", "path", None, "RustFS host bind directory.", env="MEGA2_RUSTFS_DIR", derive="service_data_dir", env_empty="explicit")
    add("paths.postgres_dir", "path", None, "PostgreSQL host bind directory.", env="MEGA2_POSTGRES_DIR", derive="service_data_dir", env_empty="explicit")
    add("paths.redis_dir", "path", None, "Redis host bind directory.", env="MEGA2_REDIS_DIR", derive="service_data_dir", env_empty="explicit")
    add("paths.mega2_data_dir", "path", None, "Mega2 host bind directory.", env="MEGA2_MEGA2_DATA_DIR", derive="service_data_dir", env_empty="explicit")
    add("paths.secrets_dir", "path", None, "Project secret and manifest directory.", derive="secrets_dir")

    add("ports.mega2_http", "port", 9000, "Mega2 HTTP host port.")
    add("ports.mega2_ssh", "port", 2222, "Mega2 SSH host port.")
    add("ports.web", "port", 7001, "MegaUI web host port.")
    add("ports.collab", "port", 7002, "MegaUI collaboration host port.")
    add("ports.postgres", "port", 15433, "PostgreSQL host port.")
    add("ports.redis", "port", 16380, "Redis host port.")
    add("ports.rustfs_api", "port", 29000, "RustFS API host port.")
    add("ports.rustfs_console", "port", 29001, "RustFS console host port.")
    add("ports.gateway_web", "port", 8443, "Gateway web HTTPS port.")
    add("ports.gateway_git", "port", 9443, "Gateway Git/API HTTPS port.")
    add("ports.gateway_object", "port", 10443, "Gateway object HTTPS port.")
    add("ports.gateway_ssh", "port", 2222, "Gateway SSH port.")

    add("access.scope", "enum", "local", "Ingress scope.", choices=["local", "external"])
    add("access.bind_ip", "string", "127.0.0.1", "Host ingress bind address.")
    add("access.domain", "string", "workspace.mega2.internal", "Optional client DNS name.")
    add("features.artifacts_enabled", "boolean", True, "Enable repository artifact storage.")
    add("oci.enabled", "boolean", True, "Enable the OCI registry.")
    add("oci.max_layer_size", "size", 1073741824, "Legacy OCI layer-size spelling.", persist=False, deprecated_alias_for="oci.max_upload_chunk_bytes", minimum=MIN_OCI_SIZE_BYTES, maximum=MAX_OCI_SIZE_BYTES)
    add("oci.max_upload_chunk_bytes", "size", 1073741824, "Largest OCI upload body in bytes.", env="MEGA2_OCI_MAX_LAYER_SIZE", minimum=MIN_OCI_SIZE_BYTES, maximum=MAX_OCI_SIZE_BYTES)
    add("ssh.enabled", "boolean", False, "Enable Mega2 SSH ingress.", env="MEGA2_SSH_ENABLED")
    add("ssh.port", "port", 2222, "Mega2 SSH public port.", env="MEGA2_SSH_PORT")
    add("ssh.receive_pack", "boolean", False, "Enable receive-pack in review mode.")

    add("test.account", "boolean", False, "Create the local test account.", env="MEGA2_TEST_ACCOUNT")
    add("test.user", "string", "tester", "Test account username.", env="MEGA2_TEST_USER")
    add("test.email", "email", "tester@mega2.local", "Test account email.", env="MEGA2_TEST_EMAIL")
    add("test.password", "password", None, "Test account password.", env="MEGA2_TEST_PASSWORD", secret=True, persist=False, env_empty="explicit")
    add("test.ssh_pubkey", "string", None, "Test account SSH public key or path.", env="MEGA2_TEST_SSH_PUBKEY", env_empty="explicit")

    add("megaui.site_name", "string", "Mega", "MegaUI display name.")
    add("megaui.google_id", "string", None, "Google OAuth client ID.")
    add("megaui.google_secret", "string", None, "Google OAuth client secret.", secret=True, persist=False)
    add("megaui.github_id", "string", None, "GitHub OAuth client ID.")
    add("megaui.github_secret", "string", None, "GitHub OAuth client secret.", secret=True, persist=False)
    add("megaui.email_provider", "enum", "test", "MegaUI email provider.", choices=["test", "smtp", "resend"])
    add("megaui.email_from", "email", "noreply@mega2-local.test", "MegaUI sender address.")
    add("megaui.smtp_host", "string", None, "SMTP server hostname.")
    add("megaui.smtp_port", "integer", 587, "SMTP server port.", minimum=1, maximum=65535)
    add("megaui.smtp_user", "string", None, "SMTP username.")
    add("megaui.smtp_password", "string", None, "SMTP password.", secret=True, persist=False)
    add("megaui.resend_key", "string", None, "Resend API key.", secret=True, persist=False)
    add("megaui.admin_emails", "string", None, "Comma-separated initial administrator emails.")
    add("ai.base_url", "url", None, "OpenAI-compatible API base URL.")
    add("ai.api_key", "string", None, "AI API key.", secret=True, persist=False)
    add("ai.model", "string", None, "AI model name.")

    add("mega2.public_url", "url", None, "Derived public Mega2 URL.", derive="mega2_public_url")
    add("mega2.object_storage_url", "url", None, "Derived shared object endpoint.", derive="object_storage_url")
    add("mega2.admin", "string", "mega2", "Initial storage-only write administrators.")
    add("megaui.app_url", "url", None, "Derived MegaUI application URL.", derive="megaui_app_url")
    add("megaui.collab_url", "url", None, "Derived collaboration internal URL.", derive="megaui_collab_url")
    add("megaui.collab_public_url", "url", None, "Derived collaboration public URL.", derive="megaui_collab_public_url", schemes=["ws", "wss"])
    add("megaui.auth_url", "url", None, "Derived MegaUI authentication URL.", derive="megaui_app_url")
    add("megaui.trusted_origins", "string", None, "Derived trusted web origins.", derive="megaui_trusted_origins")
    add("gateway.web_url", "url", None, "Derived external web URL.", derive="gateway_web_url")
    add("gateway.git_url", "url", None, "Derived external Git/API URL.", derive="gateway_git_url")
    add("gateway.object_url", "url", None, "Derived external object URL.", derive="gateway_object_url")

    for key, description in (
        ("database.external_mega2_url", "Mega2 business DSN."),
        ("database.external_megaui_url", "MegaUI business DSN."),
        ("database.external_admin_url", "External PostgreSQL control DSN."),
        ("database.external_export_url", "External PostgreSQL export DSN."),
        ("database.external_migrator_url", "MegaUI migration DSN."),
        ("database.external_mega2_migrator_url", "Mega2 migration DSN."),
        ("database.external_views_url", "Optional views DSN."),
    ):
        add(key, "dsn", None, description, secret=True, persist=False)
    add("database.external_object_owner_role", "string", None, "External object owner role.")

    add("feishu.enabled", "boolean", False, "Enable Feishu sign-in.")
    add("feishu.client_id", "string", None, "Feishu client ID.")
    add("feishu.client_secret", "string", None, "Feishu client secret.", secret=True, persist=False)
    add("feishu.otp_hmac_key", "string", None, "Feishu OTP HMAC key.", secret=True, persist=False)
    add("secrets.rustfs_access_key", "string", None, "RustFS access key.", secret=True, persist=False)
    add("secrets.rustfs_secret_key", "string", None, "RustFS secret key.", secret=True, persist=False)
    add("secrets.auth_secret", "string", None, "MegaUI authentication secret.", secret=True, persist=False)
    add("secrets.push_token", "string", None, "Storage-only push token.", secret=True, persist=False)
    return options


OPTIONS = _build_options()
SIZE_RE = re.compile(r"^([0-9]+)([kmgt])(?:i?b)?$", re.IGNORECASE)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")
DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def _is_valid_dns_domain(domain):
    if not domain or len(domain) > 253 or re.fullmatch(r"[0-9.]+", domain):
        return False
    lowered = domain.lower()
    if lowered == "localhost" or lowered.endswith((".localhost", ".localdomain")):
        return False
    return all(DOMAIN_LABEL_RE.fullmatch(label) for label in domain.split("."))


def metadata(schema=None):
    return OPTIONS if schema is None else schema


def _reject_control(key, value):
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ConfigError("CONTROL_CHARACTER", "Control characters are not accepted.", key)


def _validate_utf8_string(key, value):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ConfigError(
            "INVALID_VALUE",
            "String contains invalid UTF-8 surrogate code points.",
            key,
        ) from None


def _assert_json_utf8(value):
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                raise ConfigError(
                    "INVALID_SAVED_STATE",
                    "Saved state contains invalid UTF-8 surrogate code points.",
                ) from None
        elif isinstance(item, dict):
            for key, sub in item.items():
                stack.append(key)
                stack.append(sub)
        elif isinstance(item, list):
            stack.extend(item)


def _expand_user_path(value, environ=None):
    if environ is None:
        return os.path.expanduser(value)
    if value == "~" or value.startswith("~/"):
        home = environ.get("HOME")
        if home:
            rest = value[2:].lstrip("/")
            return home if value == "~" else os.path.join(home, rest)
    return os.path.expanduser(value)


def coerce_value(key, value, schema=None, environ=None):
    options = metadata(schema)
    if key not in options:
        raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
    spec = options[key]
    if value is None:
        if spec["default"] is not None:
            raise ConfigError("INVALID_VALUE", "Option cannot be null.", key)
        return None
    if isinstance(value, str):
        _reject_control(key, value)
        _validate_utf8_string(key, value)
    kind = spec["type"]
    try:
        if kind == "boolean":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                normalized = value.strip().lower()
                if normalized in ("1", "true", "yes", "on"):
                    return True
                if normalized in ("0", "false", "no", "off"):
                    return False
            raise ValueError("expected a boolean")
        if kind in ("integer", "port"):
            if isinstance(value, bool):
                raise ValueError("expected an integer")
            if isinstance(value, str):
                stripped = value.strip()
                if len(stripped) > 20 or not re.fullmatch(r"[1-9][0-9]*", stripped):
                    raise ValueError("expected a decimal integer within supported bounds")
                value = int(stripped)
            if not isinstance(value, int):
                raise ValueError("expected an integer")
            minimum = spec.get("minimum", 1024 if kind == "port" else None)
            maximum = spec.get("maximum", 65535 if kind == "port" else None)
            if minimum is not None and value < minimum:
                raise ValueError(f"expected at least {minimum}")
            if maximum is not None and value > maximum:
                raise ValueError(f"expected at most {maximum}")
            return value
        if kind == "size":
            minimum = spec.get("minimum", 1)
            maximum = spec.get("maximum", MAX_SIZE_BYTES)
            if isinstance(value, bool):
                raise ValueError("expected a byte size")
            if isinstance(value, int):
                if value < minimum or value > maximum:
                    raise ValueError(f"expected a byte size between {minimum} and {maximum}")
                return value
            if not isinstance(value, str):
                raise ValueError("expected a byte size")
            text = value.strip()
            if len(text) > 32:
                raise ValueError(f"expected at most {maximum} bytes")
            if re.fullmatch(r"[1-9][0-9]*", text):
                if len(text) > 20:
                    raise ValueError(f"expected at most {maximum} bytes")
                size = int(text)
            else:
                match = SIZE_RE.fullmatch(text)
                if not match:
                    raise ValueError("expected a positive byte size")
                digits = match.group(1).lstrip("0") or "0"
                if digits == "0":
                    raise ValueError("expected a positive byte size")
                if len(digits) > 20:
                    raise ValueError(f"expected at most {maximum} bytes")
                unit = match.group(2).lower()
                factor = {"k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}[unit]
                size = int(digits) * factor
            if size < minimum or size > maximum:
                raise ValueError(f"expected a byte size between {minimum} and {maximum}")
            return size
        if not isinstance(value, str):
            raise ValueError("expected a string")
        if kind == "path":
            if value == "":
                if key == "deployment.deploy_dir":
                    raise ValueError("expected a non-empty deployment directory")
                return ""
            expanded_raw = _expand_user_path(value, environ=environ)
            _reject_control(key, expanded_raw)
            _validate_utf8_string(key, expanded_raw)
            expanded = os.path.abspath(expanded_raw)
            _reject_control(key, expanded)
            _validate_utf8_string(key, expanded)
            if expanded in ("/", "//"):
                raise ValueError("the filesystem root is not accepted")
            return expanded
        if kind == "url":
            if value == "":
                return value
            if any(char.isspace() for char in value):
                raise ConfigError("INVALID_VALUE", "URLs must not contain whitespace.", key) from None
            if spec.get("strip_trailing_slash"):
                value = value.rstrip("/")
            schemes = [s.lower() for s in spec.get("schemes", ["http", "https"])]
            try:
                parsed = urlsplit(value)
                scheme = parsed.scheme.lower()
                host = parsed.hostname
                _ = parsed.port
            except ValueError:
                raise ConfigError(
                    "INVALID_VALUE",
                    f"Expected a valid {'/'.join(schemes)} URL.",
                    key,
                ) from None
            if scheme not in schemes or not host:
                raise ConfigError(
                    "INVALID_VALUE",
                    f"Expected a valid {'/'.join(schemes)} URL with a host.",
                    key,
                ) from None
            return value
        if kind == "dsn":
            if value == "":
                return value
            if any(char.isspace() for char in value):
                raise ConfigError("INVALID_VALUE", "DSNs must not contain whitespace.", key) from None
            try:
                parsed = urlsplit(value)
                scheme = parsed.scheme.lower()
                host = parsed.hostname
                _ = parsed.port
            except ValueError:
                raise ConfigError("INVALID_VALUE", "Invalid database DSN format.", key) from None
            if scheme not in ("postgres", "postgresql", "redis") or not host:
                raise ConfigError("INVALID_VALUE", "Expected a valid database DSN.", key) from None
            return value
        if kind == "email":
            if value and not EMAIL_RE.fullmatch(value):
                raise ValueError("expected an email address")
            return value
        if kind == "password":
            if value and len(value) < 8:
                raise ValueError("expected at least eight characters or an empty automatic value")
            return value
        if kind == "enum":
            if value not in spec["choices"]:
                raise ValueError("expected one of: " + ", ".join(spec["choices"]))
            return value
        if key == "deployment.project_name" and not PROJECT_RE.fullmatch(value):
            raise ValueError("expected a safe logical project name")
        if key == "access.bind_ip":
            try:
                ipaddress.IPv4Address(value)
            except ValueError:
                raise ConfigError("INVALID_VALUE", "Expected a valid IPv4 bind address.", key) from None
            return value
        if key == "access.domain":
            if value and not _is_valid_dns_domain(value):
                raise ConfigError(
                    "INVALID_VALUE",
                    "Expected a valid DNS hostname without scheme, port, or path.",
                    key,
                ) from None
            return value
        return value
    except ConfigError:
        raise
    except ValueError as exc:
        raise ConfigError("INVALID_VALUE", str(exc), key) from exc


def _blank_state(schema=None):
    options = metadata(schema)
    values = {}
    states = {}
    provenance = {}
    for key, spec in options.items():
        values[key] = copy.deepcopy(spec["default"])
        if "derive" in spec or spec["default"] is not None:
            states[key] = "auto"
        else:
            states[key] = "unset"
        provenance[key] = "default"
    return {"values": values, "value_states": states, "provenance": provenance}


def initial_state(schema=None, environ=None):
    options = metadata(schema)
    return derive_values(_blank_state(options), schema=options, environ=environ)


def apply_value(state, key, value, provenance, schema=None, environ=None):
    options = metadata(schema)
    if provenance not in PROVENANCE or provenance == "default":
        raise ConfigError("INVALID_PROVENANCE", "A winning input source is required.", key)
    converted = coerce_value(key, value, schema=options, environ=environ)
    state["values"][key] = converted
    if converted is None:
        state["value_states"][key] = "unset"
    elif converted == "":
        state["value_states"][key] = "explicit-empty"
    else:
        state["value_states"][key] = "explicit"
    state["provenance"][key] = provenance


def reset_value(state, key, schema=None):
    options = metadata(schema)
    if key not in options:
        raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
    spec = options[key]
    state["values"][key] = copy.deepcopy(spec["default"])
    state["value_states"][key] = "auto" if "derive" in spec or spec["default"] is not None else "unset"
    state["provenance"][key] = "default"


def _host(values):
    domain = values.get("access.domain")
    if values.get("access.scope") == "external" and domain:
        return domain
    bind = values.get("access.bind_ip") or "127.0.0.1"
    return "127.0.0.1" if bind == "0.0.0.0" else bind


def _derived_value(key, rule, values, schema=None, environ=None):
    env = os.environ if environ is None else environ
    if rule == "deploy_dir":
        return coerce_value(key, "~/.mega2", schema=schema, environ=env)
    if rule == "compose_base_url":
        raw_url = f"https://raw.githubusercontent.com/gitmono-dev/mega2/{values['compose.ref']}"
        return coerce_value(key, raw_url, schema=schema, environ=env)
    if rule == "secrets_dir":
        raw_dir = os.path.join(values["deployment.deploy_dir"], "secrets", values["deployment.project_name"])
        return coerce_value(key, raw_dir, schema=schema, environ=env)
    if rule == "service_data_dir":
        root = values.get("paths.data_dir")
        if not root:
            return None
        service = key.split(".")[1].removesuffix("_dir")
        folder = {"rustfs": "rustfs", "postgres": "postgres", "redis": "redis", "mega2_data": "mega2"}[service]
        return coerce_value(key, os.path.join(root, folder), schema=schema, environ=env)
    host = _host(values)
    if rule == "mega2_public_url":
        return coerce_value(key, f"http://{host}:{values['ports.mega2_http']}", schema=schema, environ=env)
    if rule == "object_storage_url":
        return coerce_value(key, f"http://{host}:{values['ports.rustfs_api']}", schema=schema, environ=env)
    if rule == "megaui_app_url":
        return coerce_value(key, f"http://{host}:{values['ports.web']}", schema=schema, environ=env)
    if rule == "megaui_collab_url":
        return coerce_value(key, f"http://{host}:{values['ports.collab']}", schema=schema, environ=env)
    if rule == "megaui_collab_public_url":
        return coerce_value(key, f"ws://{host}:{values['ports.collab']}", schema=schema, environ=env)
    if rule == "megaui_trusted_origins":
        return coerce_value(
            key,
            f"http://localhost:{values['ports.web']},http://127.0.0.1:{values['ports.web']}",
            schema=schema,
            environ=env,
        )
    if rule == "gateway_web_url":
        return coerce_value(key, f"https://{host}:{values['ports.gateway_web']}", schema=schema, environ=env)
    if rule == "gateway_git_url":
        return coerce_value(key, f"https://{host}:{values['ports.gateway_git']}", schema=schema, environ=env)
    if rule == "gateway_object_url":
        return coerce_value(key, f"https://{host}:{values['ports.gateway_object']}", schema=schema, environ=env)
    raise ConfigError("UNKNOWN_DERIVATION", "The derivation rule is not declared.", key)


def derive_values(state, schema=None, environ=None):
    options = metadata(schema)
    if "access.bind_ip" in options:
        coerce_value("access.bind_ip", state["values"].get("access.bind_ip"), schema=options, environ=environ)
    if "access.domain" in options:
        coerce_value("access.domain", state["values"].get("access.domain"), schema=options, environ=environ)
    for key, spec in options.items():
        if "derive" not in spec or state["value_states"][key] in ("explicit", "explicit-empty"):
            continue
        state["values"][key] = _derived_value(key, spec["derive"], state["values"], schema=options, environ=environ)
        state["value_states"][key] = "auto"
        state["provenance"][key] = "default"
    return state


def persistent_state(state, schema=None):
    options = metadata(schema)
    result = {}
    for key, value in state["values"].items():
        if not options[key]["persist"]:
            continue
        if state["value_states"][key] in ("explicit", "explicit-empty"):
            result[key] = copy.deepcopy(value)
    return result


def state_document(state, redact=False, schema=None):
    options = metadata(schema)
    values = copy.deepcopy(state["values"])
    if redact:
        for key, spec in options.items():
            if spec["secret"]:
                values[key] = REDACTED
    document = {
        "values": values,
        "provenance": dict(state["provenance"]),
        "value_states": dict(state["value_states"]),
        "paths": {
            key.split(".", 1)[1]: values[key]
            for key in options
            if key.startswith("paths.")
        },
    }
    return document


def json_bytes(document):
    try:
        return (
            json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
    except (UnicodeEncodeError, ValueError, TypeError):
        raise ConfigError(
            "INVALID_VALUE",
            "Document cannot be serialized as valid UTF-8 JSON.",
        ) from None


def _json_type(spec):
    kind = spec["type"]
    if kind in ("integer", "port", "size"):
        return "integer"
    if kind == "boolean":
        return "boolean"
    if kind == "list":
        return "array"
    return "string"


def json_schema(schema=None):
    options = metadata(schema)
    option_metadata = copy.deepcopy(options)
    properties = {}
    for key, spec in options.items():
        node = properties
        parts = key.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {"type": "object", "properties": {}, "additionalProperties": False})["properties"]
        nullable = spec["default"] is None
        jtype = _json_type(spec)
        leaf = {
            "type": [jtype, "null"] if nullable else jtype,
            "default": spec["default"],
            "description": spec["description"],
            "x-secret": spec["secret"],
            "x-persist": spec["persist"],
        }
        if "choices" in spec:
            leaf["enum"] = list(spec["choices"]) + ([None] if nullable else [])
        minimum = spec.get("minimum", 1024 if spec["type"] == "port" else None)
        maximum = spec.get("maximum", 65535 if spec["type"] == "port" else None)
        if minimum is not None:
            leaf["minimum"] = minimum
        if maximum is not None:
            leaf["maximum"] = maximum
        node[parts[-1]] = leaf
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Mega2 deploy-local options",
        "type": "object",
        "additionalProperties": False,
        "options": option_metadata,
        "properties": properties,
        "x-value-states": list(VALUE_STATES),
        "x-provenance": list(PROVENANCE),
        "x-precedence": list(PRECEDENCE),
        "x-cli-gates": dict(CLI_GATE_METADATA),
    }


def _assert_no_symlink_path(path, environ=None):
    raw = str(path)
    _reject_control(None, raw)
    _validate_utf8_string(None, raw)
    expanded_raw = _expand_user_path(raw, environ=environ)
    _reject_control(None, expanded_raw)
    _validate_utf8_string(None, expanded_raw)
    expanded = os.path.abspath(expanded_raw)
    _reject_control(None, expanded)
    _validate_utf8_string(None, expanded)
    cur = Path("/")
    parts = Path(expanded).parts
    for idx, part in enumerate(parts[1:], start=1):
        cur = cur / part
        if cur.is_symlink():
            if idx == 1 and sys.platform == "darwin" and part in ("tmp", "var", "etc"):
                try:
                    if os.readlink(cur) == f"private/{part}":
                        continue
                except OSError:
                    pass
            raise ConfigError("UNSAFE_PATH", "Refusing to access state through a symlink.")
    return Path(expanded)


def save_state(state, path, schema=None, environ=None):
    target = _assert_no_symlink_path(path, environ=environ)
    document = {"schema_version": 1, "values": persistent_state(state, schema=schema)}
    payload = json_bytes(document)
    missing = []
    probe = target.parent
    while not probe.exists() and probe != probe.parent:
        missing.append(probe)
        probe = probe.parent
    for directory in reversed(missing):
        os.mkdir(directory, 0o700)
        os.chmod(directory, 0o700)
    fd, temporary = tempfile.mkstemp(prefix=target.name + ".tmp-", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        directory_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def read_saved_values(path, schema=None, environ=None):
    options = metadata(schema)
    target = _assert_no_symlink_path(path, environ=environ)
    if not os.path.lexists(target):
        return {}
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(target, flags)
    except OSError as exc:
        raise ConfigError("UNSAFE_PATH", "Refusing to read state through an unsafe path.") from exc
    fd_owned = False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError("UNSAFE_PATH", "Saved state must be a regular file.")
        handle = os.fdopen(fd, "rb")
        fd_owned = True
    except BaseException:
        if not fd_owned:
            os.close(fd)
        raise
    try:
        with handle:
            raw = handle.read()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ConfigError("INVALID_SAVED_STATE", "Saved state is not valid JSON.") from exc
    _assert_json_utf8(document)
    if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(document.get("values"), dict):
        raise ConfigError("INVALID_SAVED_STATE", "Saved state has an unsupported structure.")
    values = document["values"]
    for key, value in values.items():
        if key not in options or not options[key]["persist"]:
            raise ConfigError("UNKNOWN_SAVED_OPTION", "Saved state contains an undeclared or nonpersistent key.", key)
        coerce_value(key, value, schema=options, environ=environ)
    return values


# ---------------------------------------------------------------------------
# DL-04: six-layer state assembly (defaults < saved < config < env < cli < tui).
# The external `--config` file parser and `--set`/`--unset` live in DL-05's
# `config_loader.py`; DL-04 only resolves explicit mappings already in hand.
# ---------------------------------------------------------------------------


def environment_values(environ):
    """Map the declared `MEGA2_*` environment variables onto their schema keys."""
    result = {}
    for key, spec in OPTIONS.items():
        variable = spec.get("env")
        if not variable or variable not in environ:
            continue
        raw = environ[variable]
        if raw == "" and spec.get("env_empty") != "explicit":
            continue
        result[key] = raw
    return result


def flatten_mapping(document, prefix=""):
    """Flatten nested configuration objects into dotted keys without evaluation."""
    if not isinstance(document, dict):
        raise ConfigError("INVALID_CONFIG", "Configuration must be an object.")
    result = {}
    for key, value in document.items():
        if not isinstance(key, str) or not key:
            raise ConfigError("INVALID_CONFIG", "Configuration keys must be nonempty strings.")
        _reject_control(None, key)
        _validate_utf8_string(None, key)
        dotted = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            result.update(flatten_mapping(value, dotted))
        else:
            result[dotted] = value
    return result


def apply_mapping(state, values, provenance, schema=None, environ=None):
    """Apply one precedence layer: every value becomes explicit with this provenance."""
    for key, value in values.items():
        apply_value(state, key, value, provenance, schema=schema, environ=environ)


def load_state(saved_path=None, environ=None, config_values=None, cli_values=None, tui_values=None):
    """Resolve `defaults < saved explicit < config < env < CLI/--set/--secret-* < TUI`."""
    env = os.environ if environ is None else environ
    state = _blank_state()
    if saved_path is not None:
        apply_mapping(state, read_saved_values(saved_path, environ=env), "saved", environ=env)
    if config_values:
        apply_mapping(state, config_values, "config", environ=env)
    apply_mapping(state, environment_values(env), "env", environ=env)
    if cli_values:
        apply_mapping(state, cli_values, "cli", environ=env)
    if tui_values:
        apply_mapping(state, tui_values, "tui", environ=env)
    return derive_values(state, environ=env)
