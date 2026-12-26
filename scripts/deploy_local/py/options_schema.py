"""Declarative installer options, value state, provenance, and persistence."""

from __future__ import annotations

from contextlib import contextmanager
import copy
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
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

    def __init__(self, code, message, key=None, details=None):
        super().__init__(message)
        self.code = code
        self.key = key
        self.message = message
        self.details = copy.deepcopy(details) if details is not None else None

    def as_dict(self):
        error = {"code": self.code, "message": self.message}
        if self.key is not None:
            error["key"] = self.key
        if self.details is not None:
            error["details"] = copy.deepcopy(self.details)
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
    add("deployment.regenerate_secrets", "boolean", False, "Regenerate credentials (offline on empty volumes, or live PostgreSQL rotation on retained PGDATA bind / external DB).", cli="--regenerate-secrets", persist=False)
    add("deployment.resume_secrets_rotation", "boolean", False, "Resume an interrupted secrets-rotation WAL under install.lock without starting a fresh rotation (top-level ./deploy-local.sh invocations must pair this with --regenerate-secrets).", persist=False)

    add("images.pull_policy", "enum", "always", "Image pull policy.", choices=["always", "missing", "never"], env="MEGA2_DEPLOY_PULL_POLICY")
    add("images.mega2", "string", "genedna/mega2:latest", "Mega2 image reference.")
    add("images.megaui", "string", "genedna/megaui:latest", "Legacy MegaUI web image alias.", persist=False, deprecated_alias_for="images.megaui_next")
    add("images.megaui_next", "string", "genedna/megaui:latest", "MegaUI web image reference.")
    add("images.megaui_db_init", "string", "genedna/megaui-db-init:latest", "Legacy MegaUI database init image alias.", persist=False, deprecated_alias_for="images.website_db_init")
    add("images.website_db_init", "string", "genedna/megaui-db-init:latest", "MegaUI database init image.")
    add("images.megaui_collab", "string", "genedna/megaui-collab:latest", "MegaUI collaboration image.")
    add("images.postgres", "string", "postgres:18.7-alpine3.24", "PostgreSQL image reference.")
    add("images.redis", "string", "redis:8.10.1-alpine3.23", "Redis image reference.")
    add("images.rustfs", "string", "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c", "RustFS image reference.")
    add("images.rustfs_init", "string", "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a", "RustFS init image reference.")
    add("images.gateway", "string", "nginx:stable-alpine", "Legacy gateway image alias.", persist=False, deprecated_alias_for="images.nginx")
    add("images.nginx", "string", "nginx:stable-alpine", "Gateway image reference.")
    add("images.tag", "string", None, "Optional global image tag. Empty leaves each reference unchanged.")
    add("images.restart_policy", "enum", None, "Legacy service restart policy fallback.", choices=["no", "on-failure", "always", "unless-stopped"])
    add("runtime.restart_policy", "enum", "unless-stopped", "Restart policy for long-running services.", choices=["no", "on-failure", "always", "unless-stopped"])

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
SIZE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(?:([kmgt])(?:i?b)?|(b))?$", re.IGNORECASE)
ADMIN_RESERVED = 'User::"__anonymous__"'
TEST_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TEST_EMAIL_RE = re.compile(r"^[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
DOMAIN_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
OCI_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")


# ---------------------------------------------------------------------------
# DL-42: the 19 legacy `usage()` environment aliases, their validators and the
# deprecated key normalization (`oci.max_layer_size` -> `oci.max_upload_chunk_bytes`).
# ---------------------------------------------------------------------------

LEGACY_ENV_ALIASES = {
    "MEGA2_DEPLOY_LANG": "ui.lang",
    "NO_COLOR": "ui.no_color",
    "MEGA2_COMPOSE_REF": "compose.ref",
    "MEGA2_COMPOSE_BASE_URL": "compose.base_url",
    "MEGA2_DEPLOY_DIR": "deployment.deploy_dir",
    "MEGA2_DEPLOY_PULL_POLICY": "images.pull_policy",
    "MEGA2_DATA_DIR": "paths.data_dir",
    "MEGA2_RUSTFS_DIR": "paths.rustfs_dir",
    "MEGA2_POSTGRES_DIR": "paths.postgres_dir",
    "MEGA2_REDIS_DIR": "paths.redis_dir",
    "MEGA2_MEGA2_DATA_DIR": "paths.mega2_data_dir",
    "MEGA2_TEST_ACCOUNT": "test.account",
    "MEGA2_TEST_USER": "test.user",
    "MEGA2_TEST_EMAIL": "test.email",
    "MEGA2_TEST_PASSWORD": "test.password",
    "MEGA2_TEST_SSH_PUBKEY": "test.ssh_pubkey",
    "MEGA2_SSH_ENABLED": "ssh.enabled",
    "MEGA2_SSH_PORT": "ssh.port",
    "MEGA2_OCI_MAX_LAYER_SIZE": "oci.max_upload_chunk_bytes",
}
DEPRECATED_KEY_ALIASES = {
    "oci.max_layer_size": "oci.max_upload_chunk_bytes",
    "images.megaui": "images.megaui_next",
    "images.megaui_db_init": "images.website_db_init",
    "images.gateway": "images.nginx",
}
for _variable, _key in LEGACY_ENV_ALIASES.items():
    OPTIONS[_key]["aliases"].append(_variable)
    OPTIONS[_key]["env"] = _variable
OPTIONS["oci.max_upload_chunk_bytes"]["canonicalizes_from"] = "oci.max_layer_size"
OPTIONS["images.megaui_next"]["canonicalizes_from"] = "images.megaui"
OPTIONS["images.website_db_init"]["canonicalizes_from"] = "images.megaui_db_init"
OPTIONS["images.nginx"]["canonicalizes_from"] = "images.gateway"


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


def parse_byte_size(value, minimum=1, maximum=MAX_SIZE_BYTES):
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
        num_str = match.group(1)
        int_raw, _, frac_raw = num_str.partition(".")
        int_part = int_raw.lstrip("0") or "0"
        if len(int_part) > 20:
            raise ValueError(f"expected at most {maximum} bytes")
        unit = (match.group(2) or match.group(3) or "b").lower()
        factor = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}[unit]
        digits = (int_raw + frac_raw).lstrip("0")
        if not digits:
            raise ValueError("expected a positive byte size")
        size = (int(digits) * factor) // (10 ** len(frac_raw))
        if size <= 0:
            raise ValueError("expected a positive byte size")
    if size < minimum or size > maximum:
        raise ValueError(f"expected a byte size between {minimum} and {maximum}")
    return size


def normalize_username(raw):
    text = str(raw).strip()
    if text == "":
        raise ValueError("Test username is required.")
    if text in (ADMIN_RESERVED, "__anonymous__"):
        raise ValueError("Username __anonymous__ is reserved.")
    if text.startswith("fs_"):
        raise ValueError("Test username cannot start with fs_.")
    if TEST_USER_RE.fullmatch(text) is None:
        raise ValueError("Test username must be 1-64 characters using letters, digits, ., _, or -.")
    return text


