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
    resets = state.get("_dl08_explicit_resets")
    if isinstance(resets, set):
        resets.discard(canonical)
    _sync_deprecated_aliases(state, schema=options)


def reset_value(state, key, schema=None, *, record_explicit_reset=True):
    options = metadata(schema)
    canonical = DEPRECATED_KEY_ALIASES.get(key, key)
    if canonical not in options:
        raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
    spec = options[canonical]
    state["values"][canonical] = copy.deepcopy(spec["default"])
    state["value_states"][canonical] = "auto" if "derive" in spec or spec["default"] is not None else "unset"
    state["provenance"][canonical] = "default"
    if record_explicit_reset:
        resets = state.get("_dl08_explicit_resets")
        if isinstance(resets, set):
            resets.add(canonical)
        else:
            state["_dl08_explicit_resets"] = {canonical}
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
        if (
            key == FEISHU_ENABLED
            and state["values"].get("deployment.mode") != "megaui"
            and value
            and (state.get("provenance") or {}).get(key) not in ("cli", "config", "tui", "secret-file", "secret-fd")
        ):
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
    vstates = state.get("value_states") or {}
    provenance = state.get("provenance") or {}
    art_explicit = vstates.get("artifacts.enabled") == "explicit" and provenance.get("artifacts.enabled") not in (None, "default")
    feat_explicit = vstates.get("features.artifacts_enabled") == "explicit" and provenance.get("features.artifacts_enabled") not in (None, "default")
    if "artifacts.enabled" in result or "features.artifacts_enabled" in result or art_explicit or feat_explicit:
        art_rank = _PROVENANCE_RANK.get(provenance.get("artifacts.enabled", "default"), 0)
        feat_rank = _PROVENANCE_RANK.get(provenance.get("features.artifacts_enabled", "default"), 0)
        if feat_explicit and (not art_explicit or feat_rank > art_rank):
            result["artifacts.enabled"] = bool(state["values"].get("features.artifacts_enabled"))
        elif "artifacts.enabled" in result or art_explicit:
            result["artifacts.enabled"] = bool(state["values"].get("artifacts.enabled", True))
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
        nullable = spec["default"] is None and key != TRACES_SERVER_ID
        jtype = _json_type(spec)
        leaf = {
            "type": [jtype, "null"] if nullable else jtype,
            "description": spec["description"],
            "x-secret": spec["secret"],
            "x-persist": spec["persist"],
        }
        if key != TRACES_SERVER_ID or spec["default"] is not None:
            leaf["default"] = spec["default"]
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


def _assert_no_symlink_path(path, environ=None, *, label="state", key=None):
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
            raise ConfigError("UNSAFE_PATH", f"Refusing to access {label} through a symlink.", key)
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
        while True:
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
                try:
                    st_live = os.lstat(lock_target)
                except FileNotFoundError:
                    st_live = None
                if st_live is None or st_live.st_dev != st.st_dev or st_live.st_ino != st.st_ino:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    continue
                held.add(lock_key)
                try:
                    yield target
                finally:
                    held.discard(lock_key)
                    if not os.path.lexists(target):
                        try:
                            st_cur = os.lstat(lock_target)
                            if st_cur.st_dev == st.st_dev and st_cur.st_ino == st.st_ino:
                                os.unlink(lock_target)
                        except FileNotFoundError:
                            pass
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                break
            finally:
                os.close(lock_fd)


def _dl08_atomic_write_file_bytes(target_path, payload, mode=0o600, *, on_replaced=None):
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Match the short sibling name budget used by Compose path preflight.
    fd, temporary = tempfile.mkstemp(prefix=".m2t.", dir=target.parent)
    replaced = False
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        replaced = True
        if on_replaced is not None:
            on_replaced()
        directory_fd = os.open(target.parent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException:
        if not replaced:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
        raise


def _dl08_read_regular_file_bytes(target):
    """Read bytes from an existing regular, non-symlink state file."""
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
        with os.fdopen(fd, "rb") as handle:
            fd_owned = True
            return handle.read()
    except BaseException:
        if not fd_owned:
            os.close(fd)
        raise


def _dl08_atomic_write_bytes(target_path, payload, mode=0o600, *, on_replaced=None):
    return _dl08_atomic_write_file_bytes(target_path, payload, mode=mode, on_replaced=on_replaced)


_DL08_TRACES_GEN_FILENAME = ".dl08-traces-gen"


def _dl08_traces_gen_path(saved_path, environ=None):
    target = _assert_no_symlink_path(saved_path, environ=environ)
    return _assert_no_symlink_path(target.parent / _DL08_TRACES_GEN_FILENAME, environ=environ)


def _dl08_read_traces_gen_bytes(saved_path, environ=None):
    """Read (gen_int, pre_bytes_or_None) from the sibling traces generation sidecar under lock."""
    gen_path = _dl08_traces_gen_path(saved_path, environ=environ)
    if not os.path.lexists(gen_path):
        return 0, None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(gen_path, flags)
    except OSError as exc:
        raise ConfigError("UNSAFE_PATH", "Refusing to read traces generation through an unsafe path.") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ConfigError("UNSAFE_PATH", "Refusing to read traces generation from a non-regular file.")
        raw = os.read(fd, 65)
    finally:
        os.close(fd)
    if len(raw) > 64:
        raise ConfigError(
            "INVALID_SAVED_STATE",
            "Invalid traces generation sidecar (.dl08-traces-gen); delete it after verifying no deploy is active to recover.",
        )
    try:
        text = raw.decode("utf-8", errors="strict").strip()
        val = int(text, 10)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ConfigError(
            "INVALID_SAVED_STATE",
            "Invalid traces generation sidecar (.dl08-traces-gen); delete it after verifying no deploy is active to recover.",
        ) from exc
    if val < 0:
        raise ConfigError(
            "INVALID_SAVED_STATE",
            "Invalid negative traces generation sidecar (.dl08-traces-gen); delete it after verifying no deploy is active to recover.",
        )
    return val, raw


def _dl08_read_traces_gen(saved_path, environ=None):
    """Read the sibling traces generation counter under lock (0 if absent)."""
    return _dl08_read_traces_gen_bytes(saved_path, environ=environ)[0]


def _dl08_write_traces_gen(saved_path, gen_val, environ=None, *, on_replaced=None):
    """Atomically write the sibling 0600 traces generation sidecar under lock."""
    gen_path = _dl08_traces_gen_path(saved_path, environ=environ)
    payload = f"{int(gen_val)}\n".encode("ascii")
    _dl08_atomic_write_file_bytes(gen_path, payload, mode=0o600, on_replaced=on_replaced)


def _dl08_unlink_traces_gen(saved_path, environ=None):
    """Unlink the sibling traces generation sidecar and fsync its parent directory."""
    gen_path = _dl08_traces_gen_path(saved_path, environ=environ)
    try:
        os.unlink(gen_path)
    except FileNotFoundError:
        return False
    dir_fd = os.open(gen_path.parent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return True


def _dl08_compensate_state_and_gen(
    checked_target,
    *,
    file_exists,
    pre_bytes,
    pre_gen_bytes,
    replaced,
    gen_replaced,
    environ=None,
):
    """Best-effort rollback of deploy-state.json first, then .dl08-traces-gen if state reverted."""
    state_comp_err = False
    state_disk_reverted = not replaced
    if replaced:
        try:
            if file_exists:
                _dl08_atomic_write_bytes(checked_target, pre_bytes, mode=0o600)
            else:
                try:
                    os.unlink(checked_target)
                    directory_fd = os.open(checked_target.parent, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                except FileNotFoundError:
                    pass
            state_disk_reverted = True
        except BaseException:
            state_comp_err = True
            try:
                if file_exists:
                    state_disk_reverted = (
                        os.path.lexists(checked_target)
                        and checked_target.read_bytes() == pre_bytes
                    )
                else:
                    state_disk_reverted = not os.path.lexists(checked_target)
            except BaseException:
                state_disk_reverted = False

    gen_comp_err = False
    if gen_replaced and state_disk_reverted:
        try:
            gen_path = _dl08_traces_gen_path(checked_target, environ=environ)
            if pre_gen_bytes is not None:
                _dl08_atomic_write_file_bytes(gen_path, pre_gen_bytes, mode=0o600)
            else:
                _dl08_unlink_traces_gen(checked_target, environ=environ)
        except BaseException:
            gen_comp_err = True
    return state_comp_err, gen_comp_err


def _build_saved_state_doc_and_bytes(state, schema=None, environ=None):
    options = metadata(schema)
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
    token = _DL28_PERSIST_ONLY_CTX.set(True)
    try:
        derive_values(check_state, schema=options, environ=derive_env, require_external_secrets=False)
    finally:
        _DL28_PERSIST_ONLY_CTX.reset(token)
    if (
        TRACES_SERVER_ID in options
        and TRACES_SERVER_ID not in persisted
        and check_state["provenance"].get(TRACES_SERVER_ID) == "generated"
        and check_state["values"].get(TRACES_SERVER_ID)
    ):
        persisted[TRACES_SERVER_ID] = check_state["values"][TRACES_SERVER_ID]
    document = {"schema_version": 1, "values": persisted}
    return persisted, json_bytes(document)


def _build_saved_state_payload(state, schema=None, environ=None):
    return _build_saved_state_doc_and_bytes(state, schema=schema, environ=environ)[1]


def save_state(state, path, schema=None, environ=None):
    _dl08_install_app_hooks()
    options = metadata(schema)
    target = _assert_no_symlink_path(path, environ=environ)
    _dl08_apply_pending_external_traces(state, target, schema=options, environ=environ)
    persisted, payload = _build_saved_state_doc_and_bytes(state, schema=options, environ=environ)
    with locked_saved_state(target, schema=options, environ=environ) as checked_target:
        file_exists = os.path.lexists(checked_target)
        pre_bytes = None
        existing = {}
        has_traces_schema = TRACES_SERVER_ID in options and TRACES_ENABLED in options
        resolved_server_id = persisted.get(TRACES_SERVER_ID) if has_traces_schema else None
        id_prov_before = (state.get("provenance") or {}).get(TRACES_SERVER_ID) if has_traces_schema else None
        resolved_prov = id_prov_before
        resolved_trace_updates = {}
        if has_traces_schema:
            if file_exists:
                pre_bytes, existing = _read_saved_bytes_and_values(checked_target, schema=options, environ=environ)
            vstates = state.get("value_states") or {}
            provenance = state.get("provenance") or {}
            working = None
            needs_rebuild = False

            def _ensure_working():
                nonlocal working
                if working is None:
                    working = copy.deepcopy(state)
                return working

            pending_overrides = set(state.get("_dl08_pending_trace_overrides") or ())
            explicit_resets = set(state.get("_dl08_explicit_resets") or ())
            active_unset = _DL08_ACTIVE_UNSET_CTX.get()
            if active_unset and active_unset[0] == os.path.abspath(str(checked_target)):
                explicit_resets.update(active_unset[1])

            # Merge inherited ("saved") and omitted ("default" without explicit reset)
            # traces.* fields under the lock before building the final payload; leave
            # explicit (cli/env/config/tui) and explicitly reset keys intact.
            if file_exists:
                for trace_key in (TRACES_ENABLED, TRACES_SCOPE):
                    if trace_key not in options or trace_key in pending_overrides:
                        continue
                    key_prov = provenance.get(trace_key)
                    key_state = vstates.get(trace_key)
                    is_inherited = key_prov == "saved"
                    is_omitted = (
                        key_prov in (None, "default")
                        and key_state not in ("explicit", "explicit-empty")
                        and trace_key not in explicit_resets
                    )
                    if is_inherited or is_omitted:
                        if trace_key in existing:
                            cur_val = existing[trace_key]
                            if trace_key not in persisted or cur_val != persisted.get(trace_key):
                                apply_value(
                                    _ensure_working(),
                                    trace_key,
                                    cur_val,
                                    "saved",
                                    schema=options,
                                    environ=environ,
                                )
                                needs_rebuild = True
                                resolved_trace_updates[trace_key] = ("saved", cur_val)
                        elif is_inherited and trace_key in persisted:
                            reset_value(_ensure_working(), trace_key, schema=options, record_explicit_reset=False)
                            needs_rebuild = True
                            resolved_trace_updates[trace_key] = ("reset", None)

            id_prov = provenance.get(TRACES_SERVER_ID)
            id_state = vstates.get(TRACES_SERVER_ID)
            active_values = (working if working is not None else state).get("values") or {}
            traces_enabled = bool(active_values.get(TRACES_ENABLED))
            id_explicit_reset = (
                TRACES_SERVER_ID in explicit_resets
                or TRACES_SERVER_ID in pending_overrides
            )
            is_omitted_or_generated = (
                id_prov == "generated"
                or (id_prov in (None, "default") and id_state not in ("explicit", "explicit-empty"))
            )
            is_inherited_saved = id_prov == "saved"
            saved_id = existing.get(TRACES_SERVER_ID) if file_exists else None
            if saved_id:
                saved_id = _dl08_assert_server_id(saved_id)
            if is_inherited_saved and file_exists:
                if saved_id:
                    if saved_id != persisted.get(TRACES_SERVER_ID):
                        w = _ensure_working()
                        w["values"][TRACES_SERVER_ID] = saved_id
                        w["value_states"][TRACES_SERVER_ID] = "explicit"
                        w["provenance"][TRACES_SERVER_ID] = "saved"
                        _sync_deprecated_aliases(w, schema=options)
                        needs_rebuild = True
                    resolved_server_id = saved_id
                    resolved_prov = "saved"
                else:
                    if (
                        persisted.get(TRACES_SERVER_ID) is not None
                        or id_state in ("explicit", "explicit-empty")
                        or (state.get("values") or {}).get(TRACES_SERVER_ID) is not None
                    ):
                        reset_value(_ensure_working(), TRACES_SERVER_ID, schema=options, record_explicit_reset=False)
                        needs_rebuild = True
                    resolved_server_id = None
                    resolved_prov = "default"
            elif is_omitted_or_generated:
                if not id_explicit_reset and saved_id:
                    if saved_id != persisted.get(TRACES_SERVER_ID):
                        w = _ensure_working()
                        w["values"][TRACES_SERVER_ID] = saved_id
                        w["value_states"][TRACES_SERVER_ID] = "explicit"
                        w["provenance"][TRACES_SERVER_ID] = "saved"
                        _sync_deprecated_aliases(w, schema=options)
                        needs_rebuild = True
                    resolved_server_id = saved_id
                    resolved_prov = "saved"
                elif traces_enabled:
                    if (
                        id_prov == "generated"
                        and not saved_id
                        and _dl08_is_committed_generated_id(checked_target, resolved_server_id)
                    ):
                        reset_value(_ensure_working(), TRACES_SERVER_ID, schema=options, record_explicit_reset=False)
                        needs_rebuild = True
                        resolved_prov = "generated"
                    elif resolved_server_id and id_prov in (None, "default"):
                        resolved_prov = "generated"
                elif persisted.get(TRACES_SERVER_ID) is not None:
                    if id_prov == "generated":
                        reset_value(_ensure_working(), TRACES_SERVER_ID, schema=options, record_explicit_reset=False)
                        needs_rebuild = True
                    resolved_server_id = None
                    resolved_prov = "default"

            if needs_rebuild:
                persisted, payload = _build_saved_state_doc_and_bytes(
                    working,
                    schema=options,
                    environ=environ,
                )
                if TRACES_SERVER_ID in persisted:
                    resolved_server_id = persisted[TRACES_SERVER_ID]
                    if resolved_prov != "saved" and id_prov_before in (None, "default", "generated", "saved"):
                        resolved_prov = "generated"
                else:
                    resolved_server_id = None
                    if id_prov_before in (None, "default", "generated", "saved"):
                        resolved_prov = "default"

        pre_gen, pre_gen_bytes = _dl08_read_traces_gen_bytes(checked_target, environ=environ)
        touches_traces = has_traces_schema and (
            any(key in persisted for key in _DL08_TRACE_KEYS)
            or any(key in existing for key in _DL08_TRACE_KEYS)
        )
        if touches_traces or pre_gen_bytes is not None:
            if file_exists and pre_bytes is None:
                pre_bytes = _dl08_read_regular_file_bytes(checked_target)
            post_gen = pre_gen + 1
            replaced = False
            gen_replaced = False

            def _mark_replaced():
                nonlocal replaced
                replaced = True

            def _mark_gen_replaced():
                nonlocal gen_replaced
                gen_replaced = True

            try:
                _dl08_write_traces_gen(
                    checked_target,
                    post_gen,
                    environ=environ,
                    on_replaced=_mark_gen_replaced,
                )
                _dl08_atomic_write_bytes(
                    checked_target,
                    payload,
                    mode=0o600,
                    on_replaced=_mark_replaced,
                )
            except BaseException:
                _dl08_compensate_state_and_gen(
                    checked_target,
                    file_exists=file_exists,
                    pre_bytes=pre_bytes,
                    pre_gen_bytes=pre_gen_bytes,
                    replaced=replaced,
                    gen_replaced=gen_replaced,
                    environ=environ,
                )
                raise
        else:
            _dl08_atomic_write_bytes(checked_target, payload, mode=0o600)

        if has_traces_schema:
            for trace_key, (action, new_val) in resolved_trace_updates.items():
                if action == "saved":
                    apply_value(state, trace_key, new_val, "saved", schema=options, environ=environ)
                elif action == "reset":
                    reset_value(state, trace_key, schema=options, record_explicit_reset=False)
            if (
                resolved_server_id
                and resolved_prov in ("generated", "saved")
                and id_prov_before in (None, "default", "generated", "saved")
            ):
                state["values"][TRACES_SERVER_ID] = resolved_server_id
                state["value_states"][TRACES_SERVER_ID] = "explicit"
                state["provenance"][TRACES_SERVER_ID] = resolved_prov
                _sync_deprecated_aliases(state, schema=options)
            elif resolved_server_id is None and id_prov_before in ("saved", "generated") and resolved_prov == "default":
                reset_value(state, TRACES_SERVER_ID, schema=options, record_explicit_reset=False)
            if resolved_server_id and resolved_prov == "generated":
                _dl08_record_committed_generated_id(checked_target, resolved_server_id)
        resets = state.get("_dl08_explicit_resets")
        if isinstance(resets, set):
            resets.difference_update(options)


def _read_saved_bytes_and_values(path, schema=None, environ=None):
    options = metadata(schema)
    target = _assert_no_symlink_path(path, environ=environ)
    if not os.path.lexists(target):
        return None, {}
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
        legacy_persisted_ok = key == "feishu.client_id" and canon == FEISHU_APP_ID
        if canon not in options or (not options[canon]["persist"] and not legacy_persisted_ok):
            raise ConfigError("UNKNOWN_SAVED_OPTION", "Saved state contains an undeclared or nonpersistent key.", key)
        if canon in canonicalized:
            raise ConfigError("DUPLICATE_CONFIG_KEY", f"Saved state contains duplicate key or alias {key!r}.", canon)
        converted = coerce_value(canon, value, schema=options, environ=environ)
        canonicalized[canon] = converted
    return raw, canonicalized


def read_saved_values(path, schema=None, environ=None):
    return _read_saved_bytes_and_values(path, schema=schema, environ=environ)[1]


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
        # Both jobs use images.mega2. Check each shipped template before
        # collecting the independently configurable image defaults.
        for job in ("mega2-data-migrate", "mega2-snowflake-cutover"):
            if job not in found or found.pop(job) != found.get("mega2"):
                raise RuntimeError(f"missing or mismatched image for {job} in {name}")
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

# ---------------------------------------------------------------------------
# DL-08: Traces server_id/scope and Cedar custom-policy guards.
# ---------------------------------------------------------------------------
import contextvars as _contextvars
import hashlib as _hashlib
import io as _io
import types as _types
import uuid as _uuid

TRACES_ENABLED = "traces.enabled"
TRACES_SCOPE = "traces.scope"
TRACES_SERVER_ID = "traces.server_id"
CEDAR_POLICY_PATH = "cedar.policy_path"
CEDAR_ENFORCEMENT = "cedar.enforcement"
PUSH_POLICY = "monorepo.push_policy"
DL08_CEDAR_CONTAINER_PATH = "/run/mega2/cedar-policy.cedar"

_DL08_OPTIONS = (
    (TRACES_ENABLED, "boolean", False, "Enable the Traces archive service."),
    (TRACES_SCOPE, "string", None, "Optional Traces scope label."),
    (TRACES_SERVER_ID, "string", None, "Non-nil Traces server UUID."),
    (CEDAR_POLICY_PATH, "path", None, "Optional host Cedar policy file checked locally; mega2 reads /.mega_cedar.json and does not load this path."),
    (CEDAR_ENFORCEMENT, "enum", "off", "Cedar enforcement mode."),
    (PUSH_POLICY, "enum", "review", "Monorepo push policy."),
)
for _dl08_key, _dl08_kind, _dl08_default, _dl08_desc in _DL08_OPTIONS:
    if _dl08_key not in OPTIONS:
        OPTIONS[_dl08_key] = _option(_dl08_kind, _dl08_default, _dl08_desc)
OPTIONS[CEDAR_ENFORCEMENT]["choices"] = ["off", "shadow", "enforce"]
OPTIONS[PUSH_POLICY]["choices"] = ["trunk", "review"]

# Generated values (first traces.server_id) are explicit and persisted.
PROVENANCE = PROVENANCE + ("generated",)

_DL08_TRACE_KEYS = (TRACES_ENABLED, TRACES_SCOPE, TRACES_SERVER_ID)
_DL08_NON_INTERACTIVE_CTX = _contextvars.ContextVar("_dl08_non_interactive_ctx", default=False)
_DL08_DEFER_UNSET_CTX = _contextvars.ContextVar("_dl08_defer_unset_ctx", default=None)
_DL08_CLI_CAPTURE_CTX = _contextvars.ContextVar("_dl08_cli_capture_ctx", default=None)
_DL08_PENDING_EXTERNAL_TRACES_CTX = _contextvars.ContextVar("_dl08_pending_external_traces_ctx", default=None)
_DL08_ACTIVE_UNSET_CTX = _contextvars.ContextVar("_dl08_active_unset_ctx", default=None)
_DL08_COMMITTED_GENERATED_LOCK = threading.Lock()
_DL08_COMMITTED_GENERATED_SERVER_IDS = set()


def _dl08_record_committed_generated_id(saved_path, server_id):
    if not server_id:
        return
    entry = (os.path.realpath(saved_path), str(server_id))
    with _DL08_COMMITTED_GENERATED_LOCK:
        _DL08_COMMITTED_GENERATED_SERVER_IDS.add(entry)


def _dl08_is_committed_generated_id(saved_path, server_id):
    if not server_id:
        return False
    entry = (os.path.realpath(saved_path), str(server_id))
    with _DL08_COMMITTED_GENERATED_LOCK:
        return entry in _DL08_COMMITTED_GENERATED_SERVER_IDS


def _dl08_assert_scope(value):
    """Reject whitespace-only traces.scope values; preserve non-empty strings."""
    if value is None:
        return None
    text = str(value)
    if not text.strip():
        raise ConfigError(
            "INVALID_VALUE",
            "traces.scope must not be empty when configured.",
            TRACES_SCOPE,
        )
    return text


def _dl08_assert_server_id(value):
    """Accept only a canonical, non-nil UUID; return its canonical text."""
    if value is None or value == "":
        raise ConfigError(
            "TRACES_SERVER_ID_REQUIRED",
            "traces.server_id requires a valid non-nil UUID.",
            TRACES_SERVER_ID,
        )
    text = str(value)
    try:
        parsed = _uuid.UUID(text)
    except (ValueError, AttributeError, TypeError):
        raise ConfigError(
            "INVALID_TRACES_SERVER_ID",
            "traces.server_id requires a valid non-nil UUID.",
            TRACES_SERVER_ID,
        ) from None
    canonical = str(parsed)
    if not parsed.int or text.lower() not in (canonical, parsed.hex, "{" + canonical + "}", parsed.urn):
        raise ConfigError(
            "INVALID_TRACES_SERVER_ID",
            "traces.server_id requires a valid non-nil UUID.",
            TRACES_SERVER_ID,
        )
    return canonical


def _dl08_cli_non_interactive():
    """True when the active CLI invocation carries --non-interactive."""
    return bool(_DL08_NON_INTERACTIVE_CTX.get())


def _dl08_env_truthy(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


_DL08_BASE_COERCE = coerce_value


def coerce_value(key, value, schema=None, environ=None):
    """Base coercion plus the DL-08 per-key contract (scope & canonical non-nil UUID)."""
    _dl08_install_app_hooks()
    if key == TRACES_SERVER_ID:
        if value is None or value == "":
            raise ConfigError(
                "TRACES_SERVER_ID_REQUIRED",
                "traces.server_id requires a valid non-nil UUID.",
                TRACES_SERVER_ID,
            )
    converted = _DL08_BASE_COERCE(key, value, schema=schema, environ=environ)
    if key == TRACES_SCOPE:
        return _dl08_assert_scope(converted)
    if key == TRACES_SERVER_ID:
        return _dl08_assert_server_id(converted)
    return converted


def _dl08_guard_state(state, schema=None, environ=None):
    """Pure cross-field Traces/Cedar contract; runs on every derive, before any write."""
    options = metadata(schema)
    if TRACES_ENABLED not in options:
        return state
    values = state["values"]
    states = state["value_states"]
    provenance = state["provenance"]
    mode_name = values.get("deployment.mode") or "megaui"
    scope_name = values.get("access.scope") or "local"
    cedar_touched = (
        states.get(CEDAR_ENFORCEMENT) in ("explicit", "explicit-empty")
        or provenance.get(CEDAR_ENFORCEMENT) not in (None, "default")
    )
    if not cedar_touched:
        if values.get("database.mode") != "external" and mode_name == "megaui" and scope_name == "external":
            values[CEDAR_ENFORCEMENT] = "enforce"
        else:
            values[CEDAR_ENFORCEMENT] = "off"
        states[CEDAR_ENFORCEMENT] = "auto"
        provenance[CEDAR_ENFORCEMENT] = "default"
    if values.get("database.mode") == "external":
        if values.get(TRACES_ENABLED):
            raise ConfigError(
                "UNSUPPORTED_EXTERNAL_OVERRIDE",
                "traces.enabled=true is not supported with database.mode=external.",
                TRACES_ENABLED,
            )
        if (values.get(CEDAR_ENFORCEMENT) or "off") != "off":
            raise ConfigError(
                "UNSUPPORTED_EXTERNAL_OVERRIDE",
                "cedar.enforcement other than 'off' is not supported with database.mode=external.",
                CEDAR_ENFORCEMENT,
            )
        if (
            values.get(PUSH_POLICY) == "trunk"
            and (
                states.get(PUSH_POLICY) in ("explicit", "explicit-empty")
                or provenance.get(PUSH_POLICY) not in (None, "default")
            )
        ):
            raise ConfigError(
                "UNSUPPORTED_EXTERNAL_OVERRIDE",
                "monorepo.push_policy=trunk is not supported with database.mode=external.",
                PUSH_POLICY,
            )
    if values.get("database.mode") != "external" and mode_name == "megaui" and scope_name == "external":
        current_cedar = values.get(CEDAR_ENFORCEMENT) or "off"
        if cedar_touched and current_cedar != "enforce":
            raise ConfigError(
                "CEDAR_POLICY_CONFLICT",
                "megaui with access.scope=external requires cedar.enforcement=enforce.",
                CEDAR_ENFORCEMENT,
            )
    if states.get(PUSH_POLICY) not in ("explicit", "explicit-empty"):
        values[PUSH_POLICY] = "trunk" if mode_name == "storage-only" else "review"
        states[PUSH_POLICY] = "auto"
        provenance[PUSH_POLICY] = "default"
    if values.get(TRACES_SCOPE) is not None:
        _dl08_assert_scope(values.get(TRACES_SCOPE))
    current = values.get(TRACES_SERVER_ID)
    server_id_touched = provenance.get(TRACES_SERVER_ID) not in (None, "default")
    if values.get(TRACES_ENABLED):
        if current in (None, ""):
            if server_id_touched or states.get(TRACES_SERVER_ID) in ("explicit", "explicit-empty"):
                raise ConfigError(
                    "TRACES_SERVER_ID_REQUIRED",
                    "traces.server_id requires a valid non-nil UUID.",
                    TRACES_SERVER_ID,
                )
            generated = str(_uuid.uuid4())
            values[TRACES_SERVER_ID] = generated
            states[TRACES_SERVER_ID] = "explicit"
            provenance[TRACES_SERVER_ID] = "generated"
        else:
            values[TRACES_SERVER_ID] = _dl08_assert_server_id(current)
    elif current not in (None, ""):
        values[TRACES_SERVER_ID] = _dl08_assert_server_id(current)
    elif server_id_touched or states.get(TRACES_SERVER_ID) in ("explicit", "explicit-empty"):
        raise ConfigError(
            "TRACES_SERVER_ID_REQUIRED",
            "traces.server_id requires a valid non-nil UUID.",
            TRACES_SERVER_ID,
        )
    else:
        values[TRACES_SERVER_ID] = None
    mode = values.get(CEDAR_ENFORCEMENT) or "off"
    policy = values.get(PUSH_POLICY) or "review"
    if mode_name == "storage-only" and (policy == "review" or mode != "off"):
        raise ConfigError(
            "CEDAR_POLICY_CONFLICT",
            "storage-only requires monorepo.push_policy=trunk and cedar.enforcement=off (image config sets git.push_auth=\"none\").",
            CEDAR_ENFORCEMENT if mode != "off" else PUSH_POLICY,
        )
    if mode != "off" and policy != "review":
        raise ConfigError(
            "CEDAR_POLICY_CONFLICT",
            "cedar.enforcement requires monorepo.push_policy=review.",
            CEDAR_ENFORCEMENT,
        )
    if mode_name == "megaui" and policy == "trunk":
        raise ConfigError(
            "CEDAR_POLICY_CONFLICT",
            "megaui requires monorepo.push_policy=review until explicit git.push_auth is configured.",
            PUSH_POLICY,
        )
    policy_path = values.get(CEDAR_POLICY_PATH)
    # Fail closed when an operator supplies a non-empty cedar.policy_path and
    # Cedar is active or non-interactive mode is active. A later
    # --set deployment.non_interactive=false must not drop the file check when
    # --non-interactive was explicitly passed on the CLI.
    non_interactive = bool(values.get("deployment.non_interactive")) or _dl08_cli_non_interactive()
    if policy_path and (mode != "off" or non_interactive):
        target = _assert_no_symlink_path(policy_path, environ=environ, label="policy file", key=CEDAR_POLICY_PATH)
        if not target.is_file() or not os.access(target, os.R_OK):
            raise ConfigError(
                "CEDAR_POLICY_FILE_MISSING",
                "cedar.policy_path must name an existing readable regular file.",
                CEDAR_POLICY_PATH,
            )
    return state


def _dl08_fold_cli_ops(cli_ops):
    """Return final per-key operation ('set' or 'unset') from parsed CLI operations."""
    final_ops = {}
    for op, item in cli_ops or ():
        if op == "unset":
            canon = DEPRECATED_KEY_ALIASES.get(item, item)
            final_ops[canon] = "unset"
        elif op == "set" and isinstance(item, str) and "=" in item:
            raw_key = item.split("=", 1)[0]
            canon = DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)
            final_ops[canon] = "set"
        elif op == "cli_flag" and isinstance(item, tuple) and len(item) == 2:
            canon = DEPRECATED_KEY_ALIASES.get(item[0], item[0])
            final_ops[canon] = "set"
    return final_ops


def dl08_persist_traces_identity(
    state,
    saved_path=None,
    environ=None,
    *,
    cli_ops=(),
    config_values=None,
    backup_out=None,
    meta_out=None,
    recovery_out=None,
    on_commit=None,
    unset_keys=(),
):
    """Lock, reuse or atomically save the traces identity for an explicit commit.

    Uses the shared `locked_saved_state` lock across reread, backup, merge,
    replacement, temp-doc rewrite, and metadata output so all writers coordinate
    and failed post-replacement steps compensate before releasing the lock.
    """
    values = state.get("values") or {}
    env = os.environ if environ is None else environ

    from deploy_local.py import config_loader

    if saved_path is not None:
        target_saved_path = Path(saved_path)
    elif values.get("deployment.deploy_dir"):
        target_saved_path = Path(str(values["deployment.deploy_dir"])) / config_loader.DEFAULT_STATE_FILENAME
    else:
        target_saved_path = config_loader.resolve_saved_state_path(
            environ=env,
            config_values=config_values,
            cli_ops=cli_ops,
        )

    def _emit_noop_meta():
        if backup_out is not None:
            try:
                os.unlink(backup_out)
            except FileNotFoundError:
                pass
        if recovery_out is not None:
            _dl08_atomic_write_bytes(
                recovery_out,
                json_bytes(
                    {
                        "state_path": str(target_saved_path),
                        "pre_exists": False,
                        "pre_sha256": "",
                        "pre_gen_exists": False,
                        "pre_gen": 0,
                        "backup_path": str(backup_out) if backup_out is not None else "",
                        "post_exists": False,
                        "post_sha256": "",
                        "post_gen": 0,
                        "changed": False,
                        "phase": "gen_only",
                    }
                ),
                mode=0o600,
            )
        if meta_out is not None:
            _dl08_atomic_write_bytes(
                meta_out,
                json_bytes(
                    {
                        "path": str(target_saved_path),
                        "changed": False,
                        "pre_exists": False,
                        "pre_sha256": "",
                        "pre_gen_exists": False,
                        "pre_gen": 0,
                        "post_exists": False,
                        "post_sha256": "",
                        "post_gen": 0,
                        "server_id": "",
                    }
                ),
                mode=0o600,
            )

    if values.get("deployment.dry_run") or _dl08_env_truthy(env.get("DL45_DRY_RUN")):
        _emit_noop_meta()
        return state

    final_ops = _dl08_fold_cli_ops(cli_ops)
    provenance = state.get("provenance") or {}
    touched_by_set = any(final_ops.get(key) == "set" for key in _DL08_TRACE_KEYS)
    touched_by_prov = any(
        provenance.get(key) not in (None, "default", "saved")
        for key in _DL08_TRACE_KEYS
        if final_ops.get(key) != "unset"
    )
    needs_generated = bool(values.get(TRACES_ENABLED)) and provenance.get(TRACES_SERVER_ID) == "generated"
    has_traces_changes = touched_by_set or touched_by_prov or needs_generated
    prepared_enabled = bool(values.get(TRACES_ENABLED))
    prior_file_observed = bool(state.get("_dl08_prior_saved")) or any(
        provenance.get(key) == "saved" for key in _DL08_TRACE_KEYS
    )

    if (
        not has_traces_changes
        and not prepared_enabled
        and not config_loader.saved_state_exists(target_saved_path, environ=env)
        and not prior_file_observed
    ):
        _emit_noop_meta()
        return state

    with locked_saved_state(target_saved_path, environ=env) as checked_target:
        existing = {}
        pre_bytes = None
        pre_sha256 = ""
        pre_gen, pre_gen_bytes = _dl08_read_traces_gen_bytes(checked_target, environ=env)
        file_exists = config_loader.saved_state_exists(checked_target, environ=env)
        if file_exists:
            pre_bytes, existing = _read_saved_bytes_and_values(checked_target, environ=env)
            pre_sha256 = _hashlib.sha256(pre_bytes).hexdigest()
            if backup_out is not None:
                _dl08_atomic_write_bytes(backup_out, pre_bytes, mode=0o600)
        elif backup_out is not None:
            try:
                os.unlink(backup_out)
            except FileNotFoundError:
                pass
        saved_id = existing.get(TRACES_SERVER_ID)
        if saved_id:
            saved_id = _dl08_assert_server_id(saved_id)

        merged = dict(existing)
        effective_unsets = set()
        for unset_key in unset_keys:
            canon_unset = DEPRECATED_KEY_ALIASES.get(unset_key, unset_key)
            if final_ops.get(canon_unset) == "unset" or canon_unset not in final_ops:
                merged.pop(canon_unset, None)
                effective_unsets.add(canon_unset)
        if final_ops.get(TRACES_ENABLED) == "unset" or TRACES_ENABLED in effective_unsets:
            reset_value(state, TRACES_ENABLED)
            merged.pop(TRACES_ENABLED, None)
        elif provenance.get(TRACES_ENABLED) in (None, "default", "saved"):
            if TRACES_ENABLED in existing:
                values[TRACES_ENABLED] = coerce_value(TRACES_ENABLED, existing[TRACES_ENABLED], environ=env)
                state["value_states"][TRACES_ENABLED] = "explicit"
                state["provenance"][TRACES_ENABLED] = "saved"
            else:
                reset_value(state, TRACES_ENABLED, record_explicit_reset=False)
        else:
            merged[TRACES_ENABLED] = bool(coerce_value(TRACES_ENABLED, values.get(TRACES_ENABLED), environ=env))

        if final_ops.get(TRACES_SCOPE) == "unset" or TRACES_SCOPE in effective_unsets:
            reset_value(state, TRACES_SCOPE)
            merged.pop(TRACES_SCOPE, None)
        elif provenance.get(TRACES_SCOPE) in (None, "default", "saved"):
            if TRACES_SCOPE in existing:
                values[TRACES_SCOPE] = _dl08_assert_scope(existing[TRACES_SCOPE])
                state["value_states"][TRACES_SCOPE] = "explicit"
                state["provenance"][TRACES_SCOPE] = "saved"
            else:
                reset_value(state, TRACES_SCOPE, record_explicit_reset=False)
        else:
            if values.get(TRACES_SCOPE) is not None:
                merged[TRACES_SCOPE] = values[TRACES_SCOPE]
            else:
                merged.pop(TRACES_SCOPE, None)

        id_prov = provenance.get(TRACES_SERVER_ID)
        if final_ops.get(TRACES_SERVER_ID) == "unset" or TRACES_SERVER_ID in effective_unsets:
            if values.get(TRACES_ENABLED):
                if id_prov == "generated" and values.get(TRACES_SERVER_ID):
                    merged[TRACES_SERVER_ID] = str(values[TRACES_SERVER_ID])
                else:
                    generated = str(_uuid.uuid4())
                    values[TRACES_SERVER_ID] = generated
                    state["value_states"][TRACES_SERVER_ID] = "explicit"
                    state["provenance"][TRACES_SERVER_ID] = "generated"
                    merged[TRACES_SERVER_ID] = generated
            else:
                reset_value(state, TRACES_SERVER_ID)
                merged.pop(TRACES_SERVER_ID, None)
        elif id_prov == "generated":
            if saved_id and values.get(TRACES_ENABLED):
                values[TRACES_SERVER_ID] = saved_id
                state["value_states"][TRACES_SERVER_ID] = "explicit"
                state["provenance"][TRACES_SERVER_ID] = "saved"
            elif values.get(TRACES_ENABLED) and values.get(TRACES_SERVER_ID):
                if not saved_id and _dl08_is_committed_generated_id(checked_target, values.get(TRACES_SERVER_ID)):
                    generated = str(_uuid.uuid4())
                    values[TRACES_SERVER_ID] = generated
                    state["value_states"][TRACES_SERVER_ID] = "explicit"
                    state["provenance"][TRACES_SERVER_ID] = "generated"
                    merged[TRACES_SERVER_ID] = generated
                else:
                    merged[TRACES_SERVER_ID] = str(values[TRACES_SERVER_ID])
            else:
                reset_value(state, TRACES_SERVER_ID, record_explicit_reset=False)
        elif id_prov in (None, "default", "saved"):
            if saved_id:
                values[TRACES_SERVER_ID] = saved_id
                state["value_states"][TRACES_SERVER_ID] = "explicit"
                state["provenance"][TRACES_SERVER_ID] = "saved"
            elif values.get(TRACES_ENABLED):
                generated = str(_uuid.uuid4())
                values[TRACES_SERVER_ID] = generated
                state["value_states"][TRACES_SERVER_ID] = "explicit"
                state["provenance"][TRACES_SERVER_ID] = "generated"
                merged[TRACES_SERVER_ID] = generated
            else:
                reset_value(state, TRACES_SERVER_ID, record_explicit_reset=False)
        else:
            if values.get(TRACES_SERVER_ID):
                merged[TRACES_SERVER_ID] = str(values[TRACES_SERVER_ID])

        changed = not ((merged == existing and file_exists) or (not merged and not file_exists))
        should_advance_gen = changed or (
            file_exists
            and (
                has_traces_changes
                or prepared_enabled
                or any(key in existing for key in _DL08_TRACE_KEYS)
            )
        )
        post_gen = pre_gen + 1 if should_advance_gen else pre_gen
        replaced = False
        gen_replaced = False

        def _mark_replaced():
            nonlocal replaced
            replaced = True

        def _mark_gen_replaced():
            nonlocal gen_replaced
            gen_replaced = True

        if changed:
            blank = _blank_state()
            apply_mapping(blank, merged, "saved", environ=env)
            persist_token = _DL28_PERSIST_ONLY_CTX.set(True)
            try:
                derive_values(blank, environ=env, require_external_secrets=False)
            finally:
                _DL28_PERSIST_ONLY_CTX.reset(persist_token)
            post_bytes = _build_saved_state_payload(blank, environ=env)
            post_exists = True
            post_sha256 = _hashlib.sha256(post_bytes).hexdigest()
        else:
            post_bytes = None
            post_exists = file_exists
            post_sha256 = pre_sha256

        pre_gen_exists = pre_gen_bytes is not None
        tx_meta = {
            "path": str(target_saved_path),
            "changed": changed,
            "pre_exists": file_exists,
            "pre_sha256": pre_sha256,
            "pre_gen_exists": pre_gen_exists,
            "pre_gen": pre_gen,
            "post_exists": post_exists,
            "post_sha256": post_sha256,
            "post_gen": post_gen,
            "server_id": str((state.get("values") or {}).get(TRACES_SERVER_ID) or ""),
        }
        recovery_doc = {
            "state_path": str(target_saved_path),
            "pre_exists": file_exists,
            "pre_sha256": pre_sha256,
            "pre_gen_exists": pre_gen_exists,
            "pre_gen": pre_gen,
            "backup_path": str(backup_out) if backup_out is not None else "",
            "post_exists": post_exists,
            "post_sha256": post_sha256,
            "post_gen": post_gen,
            "changed": changed,
            "phase": "gen_only",
        }
        # Phase 1: persist and fsync recovery_doc with phase="gen_only" BEFORE
        # writing .dl08-traces-gen so a crash before/during generation advance
        # can only clean up the generation sidecar and never delete a later
        # writer's deploy-state.json.
        if recovery_out is not None:
            _dl08_atomic_write_bytes(recovery_out, json_bytes(recovery_doc), mode=0o600)

        try:
            if should_advance_gen:
                _dl08_write_traces_gen(
                    checked_target,
                    post_gen,
                    environ=env,
                    on_replaced=_mark_gen_replaced,
                )
            if changed:
                # Phase 2: now that .dl08-traces-gen durably holds post_gen (so
                # any subsequent writer advances to post_gen + 1), promote the
                # recovery record to phase="commit" before replacing state.
                if recovery_out is not None:
                    recovery_doc["phase"] = "commit"
                    _dl08_atomic_write_bytes(recovery_out, json_bytes(recovery_doc), mode=0o600)
                _dl08_atomic_write_bytes(
                    checked_target,
                    post_bytes,
                    mode=0o600,
                    on_replaced=_mark_replaced,
                )
            if (
                post_exists
                and (state.get("provenance") or {}).get(TRACES_SERVER_ID) == "generated"
                and (state.get("values") or {}).get(TRACES_SERVER_ID)
            ):
                _dl08_record_committed_generated_id(checked_target, state["values"][TRACES_SERVER_ID])
            if on_commit is not None:
                on_commit(state, tx_meta)
            if meta_out is not None:
                _dl08_atomic_write_bytes(meta_out, json_bytes(tx_meta), mode=0o600)
        except BaseException:
            state_comp_err, gen_comp_err = _dl08_compensate_state_and_gen(
                checked_target,
                file_exists=file_exists,
                pre_bytes=pre_bytes,
                pre_gen_bytes=pre_gen_bytes,
                replaced=replaced,
                gen_replaced=gen_replaced,
                environ=env,
            )
            if (replaced or gen_replaced) and recovery_out is not None and not state_comp_err and not gen_comp_err:
                try:
                    os.unlink(recovery_out)
                except FileNotFoundError:
                    pass
            raise
    return state


_DL08_BASE_DERIVE = derive_values


def derive_values(state, schema=None, environ=None, *, validate_ports=True, require_external_secrets=True):
    """Pure base derivation plus the DL-08 state guard (zero lock or disk writes)."""
    _dl08_install_app_hooks()
    state = _DL08_BASE_DERIVE(
        state,
        schema=schema,
        environ=environ,
        validate_ports=validate_ports,
        require_external_secrets=require_external_secrets,
    )
    state = _dl08_guard_state(state, schema=schema, environ=environ)
    state["_dl08_derived"] = True
    return state


def _dl08_commit_cli_traces(
    app_mod,
    args,
    environment,
    *,
    state_saver=None,
    state_stat=None,
    deferred_unsets=(),
    parsed_cli=None,
    captured_config=None,
    has_captured_config=False,
    resolved_deploy_dir=None,
    captured_saved_path=None,
    captured_dry_run=None,
):
    """Persist traces identity once after a mutating `app.cli_main` succeeds."""
    if app_mod.legacy_wizard_arguments(args) or (args and args[0] in app_mod.LIFECYCLE_COMMANDS):
        return False, list(deferred_unsets)
    if parsed_cli is not None:
        parsed, err_rc = parsed_cli, None
    else:
        parsed, err_rc = app_mod._parse_cli_flags(args, _io.StringIO(), environment)
    if err_rc is not None or parsed["action"] is not None or not parsed["has_override_input"] or parsed["dry_run_flag"]:
        return False, list(deferred_unsets)
    from deploy_local.py import config_loader

    if config_loader._env_truthy(environment.get("DL45_DRY_RUN")) or bool(captured_dry_run):
        return False, list(deferred_unsets)
    cli_ops = parsed["cli_ops"]
    if has_captured_config:
        parsed_cfg = dict(captured_config) if captured_config is not None else None
    else:
        config_path = parsed["config_path"]
        parsed_cfg = config_loader.parse_config(config_path, environ=environment) if config_path is not None else None
    final_ops = _dl08_fold_cli_ops(cli_ops)
    cfg_touches_traces = bool(parsed_cfg and any(key in parsed_cfg for key in _DL08_TRACE_KEYS))
    ops_touches_traces = any(final_ops.get(key) in ("set", "unset") for key in _DL08_TRACE_KEYS)
    if not (cfg_touches_traces or ops_touches_traces):
        return False, list(deferred_unsets)
    if state_saver is not None:
        return False, list(deferred_unsets)
    non_secret_ops = [op_pair for op_pair in cli_ops if op_pair[0] not in ("secret-file", "secret-fd")]
    expected_saved_path = config_loader.resolve_saved_state_path(
        environ=environment,
        config_values=parsed_cfg,
        cli_ops=non_secret_ops,
    )
    expected_abs = os.path.abspath(str(expected_saved_path))
    if captured_saved_path is not None and os.path.abspath(str(captured_saved_path)) != expected_abs:
        raise ConfigError(
            "OPERATION_FAILED",
            "Resolved deployment target is inconsistent with parsed configuration.",
        )
    if resolved_deploy_dir and final_ops.get("deployment.deploy_dir") != "unset":
        resolved_dir = coerce_value("deployment.deploy_dir", resolved_deploy_dir, environ=environment)
        resolved_saved_path = Path(resolved_dir) / config_loader.DEFAULT_STATE_FILENAME
        if os.path.abspath(str(resolved_saved_path)) != expected_abs:
            raise ConfigError(
                "OPERATION_FAILED",
                "Resolved deployment target is inconsistent with parsed configuration.",
            )
    saved_path = Path(captured_saved_path) if captured_saved_path is not None else expected_saved_path
    saved_abs = os.path.abspath(str(saved_path))
    matching_unsets = []
    for u_path, u_keys, _u_env, _u_stat in deferred_unsets:
        if os.path.abspath(str(u_path)) != saved_abs:
            raise ConfigError(
                "OPERATION_FAILED",
                "Deferred unset target does not match resolved deployment target.",
            )
        for key in u_keys:
            if key not in matching_unsets:
                matching_unsets.append(key)
    effective_saved = (
        saved_path
        if config_loader.saved_state_exists(saved_path, environ=environment, stat_fn=state_stat)
        else None
    )
    state = config_loader.load_state(
        saved_path=effective_saved,
        environ=environment,
        config_values=parsed_cfg,
        cli_ops=non_secret_ops,
        require_external_secrets=False,
    )
    if bool(state["values"].get("deployment.dry_run")):
        return False, list(deferred_unsets)
    dl08_persist_traces_identity(
        state,
        saved_path=saved_path,
        environ=environment,
        cli_ops=non_secret_ops,
        config_values=parsed_cfg,
        unset_keys=tuple(matching_unsets),
    )
    return True, []


def _dl08_apply_pending_external_traces(persist_state, target_path, schema=None, environ=None):
    """Apply pending explicit external-mode Traces disables/unsets before topology save validation."""
    pending_ctx = _DL08_PENDING_EXTERNAL_TRACES_CTX.get()
    if not pending_ctx or not isinstance(persist_state, dict):
        return False
    values = persist_state.get("values") or {}
    if values.get("database.mode") != "external":
        return False
    env = os.environ if environ is None else environ
    target_abs = os.path.abspath(_expand_user_path(str(target_path), environ=env))
    entry = pending_ctx.get(target_abs)
    if not entry:
        return False
    options = metadata(schema)
    changed = False
    overridden = set(persist_state.get("_dl08_pending_trace_overrides") or ())
    for ukey in entry.get("unset_keys", ()):
        canon = DEPRECATED_KEY_ALIASES.get(ukey, ukey)
        if canon in options:
            reset_value(persist_state, canon, schema=options)
            overridden.add(canon)
            changed = True
    for skey, sval in (entry.get("set_values") or {}).items():
        canon = DEPRECATED_KEY_ALIASES.get(skey, skey)
        if canon in options:
            apply_value(persist_state, canon, sval, "saved", schema=options, environ=env)
            overridden.add(canon)
            changed = True
    if overridden:
        persist_state["_dl08_pending_trace_overrides"] = tuple(sorted(overridden))
    return changed


def _dl08_prepare_external_traces_ctx(cl_mod, pending_ext_ctx, state, *, saved_path, environ, config_path, config_values, cli_ops):
    """Validate proposed external topology persisted mapping and record pending Traces disables/unsets."""
    if pending_ext_ctx is None:
        return
    if state["values"].get("database.mode") != "external":
        return
    if bool(state["values"].get("deployment.dry_run")) or bool(state["values"].get("deployment.regenerate_secrets")):
        return
    cli_ops_tuple = tuple(cli_ops or ())
    env = os.environ if environ is None else environ
    cfg_vals = config_values
    if config_path is not None and cfg_vals is None:
        cfg_vals = cl_mod.parse_config(config_path, environ=env)
    target_path = (
        Path(saved_path)
        if saved_path is not None
        else cl_mod.resolve_saved_state_path(environ=env, config_values=cfg_vals, cli_ops=cli_ops_tuple)
    )
    target_abs = os.path.abspath(_expand_user_path(str(target_path), environ=env))
    final_ops = {}
    unset_keys = []
    for op, item in cli_ops_tuple:
        if op == "unset":
            canon = DEPRECATED_KEY_ALIASES.get(item, item)
            final_ops[canon] = "unset"
            if canon not in unset_keys:
                unset_keys.append(canon)
        elif op == "set" and isinstance(item, str) and "=" in item:
            raw_key = item.split("=", 1)[0]
            final_ops[DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)] = "set"
        elif op in ("secret-file", "secret-fd") and isinstance(item, str) and "=" in item:
            raw_key = item.split("=", 1)[0]
            final_ops[DEPRECATED_KEY_ALIASES.get(raw_key, raw_key)] = "set"
        elif op == "cli_flag" and isinstance(item, tuple) and len(item) == 2:
            final_ops[DEPRECATED_KEY_ALIASES.get(item[0], item[0])] = "set"
    pending_unsets = [k for k in unset_keys if final_ops.get(k) == "unset"]
    trace_unsets = tuple(k for k in _DL08_TRACE_KEYS if final_ops.get(k) == "unset")
    pending_trace_sets = {}
    if TRACES_ENABLED not in trace_unsets:
        if final_ops.get(TRACES_ENABLED) == "set" or (cfg_vals and TRACES_ENABLED in cfg_vals):
            if not state["values"].get(TRACES_ENABLED):
                pending_trace_sets[TRACES_ENABLED] = False
    saved_vals = read_saved_values(saved_path, environ=env) if saved_path is not None else {}
    project = state["values"].get("deployment.project_name")
    if saved_vals.get("deployment.project_name") in (None, project):
        proposed_vals = dict(saved_vals)
        for ukey in pending_unsets:
            proposed_vals.pop(ukey, None)
        proposed_vals["database.mode"] = "external"
        if project is not None:
            proposed_vals["deployment.project_name"] = project
        proposed_vals["deployment.mode"] = state["values"]["deployment.mode"]
        if (
            state["values"].get("database.external_prebuilt")
            or (state.get("value_states") or {}).get("database.external_prebuilt") in ("explicit", "explicit-empty")
        ):
            proposed_vals["database.external_prebuilt"] = bool(state["values"]["database.external_prebuilt"])
        if state["values"].get("database.sslmode"):
            proposed_vals["database.sslmode"] = state["values"]["database.sslmode"]
        for ukey in trace_unsets:
            proposed_vals.pop(ukey, None)
        for skey, sval in pending_trace_sets.items():
            proposed_vals[skey] = sval
        proposed_state = _blank_state()
        cl_mod.apply_mapping(proposed_state, proposed_vals, "saved", environ=env)
        _build_saved_state_payload(proposed_state, environ=env)
    pending_ext_ctx[target_abs] = {
        "set_values": pending_trace_sets,
        "unset_keys": trace_unsets,
    }


def _dl08_run_unset_with_ctx(unset_fn, path, keys, *, canonical_keys=None, environ=None, saver=None, stat_fn=None):
    """Run an unset_saved_values callable while carrying explicit per-key removal intent."""
    keys_tuple = tuple(keys)
    if canonical_keys is None:
        canonical_keys = tuple(DEPRECATED_KEY_ALIASES.get(k, k) for k in keys_tuple)
    else:
        canonical_keys = tuple(canonical_keys)
    if not canonical_keys:
        return unset_fn(path, keys_tuple, environ=environ, saver=saver, stat_fn=stat_fn)
    target_abs = os.path.abspath(_expand_user_path(str(path), environ=environ))
    existing_ctx = _DL08_ACTIVE_UNSET_CTX.get()
    merged_keys = frozenset(canonical_keys)
    if existing_ctx and existing_ctx[0] == target_abs:
        merged_keys = existing_ctx[1] | merged_keys
    tok = _DL08_ACTIVE_UNSET_CTX.set((target_abs, merged_keys))
    try:
        return unset_fn(path, keys_tuple, environ=environ, saver=saver, stat_fn=stat_fn)
    finally:
        _DL08_ACTIVE_UNSET_CTX.reset(tok)


def _dl08_install_app_hooks():
    """Wrap `config_loader.load_state`/`unset_saved_values` and `app.main`/`app.cli_main` so non-interactive flags and CLI commits coordinate cleanly."""
    cl_mod = sys.modules.get("deploy_local.py.config_loader")
    if cl_mod is not None:
        if not getattr(type(cl_mod), "_dl08_cl_proxy", False):
            cl_base = type(cl_mod)

            class _DL08ConfigLoaderModule(cl_base):
                _dl08_cl_proxy = True

                def __setattr__(self, name, value):
                    super().__setattr__(name, value)
                    if (
                        name in ("load_state", "unset_saved_values")
                        and value is not None
                        and not getattr(value, "_dl08_wrapped", False)
                    ):
                        _dl08_install_app_hooks()

                def __getattribute__(self, name):
                    val = super().__getattribute__(name)
                    if (
                        name in ("load_state", "unset_saved_values")
                        and val is not None
                        and not getattr(val, "_dl08_wrapped", False)
                    ):
                        _dl08_install_app_hooks()
                        val = super().__getattribute__(name)
                    return val

            cl_mod.__class__ = _DL08ConfigLoaderModule

        orig_cl_load = cl_mod.__dict__.get("load_state")
        if orig_cl_load is not None and not getattr(orig_cl_load, "_dl08_wrapped", False):
            def _dl08_wrapped_cl_load(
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
                environ_arg = environ
                saved_path_arg = saved_path
                cli_ops_seq = cli_ops if cli_ops is None else tuple(cli_ops)
                has_cli_ni = any(
                    isinstance(entry, tuple)
                    and len(entry) == 2
                    and entry[0] == "cli_flag"
                    and isinstance(entry[1], tuple)
                    and entry[1] == ("deployment.non_interactive", True)
                    for entry in (cli_ops_seq or ())
                )
                if has_cli_ni:
                    token = _DL08_NON_INTERACTIVE_CTX.set(True)
                    try:
                        state = orig_cl_load(
                            saved_path=saved_path,
                            environ=environ,
                            config_path=config_path,
                            config_values=config_values,
                            cli_values=cli_values,
                            set_values=set_values,
                            unset_values=unset_values,
                            cli_ops=cli_ops_seq,
                            tui_values=tui_values,
                            require_external_secrets=require_external_secrets,
                        )
                    finally:
                        _DL08_NON_INTERACTIVE_CTX.reset(token)
                else:
                    state = orig_cl_load(
                        saved_path=saved_path,
                        environ=environ,
                        config_path=config_path,
                        config_values=config_values,
                        cli_values=cli_values,
                        set_values=set_values,
                        unset_values=unset_values,
                        cli_ops=cli_ops_seq,
                        tui_values=tui_values,
                        require_external_secrets=require_external_secrets,
                    )
                pending_ext_ctx = _DL08_PENDING_EXTERNAL_TRACES_CTX.get()
                if pending_ext_ctx is not None:
                    _dl08_prepare_external_traces_ctx(
                        cl_mod,
                        pending_ext_ctx,
                        state,
                        saved_path=saved_path_arg,
                        environ=environ_arg,
                        config_path=config_path,
                        config_values=config_values,
                        cli_ops=cli_ops_seq,
                    )
                capture = _DL08_CLI_CAPTURE_CTX.get()
                if capture is not None:
                    capture["config_values"] = dict(config_values) if config_values is not None else None
                    capture["deploy_dir"] = (state.get("values") or {}).get("deployment.deploy_dir")
                    capture["saved_path"] = Path(saved_path_arg) if saved_path_arg is not None else None
                    capture["dry_run"] = bool((state.get("values") or {}).get("deployment.dry_run"))
                    capture["has_captured_config"] = True
                return state

            _dl08_wrapped_cl_load._dl08_wrapped = True
            _dl08_wrapped_cl_load._dl08_orig = orig_cl_load
            cl_mod.load_state = _dl08_wrapped_cl_load

        orig_cl_unset = cl_mod.__dict__.get("unset_saved_values")
        if orig_cl_unset is not None and not getattr(orig_cl_unset, "_dl08_wrapped", False):
            def _dl08_wrapped_cl_unset(path, keys, environ=None, saver=None, stat_fn=None):
                deferred = _DL08_DEFER_UNSET_CTX.get()
                canonical_keys = []
                for key in keys:
                    canonical = DEPRECATED_KEY_ALIASES.get(key, key)
                    if canonical not in OPTIONS:
                        raise ConfigError("UNKNOWN_OPTION", "The option is not declared.", key)
                    if canonical not in canonical_keys:
                        canonical_keys.append(canonical)
                canonical_tuple = tuple(canonical_keys)
                if deferred is not None and saver is None:
                    if canonical_tuple:
                        deferred.append((Path(path), canonical_tuple, environ, stat_fn))
                    return True
                return _dl08_run_unset_with_ctx(
                    orig_cl_unset,
                    path,
                    canonical_tuple,
                    canonical_keys=canonical_tuple,
                    environ=environ,
                    saver=saver,
                    stat_fn=stat_fn,
                )

            _dl08_wrapped_cl_unset._dl08_wrapped = True
            _dl08_wrapped_cl_unset._dl08_orig = orig_cl_unset
            cl_mod.unset_saved_values = _dl08_wrapped_cl_unset

    pkg_mod = sys.modules.get("deploy_local.py")
    if pkg_mod is not None and not getattr(type(pkg_mod), "_dl08_pkg_proxy", False):
        pkg_base = type(pkg_mod)

        class _DL08PackageModule(pkg_base):
            _dl08_pkg_proxy = True

            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                if name in ("app", "config_loader") and value is not None:
                    _dl08_install_app_hooks()

        pkg_mod.__class__ = _DL08PackageModule

    app_mod = sys.modules.get("deploy_local.py.app")
    if app_mod is None:
        return
    if not getattr(type(app_mod), "_dl08_app_proxy", False):
        app_base = type(app_mod)

        class _DL08AppModule(app_base):
            _dl08_app_proxy = True

            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                if name in ("main", "cli_main") and value is not None and not getattr(value, "_dl08_wrapped", False):
                    _dl08_install_app_hooks()

            def __getattribute__(self, name):
                val = super().__getattribute__(name)
                if name in ("main", "cli_main") and val is not None and not getattr(val, "_dl08_wrapped", False):
                    _dl08_install_app_hooks()
                    val = super().__getattribute__(name)
                return val

        app_mod.__class__ = _DL08AppModule

    orig_main = app_mod.__dict__.get("main")
    if orig_main is not None and not getattr(orig_main, "_dl08_wrapped", False):
        def _dl08_wrapped_main(argv):
            _dl08_install_app_hooks()
            return orig_main(argv)

        _dl08_wrapped_main._dl08_wrapped = True
        _dl08_wrapped_main._dl08_orig = orig_main
        app_mod.main = _dl08_wrapped_main

    orig_cli = app_mod.__dict__.get("cli_main")
    if orig_cli is not None and not getattr(orig_cli, "_dl08_wrapped", False):
        def _dl08_wrapped_cli_main(
            argv=None,
            stage=None,
            unlocked=None,
            handlers=None,
            environ=None,
            stdout=None,
            stderr=None,
            wizard=None,
            state_saver=None,
            state_stat=None,
            wipe_runner=None,
            preview_parent=None,
            authority_docker=None,
        ):
            from deploy_local.py import config_loader

            args = list(sys.argv[1:] if argv is None else argv)
            env = os.environ if environ is None else environ
            try:
                parsed, err_rc = app_mod._parse_cli_flags(args, _io.StringIO(), env)
            except ConfigError:
                return orig_cli(
                    argv=argv,
                    stage=stage,
                    unlocked=unlocked,
                    handlers=handlers,
                    environ=environ,
                    stdout=stdout,
                    stderr=stderr,
                    wizard=wizard,
                    state_saver=state_saver,
                    state_stat=state_stat,
                    wipe_runner=wipe_runner,
                    preview_parent=preview_parent,
                    authority_docker=authority_docker,
                )
            cli_ni = bool(err_rc is None and parsed.get("non_interactive"))
            is_mutating_override = (
                err_rc is None
                and not app_mod.legacy_wizard_arguments(args)
                and not (args and args[0] in app_mod.LIFECYCLE_COMMANDS)
                and parsed["action"] is None
                and parsed["has_override_input"]
                and not parsed["dry_run_flag"]
                and not config_loader._env_truthy(env.get("DL45_DRY_RUN"))
            )
            should_defer = state_saver is None and is_mutating_override
            deferred_unsets = [] if should_defer else None
            cli_capture = {} if should_defer else None
            pending_ext_traces = (
                {} if (is_mutating_override and not parsed.get("regenerate_flag")) else None
            )
            effective_state_saver = state_saver
            if state_saver is not None and pending_ext_traces is not None:
                def _dl08_wrapped_state_saver(persist_state, target_path, *s_args, **s_kwargs):
                    s_env = s_kwargs.get("environ")
                    if s_env is None and len(s_args) >= 2:
                        s_env = s_args[1]
                    _dl08_apply_pending_external_traces(persist_state, target_path, environ=s_env)
                    return state_saver(persist_state, target_path, *s_args, **s_kwargs)

                effective_state_saver = _dl08_wrapped_state_saver
            token = _DL08_NON_INTERACTIVE_CTX.set(cli_ni or bool(_DL08_NON_INTERACTIVE_CTX.get()))
            defer_token = _DL08_DEFER_UNSET_CTX.set(deferred_unsets)
            capture_token = _DL08_CLI_CAPTURE_CTX.set(cli_capture)
            ext_token = _DL08_PENDING_EXTERNAL_TRACES_CTX.set(pending_ext_traces)
            try:
                rc = orig_cli(
                    argv=argv,
                    stage=stage,
                    unlocked=unlocked,
                    handlers=handlers,
                    environ=environ,
                    stdout=stdout,
                    stderr=stderr,
                    wizard=wizard,
                    state_saver=effective_state_saver,
                    state_stat=state_stat,
                    wipe_runner=wipe_runner,
                    preview_parent=preview_parent,
                    authority_docker=authority_docker,
                )
            finally:
                _DL08_PENDING_EXTERNAL_TRACES_CTX.reset(ext_token)
                _DL08_CLI_CAPTURE_CTX.reset(capture_token)
                _DL08_DEFER_UNSET_CTX.reset(defer_token)
                _DL08_NON_INTERACTIVE_CTX.reset(token)
            if rc == 0:
                err_stream = sys.stderr if stderr is None else stderr
                try:
                    _committed, remaining_unsets = _dl08_commit_cli_traces(
                        app_mod,
                        args,
                        env,
                        state_saver=state_saver,
                        state_stat=state_stat,
                        deferred_unsets=deferred_unsets or (),
                        parsed_cli=parsed if err_rc is None else None,
                        captured_config=(cli_capture or {}).get("config_values"),
                        has_captured_config=bool((cli_capture or {}).get("has_captured_config")),
                        resolved_deploy_dir=(cli_capture or {}).get("deploy_dir"),
                        captured_saved_path=(cli_capture or {}).get("saved_path"),
                        captured_dry_run=(cli_capture or {}).get("dry_run"),
                    )
                    if remaining_unsets:
                        orig_unset = getattr(config_loader.unset_saved_values, "_dl08_orig", config_loader.unset_saved_values)
                        for u_path, u_keys, u_env, u_stat in remaining_unsets:
                            _dl08_run_unset_with_ctx(
                                orig_unset,
                                u_path,
                                u_keys,
                                canonical_keys=u_keys,
                                environ=u_env,
                                saver=state_saver,
                                stat_fn=u_stat,
                            )
                except ConfigError as exc:
                    err_stream.write(app_mod.format_config_error(exc))
                    return 78 if exc.code == "DRY_RUN_CONTAINER_MUTATION_FORBIDDEN" else 2
                except Exception:
                    return app_mod._write_error(
                        err_stream,
                        "OPERATION_FAILED",
                        "Could not persist state.",
                    )
            return rc

        _dl08_wrapped_cli_main._dl08_wrapped = True
        _dl08_wrapped_cli_main._dl08_orig = orig_cli
        app_mod.cli_main = _dl08_wrapped_cli_main


_dl08_install_app_hooks()

# ---------------------------------------------------------------------------
# DL-44: typed OCI, artifact and Git write-policy switches.
# ---------------------------------------------------------------------------

OCI_ENABLED = "oci.enabled"
OCI_ACCEPT_USER_TOKENS = "oci.accept_user_tokens"
OCI_CHUNK_BYTES = "oci.max_upload_chunk_bytes"
ARTIFACTS_ENABLED = "artifacts.enabled"
FEATURES_ARTIFACTS_ENABLED = "features.artifacts_enabled"
GIT_PUSH_AUTH = "git.push_auth"
GIT_ANONYMOUS_ACCESS = "git.anonymous_access"

_DL44_OPTIONS = (
    (
        OCI_ACCEPT_USER_TOKENS,
        "boolean",
        False,
        "Enable storage-only OCI user-token management routes (/api/v1/user/token) when oci.enabled=true and oauth.website_api_base_url is non-empty; does not change /v2 access_token acceptance.",
    ),
    (ARTIFACTS_ENABLED, "boolean", True, "Enable repository artifact storage."),
    (GIT_PUSH_AUTH, "enum", None, "Git push authentication policy (derived by mode/scope when omitted)."),
    (GIT_ANONYMOUS_ACCESS, "boolean", True, "Allow anonymous Git read access."),
)
for _dl44_key, _dl44_kind, _dl44_default, _dl44_desc in _DL44_OPTIONS:
    if _dl44_key not in OPTIONS:
        OPTIONS[_dl44_key] = _option(_dl44_kind, _dl44_default, _dl44_desc)
OPTIONS[GIT_PUSH_AUTH]["choices"] = ["token", "none"]
if OCI_ENABLED not in OPTIONS:
    OPTIONS[OCI_ENABLED] = _option("boolean", True, "Enable the OCI registry.")
if OPTIONS[OCI_ENABLED]["type"] != "boolean":
    raise RuntimeError(f"{OCI_ENABLED} must have type 'boolean'")
if OPTIONS[OCI_CHUNK_BYTES]["type"] != "size":
    raise RuntimeError(f"{OCI_CHUNK_BYTES} must have type 'size'")

DEPRECATED_KEY_ALIASES[FEATURES_ARTIFACTS_ENABLED] = ARTIFACTS_ENABLED
OPTIONS[FEATURES_ARTIFACTS_ENABLED]["persist"] = False
OPTIONS[FEATURES_ARTIFACTS_ENABLED]["deprecated_alias_for"] = ARTIFACTS_ENABLED
OPTIONS[ARTIFACTS_ENABLED]["canonicalizes_from"] = FEATURES_ARTIFACTS_ENABLED


def _dl44_is_explicit(state, key):
    """Return True when `key` was explicitly set by a non-default source."""
    if state is None:
        return False
    return (
        state.get("value_states", {}).get(key) == "explicit"
        and state.get("provenance", {}).get(key) not in (None, "default")
    )


def dl44_resolve_git_policy(values, state=None):
    """Resolve effective morphology, git.push_auth, git.anonymous_access, and push-token provisioning."""
    mode = values.get("deployment.mode") or "megaui"
    scope = values.get("access.scope") or "local"
    if state is not None:
        push_policy_explicit = _dl44_is_explicit(state, PUSH_POLICY)
        git_push_explicit = _dl44_is_explicit(state, GIT_PUSH_AUTH)
        anon_explicit = _dl44_is_explicit(state, GIT_ANONYMOUS_ACCESS)
    else:
        push_policy_explicit = values.get(PUSH_POLICY) is not None
        git_push_explicit = values.get(GIT_PUSH_AUTH) is not None
        anon_explicit = GIT_ANONYMOUS_ACCESS in values

    if push_policy_explicit and values.get(PUSH_POLICY) in ("trunk", "review"):
        effective_morphology = values[PUSH_POLICY]
    else:
        effective_morphology = "trunk" if mode == "storage-only" else "review"

    has_provisioned_push_tokens = (
        scope == "external" and mode == "storage-only" and effective_morphology == "trunk"
    )
    if scope == "external":
        effective_anon = False if not (anon_explicit and values.get(GIT_ANONYMOUS_ACCESS) is True) else True
    elif anon_explicit:
        effective_anon = bool(values.get(GIT_ANONYMOUS_ACCESS, True))
    else:
        effective_anon = True

    raw_push_auth = values.get(GIT_PUSH_AUTH)
    if effective_morphology == "review":
        effective_push_auth = None
    elif git_push_explicit and raw_push_auth in ("token", "none"):
        effective_push_auth = raw_push_auth
    elif mode == "megaui":
        effective_push_auth = None
    elif scope == "external" and has_provisioned_push_tokens:
        effective_push_auth = "token"
    else:
        effective_push_auth = "none"

    return {
        "mode": mode,
        "scope": scope,
        "effective_morphology": effective_morphology,
        "effective_push_auth": effective_push_auth,
        "effective_anonymous_access": effective_anon,
        "git_push_explicit": git_push_explicit,
        "anon_explicit": anon_explicit,
        "has_provisioned_push_tokens": has_provisioned_push_tokens,
    }


def dl44_policy_conflict_detail(values, state=None):
    """Return `(code, key, message)` for an incompatible effective switch combination, or None."""
    policy = dl44_resolve_git_policy(values, state=state)
    mode = policy["mode"]
    scope = policy["scope"]
    morphology = policy["effective_morphology"]
    eff_push = policy["effective_push_auth"]
    eff_anon = policy["effective_anonymous_access"]

    if scope == "external":
        if policy["anon_explicit"] and values.get(GIT_ANONYMOUS_ACCESS) is True:
            return (
                "GIT_PUSH_AUTH_CONFLICT",
                GIT_ANONYMOUS_ACCESS,
                "git.anonymous_access=true cannot be combined with access.scope=external; omit git.anonymous_access or set it to false.",
            )
        if policy["git_push_explicit"] and values.get(GIT_PUSH_AUTH) == "none":
            return (
                "GIT_PUSH_AUTH_CONFLICT",
                GIT_PUSH_AUTH,
                "git.push_auth=none cannot be combined with access.scope=external; set git.push_auth=token (or omit git.push_auth in review mode).",
            )
    if policy["git_push_explicit"] and values.get(GIT_PUSH_AUTH) in ("token", "none") and morphology == "review":
        return (
            "GIT_PUSH_AUTH_CONFLICT",
            GIT_PUSH_AUTH,
            "git.push_auth=%s cannot be combined with monorepo.push_policy=review; unset git.push_auth or switch monorepo.push_policy to trunk."
            % values.get(GIT_PUSH_AUTH),
        )
    if mode == "megaui" and morphology == "trunk" and not policy["git_push_explicit"]:
        return (
            "GIT_PUSH_AUTH_CONFLICT",
            GIT_PUSH_AUTH,
            "deployment.mode=megaui with monorepo.push_policy=trunk requires an explicit git.push_auth (token or none).",
        )
    if eff_push in ("token", "none") and (
        (mode == "megaui" and bool(values.get("ssh.enabled"))) or bool(values.get("ssh.receive_pack"))
    ):
        return (
            "GIT_PUSH_AUTH_CONFLICT",
            GIT_PUSH_AUTH,
            "Effective git.push_auth=%s requires ssh.enabled=false and ssh.receive_pack=false." % eff_push,
        )
    if morphology == "trunk" and eff_push == "token" and not policy["has_provisioned_push_tokens"]:
        return (
            "GIT_PUSH_AUTH_CONFLICT",
            GIT_PUSH_AUTH,
            "Explicit git.push_auth=token is supported at schema validation only for access.scope=external with deployment.mode=storage-only (which provisions [[git.push_tokens]] via the gateway); for locally provisioned tokens (MEGA_GIT__PUSH_TOKENS* or custom MEGA_CONFIG), configure MEGA_GIT__PUSH_AUTH=token in your private Compose file and leave git.push_auth unset in the installer.",
        )
    if eff_push == "none" and eff_anon is False:
        if policy["git_push_explicit"]:
            msg = (
                "git.push_auth=none cannot be combined with git.anonymous_access=false; "
                "set git.anonymous_access=true, switch to access.scope=external with deployment.mode=storage-only and git.push_auth=token, "
                "or configure MEGA_GIT__PUSH_AUTH=token with provisioned [[git.push_tokens]] in a private Compose file and leave git.push_auth unset."
            )
        else:
            msg = (
                "git.push_auth=none (implicit in local %s) cannot be combined with git.anonymous_access=false; "
                "set git.anonymous_access=true, switch to access.scope=external with deployment.mode=storage-only and git.push_auth=token, "
                "or configure MEGA_GIT__PUSH_AUTH=token with provisioned [[git.push_tokens]] in a private Compose file." % mode
            )
        return ("GIT_PUSH_AUTH_CONFLICT", GIT_PUSH_AUTH, msg)
    if values.get(OCI_ENABLED) is False and values.get(OCI_ACCEPT_USER_TOKENS):
        return (
            "OCI_FLAG_CONFLICT",
            OCI_ACCEPT_USER_TOKENS,
            "oci.accept_user_tokens=true cannot be combined with oci.enabled=false; set oci.accept_user_tokens=false or enable oci.enabled.",
        )
    return None


def dl44_policy_conflicts(values, state=None):
    """Return the structured `(code, key)` refusal for an incompatible effective switch combination."""
    detail = dl44_policy_conflict_detail(values, state=state)
    return None if detail is None else (detail[0], detail[1])


_DL44_BASE_DL08_GUARD = _dl08_guard_state


def _dl08_guard_state(state, schema=None, environ=None):
    """Relax DL-08's unconditional megaui+trunk refusal when DL-44 git.push_auth policy resolves it."""
    options = metadata(schema)
    values = state["values"]
    states = state["value_states"]
    mode_name = values.get("deployment.mode") or "megaui"
    if (
        GIT_PUSH_AUTH in options
        and mode_name == "megaui"
        and values.get("database.mode") != "external"
        and states.get(PUSH_POLICY) in ("explicit", "explicit-empty")
        and values.get(PUSH_POLICY) == "trunk"
        and (values.get(CEDAR_ENFORCEMENT) or "off") == "off"
    ):
        saved_policy_state = states.get(PUSH_POLICY)
        saved_policy_prov = state["provenance"].get(PUSH_POLICY)
        try:
            values[PUSH_POLICY] = "review"
            _DL44_BASE_DL08_GUARD(state, schema=schema, environ=environ)
        finally:
            values[PUSH_POLICY] = "trunk"
            states[PUSH_POLICY] = saved_policy_state
            state["provenance"][PUSH_POLICY] = saved_policy_prov
        return state
    return _DL44_BASE_DL08_GUARD(state, schema=schema, environ=environ)


_DL44_BASE_DERIVE = derive_values

_DL44_EXTERNAL_UNSUPPORTED_KEYS = (
    OCI_ENABLED,
    OCI_ACCEPT_USER_TOKENS,
    OCI_CHUNK_BYTES,
    ARTIFACTS_ENABLED,
    FEATURES_ARTIFACTS_ENABLED,
    GIT_PUSH_AUTH,
    GIT_ANONYMOUS_ACCESS,
)


def derive_values(state, schema=None, environ=None, *, validate_ports=True, require_external_secrets=True):
    """Base + DL-08 derivation plus DL-44 effective policy guards."""
    state = _DL44_BASE_DERIVE(state, schema=schema, environ=environ, validate_ports=validate_ports, require_external_secrets=require_external_secrets)
    options = metadata(schema)
    if GIT_PUSH_AUTH not in options:
        return state
    values = state["values"]
    states = state["value_states"]
    provenance = state["provenance"]
    if values.get("database.mode") == "external":
        for dl44_key in _DL44_EXTERNAL_UNSUPPORTED_KEYS:
            if (
                states.get(dl44_key) in ("explicit", "explicit-empty")
                or provenance.get(dl44_key) not in (None, "default")
            ):
                raise ConfigError(
                    "UNSUPPORTED_EXTERNAL_OVERRIDE",
                    "%s is not supported with database.mode=external; pass --unset %s (or clear any matching environment override) to reset it to its default."
                    % (dl44_key, dl44_key),
                    dl44_key,
                )
    policy = dl44_resolve_git_policy(values, state=state)
    if not policy["git_push_explicit"]:
        eff_push = policy["effective_push_auth"]
        values[GIT_PUSH_AUTH] = eff_push
        state["value_states"][GIT_PUSH_AUTH] = "unset" if eff_push is None else "auto"
        state["provenance"][GIT_PUSH_AUTH] = "default"
    if not policy["anon_explicit"]:
        values[GIT_ANONYMOUS_ACCESS] = policy["effective_anonymous_access"]
        state["value_states"][GIT_ANONYMOUS_ACCESS] = "auto"
        state["provenance"][GIT_ANONYMOUS_ACCESS] = "default"
    conflict = dl44_policy_conflict_detail(values, state=state)
    if conflict is not None:
        code, key, message = conflict
        raise ConfigError(code, message, key)
    return state


# ---------------------------------------------------------------------------
# DL-28: MegaUI automation options and Feishu SSO key handling.
# ---------------------------------------------------------------------------
import base64 as _base64

FEISHU_ENABLED = "megaui.feishu.enabled"
FEISHU_APP_ID = "megaui.feishu.app_id"
FEISHU_APP_SECRET = "megaui.feishu.app_secret"
FEISHU_OTP_KEY = "megaui.feishu.otp_hmac_key"
AUTH_MODE = "megaui.auth.mode"

_DL28_NEW_OPTIONS = (
    (FEISHU_ENABLED, "boolean", False, "Enable Feishu SSO for MegaUI.", "FEISHU_ENABLED"),
    (FEISHU_APP_ID, "string", None, "Feishu application ID.", "FEISHU_APP_ID"),
    (FEISHU_APP_SECRET, "string", None, "Feishu application secret.", "FEISHU_APP_SECRET"),
    (FEISHU_OTP_KEY, "string", None, "32-byte unpadded base64url OTP HMAC key.", "ENTERPRISE_OTP_HMAC_KEY"),
    (AUTH_MODE, "enum", "legacy", "MegaUI authentication mode.", "MEGA2_AUTH_MODE"),
    ("megaui.email.enabled", "boolean", False, "Enable MegaUI email delivery.", "MEGA2_EMAIL_ENABLED"),
    ("megaui.oauth.enabled", "boolean", False, "Enable MegaUI OAuth providers.", "MEGA2_OAUTH_ENABLED"),
    ("megaui.sms.enabled", "boolean", False, "Enable MegaUI SMS delivery.", "MEGA2_SMS_ENABLED"),
    ("megaui.sms.account_id", "string", None, "SMS provider account ID.", "MEGA2_SMS_ACCOUNT_ID"),
    ("megaui.sms.auth_token", "string", None, "SMS provider auth token.", "MEGA2_SMS_AUTH_TOKEN"),
)
_DL28_SECRET_KEYS = (FEISHU_APP_ID, FEISHU_APP_SECRET, FEISHU_OTP_KEY, "megaui.sms.auth_token")
_DL28_DEPRECATED_FEISHU_ALIASES = {
    "feishu.enabled": FEISHU_ENABLED,
    "feishu.client_id": FEISHU_APP_ID,
    "feishu.client_secret": FEISHU_APP_SECRET,
    "feishu.otp_hmac_key": FEISHU_OTP_KEY,
}
DEPRECATED_KEY_ALIASES.update(_DL28_DEPRECATED_FEISHU_ALIASES)
for _legacy_key, _canonical in _DL28_DEPRECATED_FEISHU_ALIASES.items():
    if _legacy_key in OPTIONS:
        OPTIONS[_legacy_key]["persist"] = False
        OPTIONS[_legacy_key]["deprecated_alias_for"] = _canonical
        if _legacy_key != "feishu.enabled":
            OPTIONS[_legacy_key]["secret"] = True
    if _canonical in OPTIONS:
        OPTIONS[_canonical]["canonicalizes_from"] = _legacy_key
for _dl28_key, _dl28_kind, _dl28_default, _dl28_desc, _dl28_env in _DL28_NEW_OPTIONS:
    if _dl28_key not in OPTIONS:
        OPTIONS[_dl28_key] = _option(
            _dl28_kind,
            _dl28_default,
            _dl28_desc,
            env=_dl28_env,
            aliases=[_dl28_env],
            secret=_dl28_key in _DL28_SECRET_KEYS,
            persist=_dl28_key not in _DL28_SECRET_KEYS,
        )
    else:
        OPTIONS[_dl28_key]["env"] = _dl28_env
        if _dl28_env not in OPTIONS[_dl28_key]["aliases"]:
            OPTIONS[_dl28_key]["aliases"].append(_dl28_env)
OPTIONS[AUTH_MODE]["choices"] = ["legacy", "enterprise"]

# TUI-only MegaUI items are registered with explicit MEGA2_* environment aliases
# (never generic unprefixed shell names like AI_API_KEY, SMTP_PORT, AUTH_MODE).
_DL28_ENV_ALIASES = {
    "megaui.site_name": "MEGA2_SITE_NAME",
    "megaui.admin_emails": "MEGA2_ADMIN_EMAILS",
    "megaui.email_provider": "MEGA2_EMAIL_PROVIDER",
    "megaui.email_from": "MEGA2_EMAIL_FROM",
    "megaui.smtp_host": "MEGA2_SMTP_HOST",
    "megaui.smtp_port": "MEGA2_SMTP_PORT",
    "megaui.smtp_user": "MEGA2_SMTP_USER",
    "megaui.smtp_password": "MEGA2_SMTP_PASS",
    "megaui.resend_key": "MEGA2_RESEND_API_KEY",
    "megaui.google_id": "MEGA2_GOOGLE_CLIENT_ID",
    "megaui.google_secret": "MEGA2_GOOGLE_CLIENT_SECRET",
    "megaui.github_id": "MEGA2_GITHUB_CLIENT_ID",
    "megaui.github_secret": "MEGA2_GITHUB_CLIENT_SECRET",
    "ai.base_url": "MEGA2_AI_BASE_URL",
    "ai.api_key": "MEGA2_AI_API_KEY",
    "ai.model": "MEGA2_AI_MODEL",
}
for _dl28_key, _dl28_env in _DL28_ENV_ALIASES.items():
    if _dl28_key in OPTIONS:
        OPTIONS[_dl28_key]["env"] = _dl28_env
        if _dl28_env not in OPTIONS[_dl28_key]["aliases"]:
            OPTIONS[_dl28_key]["aliases"].append(_dl28_env)

# Explicit Feishu MEGA2_* aliases in addition to the documented FEISHU_* names.
_DL28_EXTRA_FEISHU_ENV = {
    "MEGA2_FEISHU_ENABLED": FEISHU_ENABLED,
    "MEGA2_FEISHU_APP_ID": FEISHU_APP_ID,
    "MEGA2_FEISHU_APP_SECRET": FEISHU_APP_SECRET,
    "MEGA2_ENTERPRISE_OTP_HMAC_KEY": FEISHU_OTP_KEY,
    "MEGA2_MEGAUI_SYSTEM_ADMIN_EMAILS": "megaui.admin_emails",
}
for _dl28_env, _dl28_key in _DL28_EXTRA_FEISHU_ENV.items():
    if _dl28_key in OPTIONS and _dl28_env not in OPTIONS[_dl28_key]["aliases"]:
        OPTIONS[_dl28_key]["aliases"].append(_dl28_env)

# The 19 legacy `usage()` aliases stay untouched; only explicit MEGA2_* and
# Feishu-specific env vars resolve here (no ambient generic shell variables).
_DL28_ENV_MAP = {env: key for key, env in _DL28_ENV_ALIASES.items()}
for _dl28_key, _dl28_kind, _dl28_default, _dl28_desc, _dl28_env in _DL28_NEW_OPTIONS:
    _DL28_ENV_MAP[_dl28_env] = _dl28_key
_DL28_ENV_MAP.update(_DL28_EXTRA_FEISHU_ENV)

_DL28_BASE_ENVIRONMENT_VALUES = environment_values


def environment_values(environ):
    """Base 19-alias mapping plus explicit MEGA2_* and Feishu-specific env vars."""
    result = _DL28_BASE_ENVIRONMENT_VALUES(environ)
    for variable, key in _DL28_ENV_MAP.items():
        if variable not in environ or key not in OPTIONS:
            continue
        raw = environ[variable]
        if raw == "" and OPTIONS[key].get("env_empty") != "explicit":
            continue
        result[key] = raw
    return result


_DL28_OTP_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")


def _dl28_assert_otp_key(value):
    """Accept only canonical unpadded base64url encoding of exactly 32 bytes."""
    text = str(value)
    if not _DL28_OTP_RE.fullmatch(text) or "=" in text:
        raise ConfigError(
            "INVALID_OTP_HMAC_KEY",
            "ENTERPRISE_OTP_HMAC_KEY must be an unpadded base64url encoding of 32 bytes.",
            FEISHU_OTP_KEY,
        )
    try:
        raw = _base64.urlsafe_b64decode(text + "=")
    except Exception:
        raise ConfigError(
            "INVALID_OTP_HMAC_KEY",
            "ENTERPRISE_OTP_HMAC_KEY must be an unpadded base64url encoding of 32 bytes.",
            FEISHU_OTP_KEY,
        ) from None
    if len(raw) != 32 or _base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != text:
        raise ConfigError(
            "INVALID_OTP_HMAC_KEY",
            "ENTERPRISE_OTP_HMAC_KEY must be an unpadded base64url encoding of 32 bytes.",
            FEISHU_OTP_KEY,
        )
    return text


_DL28_BASE_COERCE = coerce_value


def coerce_value(key, value, schema=None, environ=None):
    """Base + DL-08/DL-44 coercion plus the DL-28 OTP key contract."""
    converted = _DL28_BASE_COERCE(key, value, schema=schema, environ=environ)
    if key == FEISHU_OTP_KEY and converted not in (None, ""):
        return _dl28_assert_otp_key(converted)
    return converted


def dl28_validate_feishu_credentials(state, schema=None):
    """Require valid, non-empty app_id and app_secret when Feishu is active or explicitly requested."""
    options = metadata(schema)
    if FEISHU_ENABLED not in options:
        return state
    values = state["values"]
    provenance = state.get("provenance") or {}
    feishu_prov = provenance.get(FEISHU_ENABLED)
    if values.get("deployment.mode") != "megaui":
        if not (values.get(FEISHU_ENABLED) and feishu_prov in ("cli", "config", "tui", "secret-file", "secret-fd")):
            if values.get(FEISHU_ENABLED):
                reset_value(state, FEISHU_ENABLED, schema=options)
            return state
    if values.get(FEISHU_ENABLED):
        missing = [
            key
            for key in (FEISHU_APP_ID, FEISHU_APP_SECRET)
            if not str(values.get(key) or "").strip()
        ]
        if missing:
            raise ConfigError(
                "FEISHU_CREDENTIALS_REQUIRED",
                "megaui.feishu.enabled requires %s." % ", ".join(missing),
                FEISHU_ENABLED,
            )
        for key in (FEISHU_APP_ID, FEISHU_APP_SECRET):
            raw = values.get(key)
            text = str(raw)
            if len(text) > 256 or any(ord(ch) <= 32 or ord(ch) == 127 or ch.isspace() for ch in text):
                raise ConfigError(
                    "INVALID_VALUE",
                    f"{key} must be at most 256 characters with no whitespace or ASCII control characters.",
                    key,
                )
    elif values.get(AUTH_MODE) == "enterprise":
        auth_prov = provenance.get(AUTH_MODE)
        if auth_prov in ("cli", "config", "tui", "env", "secret-file", "secret-fd"):
            raise ConfigError(
                "INVALID_VALUE",
                "megaui.auth.mode=enterprise requires megaui.feishu.enabled=true.",
                AUTH_MODE,
            )
    return state


_DL28_SAVED_FALLBACK_CTX = _contextvars.ContextVar("_dl28_saved_fallback_ctx", default=None)
_DL28_SAVED_FALLBACK_SENTINEL = object()
_DL28_BASE_READ_SAVED_VALUES = read_saved_values


def read_saved_values(path, schema=None, environ=None):
    """Read saved state plus optional DL_SAVED_* wizard fallbacks at saved precedence."""
    if path is _DL28_SAVED_FALLBACK_SENTINEL:
        vals = {}
    else:
        vals = _DL28_BASE_READ_SAVED_VALUES(path, schema=schema, environ=environ)
    fallback = _DL28_SAVED_FALLBACK_CTX.get()
    if fallback:
        merged = dict(vals)
        for key, raw in fallback.items():
            canonical = DEPRECATED_KEY_ALIASES.get(key, key)
            if canonical not in merged:
                merged[canonical] = raw
        return merged
    return vals


_DL28_PERSIST_ONLY_CTX = _contextvars.ContextVar("_dl28_persist_only_ctx", default=False)
_DL28_BASE_DERIVE = derive_values


def derive_values(state, schema=None, environ=None, *, validate_ports=True, require_external_secrets=True):
    """Base + earlier guards plus the Feishu credential requirement."""
    state = _DL28_BASE_DERIVE(state, schema=schema, environ=environ, validate_ports=validate_ports, require_external_secrets=require_external_secrets)
    if _DL28_PERSIST_ONLY_CTX.get():
        return state
    return dl28_validate_feishu_credentials(state, schema=schema)


_DL28_BASE_STATE_DOCUMENT = state_document


def state_document(state, redact=False, schema=None):
    """Keep the R3 redact default, but never export live DL-28 Feishu secrets."""
    document = _DL28_BASE_STATE_DOCUMENT(state, redact=redact, schema=schema)
    values = document.get("values") or {}
    for key in (*_DL28_SECRET_KEYS, "feishu.client_id", "feishu.client_secret", "feishu.otp_hmac_key"):
        if values.get(key) not in (None, ""):
            values[key] = REDACTED
    return document


# ---------------------------------------------------------------------------
# DL-29: tls.mode=custom certificate/key/CA inputs.
# ---------------------------------------------------------------------------

TLS_MODE = "tls.mode"
TLS_CERT_FILE = "tls.cert_file"
TLS_KEY_FILE = "tls.key_file"
TLS_CA_FILE = "tls.ca_file"

_DL29_NEW_OPTIONS = (
    (TLS_MODE, "enum", "auto-ca", "TLS material source.", "MEGA2_TLS_MODE"),
    (TLS_CERT_FILE, "path", None, "Server certificate for tls.mode=custom.", "MEGA2_TLS_CERT_FILE"),
    (TLS_KEY_FILE, "path", None, "Server private key for tls.mode=custom.", "MEGA2_TLS_KEY_FILE"),
    (TLS_CA_FILE, "path", None, "Optional CA chain for tls.mode=custom.", "MEGA2_TLS_CA_FILE"),
)
_DL29_ENV_MAP = {}
for _dl29_key, _dl29_kind, _dl29_default, _dl29_desc, _dl29_env in _DL29_NEW_OPTIONS:
    if _dl29_key not in OPTIONS:
        OPTIONS[_dl29_key] = _option(_dl29_kind, _dl29_default, _dl29_desc, env=_dl29_env, aliases=[_dl29_env])
    else:
        OPTIONS[_dl29_key]["env"] = _dl29_env
        if _dl29_env not in OPTIONS[_dl29_key]["aliases"]:
            OPTIONS[_dl29_key]["aliases"].append(_dl29_env)
    _DL29_ENV_MAP[_dl29_env] = _dl29_key
OPTIONS[TLS_MODE]["choices"] = ["auto-ca", "custom"]

_DL29_BASE_ENVIRONMENT_VALUES = environment_values


def environment_values(environ):
    """Earlier alias mapping plus the DL-29 TLS environment aliases."""
    result = _DL29_BASE_ENVIRONMENT_VALUES(environ)
    for variable, key in _DL29_ENV_MAP.items():
        if variable not in environ or key not in OPTIONS:
            continue
        raw = environ[variable]
        if raw == "" and OPTIONS[key].get("env_empty") != "explicit":
            continue
        result[key] = raw
    return result


_DL29_BASE_DERIVE = derive_values


def derive_values(state, schema=None, environ=None, *, validate_ports=True, require_external_secrets=True):
    """Earlier guards plus the tls.mode=custom material requirement."""
    state = _DL29_BASE_DERIVE(
        state,
        schema=schema,
        environ=environ,
        validate_ports=validate_ports,
        require_external_secrets=require_external_secrets,
    )
    options = metadata(schema)
    if TLS_MODE not in options:
        return state
    values = state["values"]
    if values.get(TLS_MODE) == "custom":
        missing = [key for key in (TLS_CERT_FILE, TLS_KEY_FILE) if not str(values.get(key) or "").strip()]
        if missing:
            raise ConfigError(
                "TLS_CUSTOM_FILES_REQUIRED",
                "tls.mode=custom requires %s." % ", ".join(missing),
                TLS_MODE,
            )
    return state


HUB_SECTIONS = (
    ("deployment", "部署", "Deployment"),
    ("images", "镜像", "Images"),
    ("storage", "数据路径", "Storage"),
    ("ports", "端口", "Ports"),
    ("access", "访问与功能", "Access"),
    ("database", "数据库", "Database"),
    ("product", "产品与登录", "Product"),
    ("secrets", "秘钥", "Secrets"),
)

_HUB_PREFIXES = (
    ("secrets.", "secrets"),
    ("ports.", "ports"),
    ("images.", "images"),
    ("paths.", "storage"),
    ("artifacts.", "storage"),
    ("runtime.", "deployment"),
    ("git.", "access"),
    ("database.", "database"),
    ("access.", "access"),
    ("gateway.", "access"),
    ("features.", "access"),
    ("oci.", "access"),
    ("ssh.", "ports"),
    ("feishu.", "product"),
    ("megaui.", "product"),
    ("mega2.", "product"),
    ("ai.", "product"),
    ("test.", "product"),
    ("tls.", "access"),
    ("cedar.", "product"),
    ("monorepo.", "product"),
    ("bot_auth.", "product"),
    ("traces.", "product"),
    ("deployment.", "deployment"),
    ("ui.", "deployment"),
    ("compose.", "deployment"),
)


def hub_section(key):
    for prefix, section in _HUB_PREFIXES:
        if key.startswith(prefix):
            return section
    upper = key.upper()
    if "SECRET" in upper or "PASSWORD" in upper or "TOKEN" in upper or "_KEY" in upper:
        return "secrets"
    return "product"