def normalize_email_address(raw):
    text = str(raw).strip().lower()
    if not text or "," in text or len(text) > 320 or TEST_EMAIL_RE.fullmatch(text) is None:
        raise ValueError("expected an ASCII email address up to 320 characters long")
    domain = text.split("@", 1)[1]
    if ".." in domain or domain.startswith((".", "-")) or domain.endswith((".", "-")):
        raise ValueError("expected an email address with a valid domain")
    return text


def validate_account_password(raw):
    text = str(raw)
    if text == "":
        return ""
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("password cannot contain control characters")
    if len(text) < 8 or len(text) > 128:
        raise ValueError("expected 8-128 characters or an empty automatic value")
    return text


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


def _safe_abspath(path, key=None):
    try:
        return os.path.abspath(path)
    except OSError:
        raise ConfigError(
            "INVALID_VALUE",
            "Cannot resolve relative path without a valid working directory.",
            key,
        ) from None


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
                if len(value) > 20 or not re.fullmatch(r"[1-9][0-9]*", value):
                    raise ValueError("expected a decimal integer within supported bounds")
                value = int(value)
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
            return parse_byte_size(value, minimum=minimum, maximum=maximum)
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
            expanded = _safe_abspath(expanded_raw, key=key)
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
                port = parsed.port
            except ValueError:
                raise ConfigError("INVALID_VALUE", "Invalid database DSN format.", key) from None
            if scheme not in ("postgres", "postgresql", "redis") or not host:
                raise ConfigError("INVALID_VALUE", "Expected a valid database DSN.", key) from None
            if port is not None and not (1 <= port <= 65535):
                raise ConfigError("INVALID_VALUE", "Expected a valid database DSN port (1-65535).", key) from None
            return value
        if key == "test.email":
            return normalize_email_address(value)
        if kind == "email":
            if value and not EMAIL_RE.fullmatch(value):
                raise ValueError("expected an email address")
            return value
        if kind == "password":
            return validate_account_password(value)
        if kind == "enum":
            if value not in spec["choices"]:
                raise ValueError("expected one of: " + ", ".join(spec["choices"]))
            return value
        if key == "test.user":
            return normalize_username(value)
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
        if key == "images.tag":
            if value and not OCI_TAG_RE.fullmatch(value):
                raise ConfigError(
                    "INVALID_VALUE",
                    "Expected a valid OCI image tag matching [A-Za-z0-9_][A-Za-z0-9_.-]{0,127}.",
                    key,
                ) from None
            return value
        if key in IMAGE_KEYS:
            if not value or any(ch.isspace() for ch in value):
                raise ConfigError(
                    "INVALID_VALUE",
                    "Expected a non-empty image reference without whitespace.",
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


def _sync_deprecated_aliases(state, schema=None):
    options = metadata(schema)
    for legacy_key, canonical in DEPRECATED_KEY_ALIASES.items():
        if legacy_key not in options or canonical not in options:
            continue
        if canonical in state["values"]:
            state["values"][legacy_key] = copy.deepcopy(state["values"][canonical])
            state["value_states"][legacy_key] = state["value_states"][canonical]
            state["provenance"][legacy_key] = state["provenance"][canonical]


def apply_value(state, key, value, provenance, schema=None, environ=None):
    options = metadata(schema)
    canonical = DEPRECATED_KEY_ALIASES.get(key, key)
    if provenance not in PROVENANCE or provenance == "default":
        raise ConfigError("INVALID_PROVENANCE", "A winning input source is required.", canonical)
    converted = coerce_value(canonical, value, schema=options, environ=environ)
    if (
        canonical == "deployment.regenerate_secrets"
        and provenance in ("config", "saved", "env")
        and converted
    ):
        raise ConfigError(
            "CLI_FLAG_REQUIRED",
            "Credential regeneration requires the --regenerate-secrets flag.",
            canonical,
        )
    state["values"][canonical] = converted
    if converted is None:
        state["value_states"][canonical] = "unset"
    elif converted == "":
        state["value_states"][canonical] = "explicit-empty"
    else:
        state["value_states"][canonical] = "explicit"
    state["provenance"][canonical] = provenance
    _sync_deprecated_aliases(state, schema=options)


def reset_value(state, key, schema=None):
    options = metadata(schema)
    canonical = DEPRECATED_KEY_ALIASES.get(key, key)
    if canonical not in options:
        raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
    spec = options[canonical]
    state["values"][canonical] = copy.deepcopy(spec["default"])
    state["value_states"][canonical] = "auto" if "derive" in spec or spec["default"] is not None else "unset"
    state["provenance"][canonical] = "default"
    _sync_deprecated_aliases(state, schema=options)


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
        if values.get("deployment.platform") == "macos":
            if values.get("access.scope") == "external":
                return coerce_value(
                    key,
                    f"https://{host}:{values['ports.gateway_object']}",
                    schema=schema,
                    environ=env,
                )
            return coerce_value(
                key,
                macos_orb_s3_endpoint(values.get("deployment.project_name")),
                schema=schema,
                environ=env,
            )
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


def derive_values(state, schema=None, environ=None, *, validate_ports=True, require_external_secrets=True):
    options = metadata(schema)
    if require_external_secrets and state["values"].get("database.mode") == "external":
        for req_key, spec in options.items():
            if spec.get("required_external") and not state["values"].get(req_key):
                code = (
                    "EXTERNAL_PG_MISSING_ADMIN_URL"
                    if req_key == "database.external_admin_url"
                    else "MISSING_REQUIRED_OPTION"
                )
                raise ConfigError(
                    code,
                    f"{req_key} is required when database.mode is 'external'.",
                    key=req_key,
                )
    if "access.bind_ip" in options:
        coerce_value("access.bind_ip", state["values"].get("access.bind_ip"), schema=options, environ=environ)
    if "access.domain" in options:
        coerce_value("access.domain", state["values"].get("access.domain"), schema=options, environ=environ)
    if state["values"].get("deployment.platform") == "macos":
        validate_macos_orb_project(state["values"].get("deployment.project_name"))
    for key, spec in options.items():
        if "derive" not in spec or state["value_states"][key] in ("explicit", "explicit-empty"):
            continue
        state["values"][key] = _derived_value(key, spec["derive"], state["values"], schema=options, environ=environ)
        state["value_states"][key] = "auto"
        state["provenance"][key] = "default"
    _sync_deprecated_aliases(state, schema=options)
    if validate_ports and all(port_key in options for port_key in PORT_ROLE_KEYS):
        validate_port_bindings(state, schema=options)
    return state


def persistent_state(state, schema=None):
    options = metadata(schema)
    result = {}
    for key, value in state["values"].items():
        if not options[key]["persist"]:
            continue
        if state["value_states"][key] in ("explicit", "explicit-empty"):
            result[key] = copy.deepcopy(value)
    scope = state["values"].get("access.scope") or "local"
    active_ssh_key = "ports.gateway_ssh" if scope == "external" else "ports.mega2_ssh"
    if active_ssh_key in result and "ssh.port" in result:
        provenance = state.get("provenance") or {}
        canon_rank = _PROVENANCE_RANK.get(provenance.get(active_ssh_key, "default"), 0)
        legacy_rank = _PROVENANCE_RANK.get(provenance.get("ssh.port", "default"), 0)
        if legacy_rank > canon_rank:
            result.pop(active_ssh_key, None)
        else:
            result.pop("ssh.port", None)
    # Persist only the effective restart-policy winner so CLI/config precedence
    # survives save_explicit_state -> load_state(saved_path=...) round-trips.
    if "runtime.restart_policy" in result or "images.restart_policy" in result:
        result["runtime.restart_policy"] = resolve_restart_policy(state, schema=options)
        result.pop("images.restart_policy", None)
    return result


def _ensure_private_project_dir(path, environ=None, *, deploy_dir=None, project_name=None, state=None):
    if path is None or (isinstance(path, str) and not path.strip()) or not str(path).strip():
        raise ConfigError("INVALID_VALUE", "Project secrets directory path cannot be empty.", "paths.secrets_dir")
    env = os.environ if environ is None else environ
    values = (state or {}).get("values") or {}
    eff_deploy_dir = values.get("deployment.deploy_dir") if deploy_dir is None else deploy_dir
    if eff_deploy_dir is None:
        raw_deploy = env.get("MEGA2_DEPLOY_DIR")
        if raw_deploy is None or not str(raw_deploy).strip():
            raw_deploy = "~/.mega2"
        eff_deploy_dir = coerce_value("deployment.deploy_dir", str(raw_deploy), environ=env)
    else:
        eff_deploy_dir = coerce_value("deployment.deploy_dir", str(eff_deploy_dir), environ=env)
    eff_project = values.get("deployment.project_name") if project_name is None else project_name
    if eff_project is None:
        eff_project = "mega2"
    if not isinstance(eff_project, str) or not eff_project.strip():
        raise ConfigError("INVALID_VALUE", "Project name cannot be empty.", "deployment.project_name")
    eff_project = coerce_value("deployment.project_name", eff_project, environ=env)
    if "/" in eff_project or "\\" in eff_project or eff_project in (".", ".."):
        raise ConfigError("UNSAFE_PATH", "Project name cannot contain path separators.", "deployment.project_name")
    expected_target = _assert_no_symlink_path(
        os.path.join(eff_deploy_dir, "secrets", eff_project),
        environ=env,
    )
    target = _assert_no_symlink_path(path, environ=env)
    if os.path.realpath(target) != os.path.realpath(expected_target):
        raise ConfigError(
            "UNSAFE_PATH",
            "Refusing to provision secrets directory outside the derived project secrets path.",
            "paths.secrets_dir",
        )
    uid = os.getuid() if hasattr(os, "getuid") else None
    missing = []
    probe = target
    while not probe.exists() and probe != probe.parent:
        if os.path.lexists(probe):
            raise ConfigError("UNSAFE_PATH", "Refusing to create project directory through an unsafe path.")
        missing.append(probe)
        probe = probe.parent
    if not probe.is_dir():
        raise ConfigError("UNSAFE_PATH", "Refusing to create project directory under a non-directory.")
    for existing_priv in (target.parent, target):
        if os.path.lexists(existing_priv):
            info = os.lstat(existing_priv)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or (uid is not None and info.st_uid != uid):
                raise ConfigError("UNSAFE_PATH", "Refusing to access project directory through an unsafe path.")
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or (uid is not None and info.st_uid != uid):
            raise ConfigError("UNSAFE_PATH", "Refusing to use an unsafe project directory.")
        os.chmod(directory, 0o700)
    info = os.lstat(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or (uid is not None and info.st_uid != uid):
        raise ConfigError("UNSAFE_PATH", "Refusing to use an unsafe project directory.")
    os.chmod(target, 0o700)
    return target


def state_document(state, redact=False, schema=None):
    options = metadata(schema)
    values = copy.deepcopy(state["values"])
    if redact:
        for key, spec in options.items():
            if spec["secret"]:
                values[key] = REDACTED
    paths = {
        key.split(".", 1)[1]: values[key]
        for key in options
        if key.startswith("paths.") and key in values
    }
    if "paths.secrets_dir" in options and "paths.secrets_dir" in values:
        paths["project_dir"] = values["paths.secrets_dir"]
    document = {
        "values": values,
        "provenance": dict(state["provenance"]),
        "value_states": dict(state["value_states"]),
        "paths": paths,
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
        "x-port-roles": copy.deepcopy(PORT_ROLES),
        "x-port-derived-urls": {key: list(urls) for key, urls in PORT_DERIVED_URL_DEPS.items()},
    }


def _assert_no_symlink_path(path, environ=None):
    raw = str(path)
    _reject_control(None, raw)
    _validate_utf8_string(None, raw)
    expanded_raw = _expand_user_path(raw, environ=environ)
    _reject_control(None, expanded_raw)
    _validate_utf8_string(None, expanded_raw)
    expanded = _safe_abspath(expanded_raw)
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


_STATE_LOCK_GUARD = threading.Lock()
_STATE_THREAD_LOCKS = {}
_HELD_STATE_LOCKS = threading.local()


@contextmanager
def locked_saved_state(path, schema=None, environ=None):
    """Serialize read/check/replace updates to a shared deploy-state.json path."""
    target = _assert_no_symlink_path(path, environ=environ)
    missing = []
    probe = target.parent
    while not probe.exists() and probe != probe.parent:
        missing.append(probe)
        probe = probe.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
            os.chmod(directory, 0o700)
        except FileExistsError:
            pass
    lock_target = _assert_no_symlink_path(target.parent / (target.name + ".lock"), environ=environ)
    lock_key = os.path.realpath(lock_target)
    held = getattr(_HELD_STATE_LOCKS, "keys", None)
    if held is None:
        held = set()
        _HELD_STATE_LOCKS.keys = held
    if lock_key in held:
        yield target
        return
    with _STATE_LOCK_GUARD:
        tlock = _STATE_THREAD_LOCKS.get(lock_key)
        if tlock is None:
            tlock = threading.Lock()
            _STATE_THREAD_LOCKS[lock_key] = tlock
    with tlock:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            lock_fd = os.open(lock_target, flags, 0o600)
        except OSError as exc:
            raise ConfigError("UNSAFE_PATH", "Refusing to lock state through an unsafe path.") from exc
        try:
            st = os.fstat(lock_fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                raise ConfigError("UNSAFE_PATH", "Refusing an untrusted state lock file.")
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            held.add(lock_key)
            try:
                yield target
            finally:
                held.discard(lock_key)
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def save_state(state, path, schema=None, environ=None):
    options = metadata(schema)
    target = _assert_no_symlink_path(path, environ=environ)
    persisted = persistent_state(state, schema=options)
    check_state = _blank_state(schema=options)
    apply_mapping(check_state, persisted, "saved", schema=options, environ=environ)
    derive_env = {"HOME": "/"}
    if "deployment.deploy_dir" in options and isinstance(environ, dict) and isinstance(environ.get("HOME"), str) and environ["HOME"]:
        try:
            coerce_value("deployment.deploy_dir", "~/.mega2", schema=options, environ={"HOME": environ["HOME"]})
            derive_env = {"HOME": environ["HOME"]}
        except ConfigError:
            pass
    derive_values(check_state, schema=options, environ=derive_env, require_external_secrets=False)
    document = {"schema_version": 1, "values": persisted}
    payload = json_bytes(document)
    with locked_saved_state(target, schema=options, environ=environ):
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
    canonicalized = {}
    for key, value in values.items():
        canon = DEPRECATED_KEY_ALIASES.get(key, key)
        if canon not in options or not options[canon]["persist"]:
            raise ConfigError("UNKNOWN_SAVED_OPTION", "Saved state contains an undeclared or nonpersistent key.", key)
        if canon in canonicalized:
            raise ConfigError("DUPLICATE_CONFIG_KEY", f"Saved state contains duplicate key or alias {key!r}.", canon)
        coerce_value(canon, value, schema=options, environ=environ)
        canonicalized[canon] = value
    return canonicalized


# ---------------------------------------------------------------------------
# DL-04: six-layer state assembly (defaults < saved < config < env < cli < tui).
# The external `--config` file parser and `--set`/`--unset` live in DL-05's
# `config_loader.py`; DL-04 only resolves explicit mappings already in hand.
# ---------------------------------------------------------------------------


def environment_values(environ):
    """Validate and map the 19 legacy `usage()` environment variables onto their schema keys.

    Empty ``${VAR:-}`` fallback variables fall back to their default while the
    ``${VAR+x}`` variables (``env_empty="explicit"``) keep an explicit empty value;
    ``NO_COLOR`` sets ``True`` when non-empty and falls back to default when empty,
    matching `-z "${NO_COLOR:-}"`.
    """
    result = {}
    for variable, key in LEGACY_ENV_ALIASES.items():
        if variable not in environ:
            continue
        raw = environ[variable]
        if variable == "NO_COLOR":
            if raw == "":
                continue
            _reject_control(key, raw)
            _validate_utf8_string(key, raw)
            result[key] = True
            continue
        if raw == "" and OPTIONS[key].get("env_empty") != "explicit":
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


def load_state(saved_path=None, environ=None, config_values=None, cli_values=None, tui_values=None,
               *, require_external_secrets=True):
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
    return derive_values(state, environ=env, require_external_secrets=require_external_secrets)


# ---------------------------------------------------------------------------
# DL-42: legacy alias validators (declarative contract; the CLI maps raw env
# values through `environment_values` and coerces them with the supplied environ).
# ---------------------------------------------------------------------------


def _legacy_validate(variable):
    key = LEGACY_ENV_ALIASES[variable]

    def validate(value):
        if variable == "NO_COLOR":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                _reject_control(key, value)
                _validate_utf8_string(key, value)
                return value != ""
            raise ConfigError("INVALID_VALUE", "Expected a string or boolean for NO_COLOR.", key)
        return coerce_value(key, value, schema=OPTIONS)

    return validate


LEGACY_ENV_VALIDATORS = {name: _legacy_validate(name) for name in LEGACY_ENV_ALIASES}
VALID_LEGACY_ENV = {
    "MEGA2_DEPLOY_LANG": "zh",
    "NO_COLOR": "1",
    "MEGA2_COMPOSE_REF": "main",
    "MEGA2_COMPOSE_BASE_URL": "https://example.test/mega2",
    "MEGA2_DEPLOY_DIR": "/tmp/m2-valid",
    "MEGA2_DEPLOY_PULL_POLICY": "always",
    "MEGA2_DATA_DIR": "/tmp/m2-data",
    "MEGA2_RUSTFS_DIR": "/tmp/m2-rustfs",
    "MEGA2_POSTGRES_DIR": "/tmp/m2-postgres",
    "MEGA2_REDIS_DIR": "/tmp/m2-redis",
    "MEGA2_MEGA2_DATA_DIR": "/tmp/m2-mega2",
    "MEGA2_TEST_ACCOUNT": "true",
    "MEGA2_TEST_USER": "tester",
    "MEGA2_TEST_EMAIL": "tester@mega2.local",
    "MEGA2_TEST_PASSWORD": "password123",
    "MEGA2_TEST_SSH_PUBKEY": "",
    "MEGA2_SSH_ENABLED": "false",
    "MEGA2_SSH_PORT": "2222",
    "MEGA2_OCI_MAX_LAYER_SIZE": "1G",
}


# ---------------------------------------------------------------------------
# DL-06: pre-manifest project scope constants.
# ---------------------------------------------------------------------------
AUTHORITY_SCHEMA = 0
SCOPE_LABELS = ("com.mega2.project", "com.mega2.authority_root")
FORBIDDEN_LABELS = (
    "com.mega2.deployment_id",
    "authority_schema",
    "com.mega2.authority_schema",
)
BIND_ROLES = ("postgres", "redis", "rustfs", "mega2")
BIND_KEYS = {
    "postgres": "paths.postgres_dir",
    "redis": "paths.redis_dir",
    "rustfs": "paths.rustfs_dir",
    "mega2": "paths.mega2_data_dir",
}
DEFAULT_PROJECT = "mega2"

# ---------------------------------------------------------------------------
# DL-43: macOS OrbStack project-scoped .orb.local:9000 routing constants.
# ---------------------------------------------------------------------------
MACOS_RUSTFS_INTERNAL_PORT = 9000
MACOS_ORB_LABEL_MAX = 63


def rustfs_container_name(project=None):
    """Return the external RustFS container name for the given logical project."""
    clean = DEFAULT_PROJECT if project is None else project
    if not isinstance(clean, str):
        raise ConfigError("INVALID_VALUE", "expected a safe logical project name", "deployment.project_name")
    _reject_control("deployment.project_name", clean)
    _validate_utf8_string("deployment.project_name", clean)
    if not PROJECT_RE.fullmatch(clean):
        raise ConfigError("INVALID_VALUE", "expected a safe logical project name", "deployment.project_name")
    if clean == DEFAULT_PROJECT:
        return "mega2-rustfs"
    return f"{clean}-rustfs"


def validate_macos_orb_project(project=None):
    """Validate that {project}-rustfs fits within the 63-byte DNS label limit for .orb.local."""
    container = rustfs_container_name(project)
    if len(container.encode("utf-8")) > MACOS_ORB_LABEL_MAX:
        raise ConfigError(
            "INVALID_VALUE",
            f"macOS OrbStack RustFS container name {container!r} exceeds the {MACOS_ORB_LABEL_MAX}-byte DNS label limit; choose a project name of at most {MACOS_ORB_LABEL_MAX - len('-rustfs')} characters.",
            "deployment.project_name",
        )
    return container


def macos_orb_s3_endpoint(project=None, path=""):
    """Return the macOS OrbStack S3 endpoint URL keeping internal container port 9000."""
    container = validate_macos_orb_project(project)
    suffix = str(path or "")
    if suffix and not suffix.startswith("/"):
        suffix = "/" + suffix
    return f"http://{container}.orb.local:{MACOS_RUSTFS_INTERNAL_PORT}{suffix}"


# ---------------------------------------------------------------------------
# DL-25: 11-role port schema registry, bind-interface metadata, and static
# active (bind_ip, port) collision validation.
# ---------------------------------------------------------------------------

PORT_ROLE_KEYS = (
    "ports.mega2_http",
    "ports.mega2_ssh",
    "ports.web",
    "ports.collab",
    "ports.postgres",
    "ports.redis",
    "ports.rustfs_api",
    "ports.rustfs_console",
    "ports.gateway_web",
    "ports.gateway_git",
    "ports.gateway_object",
    "ports.gateway_ssh",
)

PORT_ROLES = {
    "ports.mega2_http": {
        "key": "ports.mega2_http",
        "role": "mega2_http",
        "service": "mega2",
        "protocol": "http",
        "default_host_port": 9000,
        "container_port": 8000,
        "container_port_matches_host": False,
        "linux_host_network": True,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["local", "external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.mega2_ssh": {
        "key": "ports.mega2_ssh",
        "role": "mega2_ssh",
        "service": "mega2",
        "protocol": "ssh",
        "default_host_port": 2222,
        "external_default_host_port": 12222,
        "container_port": 2222,
        "container_port_matches_host": False,
        "linux_host_network": True,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["local", "external"],
        "requires_ssh": True,
        "ssh_role": "internal",
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.web": {
        "key": "ports.web",
        "role": "web",
        "service": "megaui-next",
        "protocol": "http",
        "default_host_port": 7001,
        "container_port": 7001,
        "container_port_matches_host": False,
        "linux_host_network": True,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui"],
        "scopes": ["local", "external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.collab": {
        "key": "ports.collab",
        "role": "collab",
        "service": "megaui-collab",
        "protocol": "ws",
        "default_host_port": 7002,
        "container_port": 7002,
        "container_port_matches_host": False,
        "linux_host_network": True,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui"],
        "scopes": ["local", "external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.postgres": {
        "key": "ports.postgres",
        "role": "postgres",
        "service": "postgres",
        "protocol": "postgres",
        "default_host_port": 15433,
        "container_port": 5432,
        "container_port_matches_host": False,
        "linux_host_network": False,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["local", "external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": False},
    },
    "ports.redis": {
        "key": "ports.redis",
        "role": "redis",
        "service": "redis",
        "protocol": "redis",
        "default_host_port": 16380,
        "container_port": 6379,
        "container_port_matches_host": False,
        "linux_host_network": False,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["local", "external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": False},
    },
    "ports.rustfs_api": {
        "key": "ports.rustfs_api",
        "role": "rustfs_api",
        "service": "rustfs",
        "protocol": "http",
        "default_host_port": 29000,
        "container_port": 9000,
        "container_port_matches_host": False,
        "linux_host_network": False,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["local", "external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": False},
    },
    "ports.rustfs_console": {
        "key": "ports.rustfs_console",
        "role": "rustfs_console",
        "service": "rustfs",
        "protocol": "http",
        "default_host_port": 29001,
        "container_port": 9001,
        "container_port_matches_host": False,
        "linux_host_network": False,
        "bind_interface": "loopback",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["local"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": False, "macos": False},
    },
    "ports.gateway_web": {
        "key": "ports.gateway_web",
        "role": "gateway_web",
        "service": "nginx",
        "protocol": "https",
        "default_host_port": 8443,
        "container_port": 8443,
        "container_port_matches_host": True,
        "linux_host_network": True,
        "bind_interface": "access.bind_ip",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback", "lan", "all"],
        "modes": ["megaui"],
        "scopes": ["external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.gateway_git": {
        "key": "ports.gateway_git",
        "role": "gateway_git",
        "service": "nginx",
        "protocol": "https",
        "default_host_port": 9443,
        "container_port": 9443,
        "container_port_matches_host": True,
        "linux_host_network": True,
        "bind_interface": "access.bind_ip",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback", "lan", "all"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.gateway_object": {
        "key": "ports.gateway_object",
        "role": "gateway_object",
        "service": "nginx",
        "protocol": "https",
        "default_host_port": 10443,
        "container_port": 10443,
        "container_port_matches_host": True,
        "linux_host_network": True,
        "bind_interface": "access.bind_ip",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback", "lan", "all"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["external"],
        "requires_ssh": False,
        "ssh_role": None,
        "publish_by_default": {"linux": True, "macos": True},
    },
    "ports.gateway_ssh": {
        "key": "ports.gateway_ssh",
        "role": "gateway_ssh",
        "service": "nginx",
        "protocol": "ssh",
        "default_host_port": 2222,
        "container_port": 2222,
        "container_port_matches_host": True,
        "linux_host_network": True,
        "bind_interface": "access.bind_ip",
        "default_bind_ip": "127.0.0.1",
        "allowed_bind_scopes": ["loopback", "lan", "all"],
        "modes": ["megaui", "storage-only"],
        "scopes": ["external"],
        "requires_ssh": True,
        "ssh_role": "gateway",
        "publish_by_default": {"linux": True, "macos": True},
    },
}

PORT_DERIVED_URL_DEPS = {
    "ports.mega2_http": ("mega2.public_url",),
    "ports.mega2_ssh": (),
    "ports.web": ("megaui.app_url", "megaui.auth_url", "megaui.trusted_origins"),
    "ports.collab": ("megaui.collab_url", "megaui.collab_public_url"),
    "ports.postgres": (),
    "ports.redis": (),
    "ports.rustfs_api": ("mega2.object_storage_url",),
    "ports.rustfs_console": (),
    "ports.gateway_web": ("gateway.web_url",),
    "ports.gateway_git": ("gateway.git_url",),
    "ports.gateway_object": ("gateway.object_url", "mega2.object_storage_url"),
    "ports.gateway_ssh": (),
}

HOST_DERIVED_URL_KEYS = (
    "mega2.public_url",
    "mega2.object_storage_url",
    "megaui.app_url",
    "megaui.auth_url",
    "megaui.collab_url",
    "megaui.collab_public_url",
    "gateway.web_url",
    "gateway.git_url",
    "gateway.object_url",
)

for _port_key, _port_spec in PORT_ROLES.items():
    _port_spec["dependent_urls"] = list(PORT_DERIVED_URL_DEPS[_port_key])
    OPTIONS[_port_key]["port_role"] = copy.deepcopy(_port_spec)

_PROVENANCE_RANK = {name: idx for idx, name in enumerate(PRECEDENCE)}
_PROVENANCE_RANK["secret-file"] = _PROVENANCE_RANK["cli"]
_PROVENANCE_RANK["secret-fd"] = _PROVENANCE_RANK["cli"]


def _effective_ssh_port(state, canonical_key, legacy_key="ssh.port", default_port=None):
    """Resolve explicit SSH port between canonical key and legacy `ssh.port` alias."""
    values = state["values"]
    value_states = state["value_states"]
    provenance = state["provenance"]
    canon_explicit = value_states.get(canonical_key) == "explicit"
    legacy_explicit = value_states.get(legacy_key) == "explicit"
    if canon_explicit:
        if not legacy_explicit:
            return values[canonical_key]
        c_rank = _PROVENANCE_RANK.get(provenance.get(canonical_key, "default"), 0)
        l_rank = _PROVENANCE_RANK.get(provenance.get(legacy_key, "default"), 0)
        if c_rank >= l_rank:
            return values[canonical_key]
        return values[legacy_key]
    if legacy_explicit:
        return values[legacy_key]
    return values[canonical_key] if default_port is None else default_port


def resolve_port_bindings(state, schema=None):
    """Resolve all declared port roles with bind IPs, ports, transports, and activation flags."""
    options = metadata(schema)
    values = state.get("values") or {}
    value_states = state.get("value_states") or {}

    platform = coerce_value("deployment.platform", values.get("deployment.platform"), schema=options)
    mode = coerce_value("deployment.mode", values.get("deployment.mode"), schema=options)
    scope = coerce_value("access.scope", values.get("access.scope"), schema=options)
    bind_ip_raw = coerce_value("access.bind_ip", values.get("access.bind_ip"), schema=options)
    bind_ip = str(ipaddress.IPv4Address(bind_ip_raw))
    ssh_enabled = bool(coerce_value("ssh.enabled", values.get("ssh.enabled"), schema=options))
    if "ssh.port" in options and values.get("ssh.port") is not None:
        coerce_value("ssh.port", values.get("ssh.port"), schema=options)
    db_mode = (
        coerce_value("database.mode", values.get("database.mode", "local"), schema=options)
        if "database.mode" in options
        else "local"
    )
    for key in PORT_ROLE_KEYS:
        coerce_value(key, values.get(key), schema=options)

    eff_gateway_ssh = _effective_ssh_port(state, "ports.gateway_ssh")
    bindings = []
    for key in PORT_ROLE_KEYS:
        spec = PORT_ROLES[key]
        is_explicit = value_states.get(key) == "explicit"
        if key == "ports.gateway_ssh" and scope == "external" and value_states.get("ssh.port") == "explicit":
            is_explicit = True
        if key == "ports.mega2_ssh" and scope == "local" and value_states.get("ssh.port") == "explicit":
            is_explicit = True

        mode_match = mode in spec["modes"]
        scope_match = scope in spec["scopes"]
        ssh_match = (not spec["requires_ssh"]) or ssh_enabled
        db_match = not (key == "ports.postgres" and db_mode == "external")
        published = bool(spec["publish_by_default"][platform] or is_explicit)
        active = bool(mode_match and scope_match and ssh_match and db_match and published)

        role_bind_ip = "127.0.0.1" if spec["bind_interface"] == "loopback" else bind_ip

        if key == "ports.gateway_ssh":
            host_port = eff_gateway_ssh
        elif key == "ports.mega2_ssh":
            if scope == "local":
                host_port = _effective_ssh_port(state, "ports.mega2_ssh")
            elif value_states.get("ports.mega2_ssh") == "explicit":
                host_port = values["ports.mega2_ssh"]
            else:
                host_port = 12223 if eff_gateway_ssh == 12222 else spec.get("external_default_host_port", 12222)
        else:
            host_port = values[key]

        host_port = int(host_port)
        if spec["container_port_matches_host"] or (platform == "linux" and spec["linux_host_network"]):
            container_port = host_port
        else:
            container_port = int(spec["container_port"])
        transport = "host-network" if (platform == "linux" and spec["linux_host_network"]) else "published"

        bindings.append(
            {
                "key": key,
                "role": spec["role"],
                "service": spec["service"],
                "protocol": spec["protocol"],
                "bind_ip": role_bind_ip,
                "host_port": host_port,
                "container_port": container_port,
                "transport": transport,
                "active": active,
                "explicit": is_explicit,
                "ssh_role": spec["ssh_role"],
            }
        )
    return bindings


def validate_port_bindings(state, schema=None, active_roles=None):
    """Reject duplicate or wildcard-overlapping host (bind_ip, port) assignments among active roles."""
    bindings = resolve_port_bindings(state, schema=schema)
    if active_roles is not None:
        active_set = set()
        for key in active_roles:
            if key not in PORT_ROLE_KEYS:
                raise ConfigError(
                    "INVALID_VALUE",
                    f"Unsupported active port role: {key!r}.",
                    key=key if isinstance(key, str) else None,
                )
            active_set.add(key)
        for b in bindings:
            b["active"] = bool(b["active"] and b["key"] in active_set)
    active = [b for b in bindings if b["active"]]
    by_port = {}
    for binding in active:
        by_port.setdefault(binding["host_port"], []).append(binding)

    conflicts = []
    for port in sorted(by_port):
        group = by_port[port]
        if len(group) < 2:
            continue
        adj = {b["key"]: set() for b in group}
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                if a["bind_ip"] == b["bind_ip"] or a["bind_ip"] == "0.0.0.0" or b["bind_ip"] == "0.0.0.0":
                    adj[a["key"]].add(b["key"])
                    adj[b["key"]].add(a["key"])
        seen = set()
        for b in group:
            start = b["key"]
            if start in seen or not adj[start]:
                continue
            comp = []
            stack = [start]
            while stack:
                cur = stack.pop()
                if cur in seen:
                    continue
                seen.add(cur)
                comp.append(cur)
                for nxt in adj[cur]:
                    if nxt not in seen:
                        stack.append(nxt)
            comp_sorted = [k for k in PORT_ROLE_KEYS if k in set(comp)]
            bind_ips = sorted({item["bind_ip"] for item in group if item["key"] in set(comp_sorted)})
            conflicts.append({"port": port, "keys": comp_sorted, "bind_ips": bind_ips})

    if conflicts:
        parts = []
        for item in conflicts:
            ips_text = ", ".join(item["bind_ips"])
            keys_text = " vs ".join(item["keys"])
            parts.append(f"{keys_text} on port {item['port']} ({ips_text})")
        first_key = conflicts[0]["keys"][0]
        raise ConfigError(
            "PORT_CONFLICT",
            "Active port role conflict: " + "; ".join(parts) + ".",
            key=first_key,
            details={"conflicts": conflicts},
        )
    return bindings


def _normalize_changed_port_keys(changed_ports, state):
    if isinstance(changed_ports, (str, bytes)):
        raise ConfigError("INVALID_VALUE", "changed_ports must be a collection of port keys.")
    scope = (state.get("values") or {}).get("access.scope") or "local"
    canonical_list = []
    seen = set()
    for raw_key in changed_ports:
        if raw_key == "ssh.port":
            canon = "ports.gateway_ssh" if scope == "external" else "ports.mega2_ssh"
        elif raw_key in PORT_ROLE_KEYS:
            canon = raw_key
        else:
            raise ConfigError("INVALID_VALUE", f"Unsupported port key for URL recomputation: {raw_key!r}.", key=raw_key if isinstance(raw_key, str) else None)
        if canon not in seen:
            seen.add(canon)
            canonical_list.append(canon)
    return [key for key in PORT_ROLE_KEYS if key in seen]


def recompute_port_dependent_urls(state, changed_ports, *, include_host_urls=False, schema=None, environ=None):
    """Recompute `auto` derived URLs depending on `changed_ports` (and optionally effective host), preserving explicit fields."""
    options = metadata(schema)
    sorted_changed = _normalize_changed_port_keys(changed_ports, state)
    affected_keys = []
    seen_urls = set()
    for port_key in sorted_changed:
        for url_key in PORT_DERIVED_URL_DEPS.get(port_key, ()):
            if url_key not in seen_urls:
                seen_urls.add(url_key)
                affected_keys.append(url_key)
    if include_host_urls:
        for url_key in HOST_DERIVED_URL_KEYS:
            if url_key not in seen_urls:
                seen_urls.add(url_key)
                affected_keys.append(url_key)

    values = state.setdefault("values", {})
    value_states = state.setdefault("value_states", {})
    provenance = state.setdefault("provenance", {})

    recomputed = {}
    preserved_explicit = []
    unchanged = []
    for url_key in affected_keys:
        if url_key not in options or "derive" not in options[url_key]:
            continue
        if value_states.get(url_key) in ("explicit", "explicit-empty"):
            preserved_explicit.append(url_key)
            continue
        old_val = values.get(url_key)
        new_val = _derived_value(url_key, options[url_key]["derive"], values, schema=options, environ=environ)
        values[url_key] = new_val
        value_states[url_key] = "auto"
        provenance[url_key] = "default"
        if new_val != old_val:
            recomputed[url_key] = {"old": old_val, "new": new_val}
        else:
            unchanged.append(url_key)

    return {
        "changed_ports": sorted_changed,
        "recomputed": recomputed,
        "preserved_explicit": preserved_explicit,
        "unchanged": unchanged,
    }


def apply_port_updates(state, port_updates, *, provenance="cli", schema=None, environ=None):
    """Atomically apply port updates, validate active bindings, and recompute dependent `auto` URLs."""
    options = metadata(schema)
    if not isinstance(port_updates, dict):
        raise ConfigError("INVALID_VALUE", "port_updates must be a mapping of port keys to ports.")
    if provenance not in PROVENANCE or provenance == "default":
        raise ConfigError("INVALID_PROVENANCE", "A winning input source is required.")
    target_rank = _PROVENANCE_RANK.get(provenance, 0)
    scope = (state.get("values") or {}).get("access.scope") or "local"
    active_ssh_key = "ports.gateway_ssh" if scope == "external" else "ports.mega2_ssh"
    canonical_updates = {}
    for port_key, new_port in port_updates.items():
        if port_key not in PORT_ROLE_KEYS and port_key != "ssh.port":
            raise ConfigError("INVALID_VALUE", f"Unsupported port option key: {port_key!r}.", key=port_key if isinstance(port_key, str) else None)
        canon = active_ssh_key if port_key == "ssh.port" else port_key
        if canon in canonical_updates and str(canonical_updates[canon]) != str(new_port):
            raise ConfigError("INVALID_VALUE", f"Conflicting SSH port updates for {canon}.", key=canon)
        canonical_updates[canon] = new_port

    candidate = copy.deepcopy(state)
    cand_vstates = candidate.get("value_states") or {}
    cand_prov = candidate.get("provenance") or {}
    for port_key in canonical_updates:
        if cand_vstates.get(port_key) == "explicit":
            existing_prov = cand_prov.get(port_key, "default")
            if _PROVENANCE_RANK.get(existing_prov, 0) > target_rank:
                raise ConfigError(
                    "INVALID_PROVENANCE",
                    f"Cannot override higher-precedence {port_key} ({existing_prov}) with lower provenance {provenance}.",
                    key=port_key,
                )
    if active_ssh_key in canonical_updates and cand_vstates.get("ssh.port") == "explicit":
        legacy_prov = cand_prov.get("ssh.port", "default")
        if _PROVENANCE_RANK.get(legacy_prov, 0) > target_rank:
            raise ConfigError(
                "INVALID_PROVENANCE",
                f"Cannot override higher-precedence ssh.port ({legacy_prov}) with lower provenance {provenance} on {active_ssh_key}.",
                key=active_ssh_key,
            )
    for port_key, new_port in canonical_updates.items():
        apply_value(candidate, port_key, new_port, provenance, schema=options, environ=environ)
    if active_ssh_key in canonical_updates and cand_vstates.get("ssh.port") == "explicit":
        reset_value(candidate, "ssh.port", schema=options)
    bindings = validate_port_bindings(candidate, schema=options)
    eff_ports = {b["key"]: b["host_port"] for b in bindings}
    for port_key, expected_port in canonical_updates.items():
        coerced_port = int(candidate["values"][port_key])
        if eff_ports.get(port_key) != coerced_port:
            raise ConfigError(
                "PORT_CONFLICT",
                f"Effective binding for {port_key} resolved to {eff_ports.get(port_key)} instead of {coerced_port}.",
                key=port_key,
            )
    report = recompute_port_dependent_urls(candidate, list(canonical_updates.keys()), schema=options, environ=environ)
    return candidate, report


# ---------------------------------------------------------------------------
# DL-26: nine image keys extracted from the four trusted root Compose files,
# OCI tag validation, and restart policy resolution.
# ---------------------------------------------------------------------------

ROOT_COMPOSE_NAMES = (
    "linux-megaui-compose.yml",
    "linux-storage-only-compose.yml",
    "macos-orbstack-megaui-compose.yml",
    "macos-orbstack-storage-only-compose.yml",
)
SERVICE_IMAGE_KEYS = (
    ("mega2", "images.mega2"),
    ("postgres", "images.postgres"),
    ("redis", "images.redis"),
    ("rustfs", "images.rustfs"),
    ("rustfs-init", "images.rustfs_init"),
    ("megaui-next", "images.megaui_next"),
    ("megaui-collab", "images.megaui_collab"),
    ("website-db-init", "images.website_db_init"),
    ("x-mega-gateway", "images.nginx"),
)
IMAGE_KEYS = tuple(key for _service, key in SERVICE_IMAGE_KEYS)
_IMAGE_DEFAULT = re.compile(r"^\$\{[A-Za-z0-9_]+:-(.+)\}$")
_ROOT_IMAGE_DEFAULTS = {
    "mega2": "genedna/mega2:latest",
    "postgres": "postgres:18.7-alpine3.24",
    "redis": "redis:8.10.1-alpine3.23",
    "rustfs": "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c",
    "rustfs-init": "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a",
    "megaui-next": "genedna/megaui:latest",
    "megaui-collab": "genedna/megaui-collab:latest",
    "website-db-init": "genedna/megaui-db-init:latest",
    "x-mega-gateway": "nginx:stable-alpine",
}


def normalize_image(raw):
    text = raw.strip().strip("'\"").strip()
    match = _IMAGE_DEFAULT.fullmatch(text)
    if match:
        return match.group(1)
    return text


def parse_compose_images(text):
    images = {}
    section = None
    current = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        line = raw.strip()
        if indent == 0 and line.endswith(":"):
            section = line[:-1]
            current = section if section == "x-mega-gateway" else None
            continue
        if section == "services" and indent == 2 and line.endswith(":"):
            current = line[:-1]
            continue
        if current and line.startswith("image:"):
            images[current] = normalize_image(line.split(":", 1)[1])
    return images


def _trusted_source_repo_root():
    """Return the real repository root only when this module is loaded from source.

    Extracted installer runtimes unpack to ``$TMPDIR/.../deploy_local/py/`` and
    must not inherit Compose templates from arbitrary TMPDIR ancestors.
    """
    raw_file = globals().get("__file__")
    if not raw_file:
        return None
    here = Path(raw_file).resolve()
    if here.name != "options_schema.py":
        return None
    py_dir = here.parent
    deploy_dir = py_dir.parent
    scripts_dir = deploy_dir.parent
    if py_dir.name != "py" or deploy_dir.name != "deploy_local" or scripts_dir.name != "scripts":
        return None
    repo = scripts_dir.parent
    if all((repo / name).is_file() for name in ROOT_COMPOSE_NAMES):
        return repo
    return None


def load_root_images(root=None):
    """Extract and drift-check the 9 service images from trusted root Compose files."""
    if root is None:
        repo = _trusted_source_repo_root()
        if repo is None:
            return dict(_ROOT_IMAGE_DEFAULTS)
        base = repo
    else:
        base = Path(root)
    merged = {}
    for name in ROOT_COMPOSE_NAMES:
        found = parse_compose_images((base / name).read_text(encoding="utf-8"))
        for service, image in found.items():
            previous = merged.get(service)
            if previous is not None and previous != image:
                raise RuntimeError(f"image drift for {service} in {name}")
            merged[service] = image
    missing = [service for service, _key in SERVICE_IMAGE_KEYS if service not in merged]
    if missing:
        raise RuntimeError("missing root images: " + ", ".join(missing))
    return merged


def resolve_restart_policy(state, schema=None):
    """Resolve effective restart policy across `runtime.restart_policy` and legacy `images.restart_policy`."""
    options = metadata(schema)
    if not isinstance(state, dict) or not isinstance(state.get("values"), dict):
        raise ConfigError("INVALID_SAVED_STATE", "State is missing values mapping.")
    values = state["values"]
    value_states = state.get("value_states") if isinstance(state.get("value_states"), dict) else {}
    provenance = state.get("provenance") if isinstance(state.get("provenance"), dict) else {}
    if "runtime.restart_policy" not in values or values["runtime.restart_policy"] is None:
        raise ConfigError(
            "INVALID_SAVED_STATE",
            "State is missing required key 'runtime.restart_policy'.",
            key="runtime.restart_policy",
        )
    canon_val = coerce_value("runtime.restart_policy", values["runtime.restart_policy"], schema=options)
    canon_explicit = value_states.get("runtime.restart_policy") == "explicit"
    legacy_raw = values.get("images.restart_policy")
    legacy_explicit = value_states.get("images.restart_policy") == "explicit" and legacy_raw is not None
    if legacy_explicit:
        legacy_val = coerce_value("images.restart_policy", legacy_raw, schema=options)
        if not canon_explicit:
            return legacy_val
        c_rank = _PROVENANCE_RANK.get(provenance.get("runtime.restart_policy", "default"), 0)
        l_rank = _PROVENANCE_RANK.get(provenance.get("images.restart_policy", "default"), 0)
        if l_rank > c_rank:
            return legacy_val
    return canon_val


ROOT_IMAGES = load_root_images()
for _service, _key in SERVICE_IMAGE_KEYS:
    OPTIONS[_key]["default"] = ROOT_IMAGES[_service]
OPTIONS["images.megaui"]["default"] = ROOT_IMAGES["megaui-next"]
OPTIONS["images.megaui_db_init"]["default"] = ROOT_IMAGES["website-db-init"]
OPTIONS["images.gateway"]["default"] = ROOT_IMAGES["x-mega-gateway"]

# DL-07: project credentials.
for _dl07_key in (
    "database.password",
    "secrets.admin_token",
    "secrets.collab_token",
    "secrets.mail_token",
):
    OPTIONS[_dl07_key] = {
        "type": "string",
        "default": None,
        "description": "Private project credential.",
        "secret": True,
        "persist": False,
        "aliases": [],
    }

# DL-27: external PostgreSQL topology and DSN declarations.
OPTIONS["database.mode"] = _option(
    "enum",
    "local",
    "PostgreSQL topology.",
    choices=["local", "external"],
)
OPTIONS["database.external_db_init_admin_url"] = _option(
    "dsn",
    None,
    "Website database creation only.",
    secret=True,
    persist=False,
)
OPTIONS["database.external_prebuilt"] = _option(
    "boolean",
    False,
    "Use prebuilt website databases.",
)
OPTIONS["database.sslmode"] = _option(
    "enum",
    None,
    "Default SSL mode for external PostgreSQL.",
    choices=["disable", "allow", "prefer", "require", "verify-ca", "verify-full"],
)
OPTIONS["database.external_admin_url"]["required_external"] = True
