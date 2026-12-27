"""Reversible-write suite for `deploy-local.sh test --mode=reversible-write`.

Only the six resource classes verified against the Mega2 routers may create
and delete: tag, access token, SSH key, GPG key, webhook and empty OCI upload
session. Every create HTTP request is preceded by a durable intent entry
written into a 0700 project directory, and temporary credentials never reach
standard output in plaintext. The public CLI stays closed with
REVERSIBLE_WRITE_NOT_YET_ENABLED until DL-128.
"""
from __future__ import annotations

import fcntl
import inspect
import json
import os
import re
import secrets
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DLTEST_PREFIX = "dltest-"
INTENT_DIR_MODE = 0o700
INTENT_FILE_MODE = 0o600
INTENT_FILE_NAME = "test-intents.ndjson"
DEFAULT_INTENT_DIRNAME = ".deploy-local-test-intents"
REDACTED = "<redacted>"
_INTENT_CRITICAL = 0
_PENDING_SIGNAL = {"name": None, "busy": False}
REVERSIBLE_WRITE_NOT_YET_ENABLED = "REVERSIBLE_WRITE_NOT_YET_ENABLED"

RESOURCE_CLASSES = ("tag", "access_token", "ssh_key", "gpg_key", "webhook", "oci_upload")
FEATURE_FOR_RESOURCE = {
    "tag": None,
    "access_token": None,
    "webhook": None,
    "ssh_key": "ssh",
    "gpg_key": "gpg",
    "oci_upload": "oci",
}
DELETED_WITHOUT_CONTRACT = ("git_push", "change_list", "oci_manifest", "artifact", "trace")
# Statuses below are the values the Mega2 routers return.
DELETE_STATUS = {
    "tag": 200,
    "access_token": 200,
    "ssh_key": 200,
    "gpg_key": 200,
    "webhook": 200,
    "oci_upload": 204,
}
CREATE_STATUS = {
    "tag": 200,
    "access_token": 200,
    "webhook": 200,
    "oci_upload": 202,
}
CLI_ENABLED = False
_ACTIVE_SECRETS = []
COOKIE_PATH_PREFIXES = (
    "/api/v1/user/token",
    "/api/v1/user/ssh",
    "/api/v1/gpg/",
)
TOKEN_GENERATE_FAILED = "token generate failed"
TOKEN_LIST_FAILED = "token listing failed"


def _flag(value):
    """Normalize deployment booleans. The string false stays disabled."""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def _credential(value):
    """Accept only a non-empty string credential."""
    if not isinstance(value, str):
        return ""
    return value.strip()


def _cookie_path(path):
    target = str(path or "")
    if target.startswith("http://") or target.startswith("https://"):
        marker = target.find("/", target.find("://") + 3)
        target = target[marker:] if marker >= 0 else "/"
    return any(target.startswith(prefix) for prefix in COOKIE_PATH_PREFIXES)


class ModeGateError(ValueError):
    """CLI entry refused with a stable code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def cli_gate():
    """`test --mode=reversible-write` stays closed until DL-128 opens it."""
    if not CLI_ENABLED:
        raise ModeGateError(
            REVERSIBLE_WRITE_NOT_YET_ENABLED,
            "test --mode=reversible-write is not enabled until DL-128 opens the CLI gate",
        )
    return True


@dataclass(frozen=True)
class Contract:
    resource: str
    locator: str
    create_method: str
    create_path: str
    delete_method: str
    delete_path: str
    delete_status: int
    create_status: int
    auth: str
    payload_fields: tuple = ()
    list_path: str = ""


CONTRACTS = {
    "tag": Contract(
        "tag", "tag_name", "POST", "/api/v1/tags", "DELETE", "/api/v1/tags/{name}",
        DELETE_STATUS["tag"], CREATE_STATUS["tag"], "required", ("name", "target"),
        "/api/v1/tags/list",
    ),
    "access_token": Contract(
        "access_token", "numeric_id", "POST", "/api/v1/user/token/generate",
        "DELETE", "/api/v1/user/token/{key_id}", DELETE_STATUS["access_token"],
        CREATE_STATUS["access_token"], "required", ("expires_in_days",),
        "/api/v1/user/token/list",
    ),
    "ssh_key": Contract(
        "ssh_key", "numeric_id", "POST", "/api/v1/user/ssh",
        "DELETE", "/api/v1/user/ssh/{key_id}", DELETE_STATUS["ssh_key"], 200,
        "required", ("title", "ssh_key"), "/api/v1/user/ssh/list",
    ),
    "gpg_key": Contract(
        "gpg_key", "key_id", "POST", "/api/v1/gpg/add",
        "DELETE", "/api/v1/gpg/remove", DELETE_STATUS["gpg_key"], 200,
        "required", ("key_id",), "/api/v1/gpg/list",
    ),
    "webhook": Contract(
        "webhook", "numeric_id", "POST", "/api/v1/webhooks",
        "DELETE", "/api/v1/webhooks/{id}", DELETE_STATUS["webhook"],
        CREATE_STATUS["webhook"], "required",
        ("target_url", "secret", "event_types", "active"), "/api/v1/webhooks",
    ),
    "oci_upload": Contract(
        "oci_upload", "uuid", "POST", "/v2/{repo}/blobs/uploads/",
        "DELETE", "/v2/{repo}/blobs/uploads/{uuid}", DELETE_STATUS["oci_upload"],
        CREATE_STATUS["oci_upload"], "required", (), "",
    ),
}

_PATH_RULES = (
    ("POST", re.compile(r"^/api/v1/tags$")),
    ("DELETE", re.compile(r"^/api/v1/tags/[^/]+$")),
    ("GET", re.compile(r"^/api/v1/tags/list(?:\?.*)?$")),
    ("POST", re.compile(r"^/api/v1/user/token/generate$")),
    ("GET", re.compile(r"^/api/v1/user/token/list(?:\?.*)?$")),
    ("DELETE", re.compile(r"^/api/v1/user/token/[0-9]+$")),
    ("POST", re.compile(r"^/api/v1/webhooks$")),
    ("GET", re.compile(r"^/api/v1/webhooks(?:\?.*)?$")),
    ("DELETE", re.compile(r"^/api/v1/webhooks/[0-9]+$")),
    ("POST", re.compile(r"^/v2/.+/blobs/uploads/$")),
    ("DELETE", re.compile(r"^/v2/.+/blobs/uploads/[^/]+$")),
    ("POST", re.compile(r"^/api/v1/user/ssh$")),
    ("GET", re.compile(r"^/api/v1/user/ssh/list(?:\?.*)?$")),
    ("DELETE", re.compile(r"^/api/v1/user/ssh/[0-9]+$")),
    ("POST", re.compile(r"^/api/v1/gpg/add$")),
    ("GET", re.compile(r"^/api/v1/gpg/list$")),
    ("DELETE", re.compile(r"^/api/v1/gpg/remove$")),
)


@dataclass(frozen=True)
class ReversibleCase:
    case: str
    group: str
    module: str
    title: str
    run: object
    skip_reason: str = ""


class SecretHandle:
    """Temporary credential wrapper: formatting never reveals the plaintext."""

    def __init__(self, value):
        self._value = str(value)
        remember_secret(self._value)

    def reveal(self):
        return self._value

    def __repr__(self):
        return REDACTED

    def __str__(self):
        return REDACTED


def remember_secret(value):
    text = str(value or "")
    if text and text not in _ACTIVE_SECRETS:
        _ACTIVE_SECRETS.append(text)


def clear_secrets():
    _ACTIVE_SECRETS[:] = []


def active_secrets():
    return list(_ACTIVE_SECRETS)


def redact(text, secrets_):
    """Replace every temporary credential in `text` with the redaction marker."""
    out = str(text)
    for secret in secrets_:
        value = secret.reveal() if isinstance(secret, SecretHandle) else str(secret)
        if value:
            out = out.replace(value, REDACTED)
    return out


def asset_id(resource):
    return DLTEST_PREFIX + resource.replace("_", "-") + "-" + secrets.token_hex(6)


def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_intent_root(plan=None):
    """0700 project directory. Never the process working directory."""
    plan = plan or {}
    targets = plan.get("targets") or {}
    root = targets.get("intent_root") or plan.get("state_dir") or plan.get("authority_root")
    if not root:
        raise ModeGateError("INTENT_ROOT_REQUIRED", "intent root must be the project directory")
    return str(root)


class IntentLog:
    """Durable intent log inside a 0700 project directory."""

    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / INTENT_FILE_NAME

    def _refuse_symlink(self, path, label):
        if path.is_symlink():
            raise ModeGateError("INTENT_UNSAFE_PATH", label + " must not be a symlink")

    def prepare(self):
        self._refuse_symlink(self.root, "intent directory")
        self._refuse_symlink(self.path, "intent log")
        if self.root.exists():
            if not self.root.is_dir():
                raise ModeGateError("INTENT_UNSAFE_PATH", "intent root must be a directory")
            mode = stat.S_IMODE(self.root.stat().st_mode)
            if mode != INTENT_DIR_MODE:
                raise ModeGateError("INTENT_DIR_MODE", "intent directory must be 0700")
        else:
            parent = self.root.parent
            self.root.mkdir(parents=True, mode=INTENT_DIR_MODE)
            os.chmod(self.root, INTENT_DIR_MODE)
            if parent.exists():
                dir_fd = os.open(str(parent), os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
        if self.path.exists():
            self._validate_file()
        return self.path

    def _validate_file(self):
        self._refuse_symlink(self.path, "intent log")
        info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ModeGateError("INTENT_UNSAFE_PATH", "intent log must be a regular file")
        mode = stat.S_IMODE(info.st_mode)
        if mode != INTENT_FILE_MODE:
            raise ModeGateError("INTENT_FILE_MODE", "intent log must be 0600")

    def _lock(self):
        global _INTENT_CRITICAL
        self.prepare()
        existed = self.path.exists()
        if existed:
            self._validate_file()
        handle = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, INTENT_FILE_MODE)
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode):
                raise ModeGateError("INTENT_UNSAFE_PATH", "intent log must be a regular file")
            current = stat.S_IMODE(info.st_mode)
            if existed and current != INTENT_FILE_MODE:
                raise ModeGateError("INTENT_FILE_MODE", "intent log must be 0600")
            if current != INTENT_FILE_MODE:
                if current != 0:
                    raise ModeGateError("INTENT_FILE_MODE", "intent log must be 0600")
                os.fchmod(handle, INTENT_FILE_MODE)
            checked = os.fstat(handle)
            if stat.S_IMODE(checked.st_mode) != INTENT_FILE_MODE:
                raise ModeGateError("INTENT_FILE_MODE", "intent log must be 0600")
            fcntl.flock(handle, fcntl.LOCK_EX)
            _INTENT_CRITICAL += 1
            return handle
        except Exception:
            os.close(handle)
            raise

    def _unlock(self, handle):
        global _INTENT_CRITICAL
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)
            if _INTENT_CRITICAL > 0:
                _INTENT_CRITICAL -= 1
            _drain_pending_signal()

    def _read_locked(self, handle):
        os.lseek(handle, 0, os.SEEK_SET)
        chunks = []
        while True:
            piece = os.read(handle, 65536)
            if not piece:
                break
            chunks.append(piece)
        return b"".join(chunks)

    def _parse_rows(self, raw):
        if raw and not raw.endswith(b"\n"):
            raise ModeGateError("INTENT_PARTIAL_TAIL", "intent log ends with an unterminated line")
        rows = []
        for line in raw.decode("utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def record(self, intent):
        """Validate, append, and fsync the file and directory before any create."""
        if not str(intent.get("asset", "")).startswith(DLTEST_PREFIX):
            raise ModeGateError("INTENT_ASSET_REQUIRED", "intent asset must carry the " + DLTEST_PREFIX + " marker")
        handle = self._lock()
        previous = 0
        try:
            raw = self._read_locked(handle)
            previous = len(raw)
            rows = self._parse_rows(raw)
            asset = intent.get("asset")
            if any(isinstance(row, dict) and row.get("asset") == asset for row in rows):
                raise ModeGateError("INTENT_DUPLICATE_ASSET", "intent asset is already recorded")
            stamped = dict(intent)
            if not str(stamped.get("at") or "").strip():
                stamped["at"] = _utc_now()
            line = json.dumps(stamped, sort_keys=True) + "\n"
            payload = line.encode("utf-8")
            os.lseek(handle, 0, os.SEEK_END)
            view = memoryview(payload)
            while view:
                written = os.write(handle, view)
                if written is None or written <= 0:
                    raise ModeGateError("INTENT_WRITE_FAILED", "intent log write made no progress")
                view = view[written:]
            os.fsync(handle)
        except Exception:
            try:
                os.ftruncate(handle, previous)
                os.fsync(handle)
            except OSError:
                pass
            raise
        finally:
            self._unlock(handle)
        dir_fd = os.open(str(self.root), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return intent["asset"]

    def _append_locked_payload(self, handle, stamped):
        previous = 0
        raw = self._read_locked(handle)
        previous = len(raw)
        line = json.dumps(stamped, sort_keys=True) + "\n"
        payload = line.encode("utf-8")
        os.lseek(handle, 0, os.SEEK_END)
        view = memoryview(payload)
        try:
            while view:
                written = os.write(handle, view)
                if written is None or written <= 0:
                    raise ModeGateError("INTENT_WRITE_FAILED", "intent log write made no progress")
                view = view[written:]
            os.fsync(handle)
        except Exception:
            try:
                os.ftruncate(handle, previous)
                os.fsync(handle)
            except OSError:
                pass
            raise
        return previous

    def append_update(self, intent):
        """Append a locator or completion row for an asset already recorded."""
        if not str(intent.get("asset", "")).startswith(DLTEST_PREFIX):
            raise ModeGateError("INTENT_ASSET_REQUIRED", "intent asset must carry the " + DLTEST_PREFIX + " marker")
        handle = self._lock()
        try:
            raw = self._read_locked(handle)
            rows = self._parse_rows(raw)
            asset = intent.get("asset")
            if not any(isinstance(row, dict) and row.get("asset") == asset for row in rows):
                raise ModeGateError("INTENT_ASSET_REQUIRED", "intent update requires a recorded asset")
            if any(isinstance(row, dict) and row.get("asset") == asset and row.get("done") is True for row in rows):
                if intent.get("done") is True:
                    return asset
                raise ModeGateError("INTENT_DUPLICATE_ASSET", "intent asset is already retired")
            stamped = dict(intent)
            if not str(stamped.get("at") or "").strip():
                stamped["at"] = _utc_now()
            self._append_locked_payload(handle, stamped)
        finally:
            self._unlock(handle)
        dir_fd = os.open(str(self.root), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return intent["asset"]

    def entries(self):
        self.prepare()
        if not self.path.exists():
            return []
        handle = self._lock()
        try:
            return self._parse_rows(self._read_locked(handle))
        finally:
            self._unlock(handle)

    def folded_entries(self):
        return fold_intent_entries(self.entries())


def path_allowed(method, path):
    verb = str(method).upper()
    target = str(path)
    return any(verb == allowed and pattern.match(target) for allowed, pattern in _PATH_RULES)


def _template_match(template, path):
    pattern = "^" + re.escape(template) + "$"
    pattern = pattern.replace(r"\{name\}", r"[^/]+")
    pattern = pattern.replace(r"\{key_id\}", r"[0-9]+")
    pattern = pattern.replace(r"\{id\}", r"[0-9]+")
    pattern = pattern.replace(r"\{repo\}", r".+")
    pattern = pattern.replace(r"\{uuid\}", r"[^/]+")
    pattern = pattern.replace(r"\{project\}", r"[^/]+")
    return re.match(pattern, str(path)) is not None


def _arity(transport):
    try:
        signature = inspect.signature(transport)
    except (TypeError, ValueError):
        return 3
    count = 0
    for param in signature.parameters.values():
        if param.kind == param.VAR_POSITIONAL:
            return 4
        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD):
            count += 1
    return count


def _encode_body(body):
    if body is None or isinstance(body, (bytes, bytearray)):
        return body
    if isinstance(body, str):
        return body.encode("utf-8")
    return json.dumps(body).encode("utf-8")


class ReversibleWriter:
    """Client bound to CONTRACTS. Refuses writes that fail the whitelist."""

    def __init__(self, transport, intent_log, *, base_url="", headers=None, plan=None):
        if not callable(transport):
            raise ValueError("transport must be callable")
        self.transport = transport
        self.intent_log = intent_log
        self.base_url = str(base_url or "")
        self.headers = dict(headers or {})
        self.plan = plan
        self.calls = []

    def _headers_for(self, path):
        if self.plan is not None:
            return auth_headers(self.plan, path=path)
        return dict(self.headers)

    def _dispatch(self, method, path, body=None):
        verb = str(method).upper()
        if not path_allowed(verb, path):
            raise ModeGateError("WRITE_NOT_WHITELISTED", "request is outside the reversible whitelist: " + verb + " " + str(path))
        self.calls.append((verb, path))
        if _arity(self.transport) >= 4:
            url = path if str(path).startswith("http") else (self.base_url.rstrip("/") + path)
            headers = self._headers_for(path)
            if body is not None and "Content-Type" not in headers:
                headers["Content-Type"] = "application/json"
            return self.transport(verb, url, headers, _encode_body(body))
        return self.transport(verb, path, body)

    def send(self, method, path, body=None, intent=None):
        verb = str(method).upper()
        if verb in ("POST", "PUT", "PATCH"):
            if intent is None:
                raise ModeGateError("CREATE_WITHOUT_INTENT", "create request requires an intent entry")
            resource = str(intent.get("resource") or "")
            contract = CONTRACTS.get(resource)
            if contract is None or str(contract.create_method) != verb or not _template_match(contract.create_path, path):
                raise ModeGateError("WRITE_NOT_WHITELISTED", "create does not match the contract for " + resource)
            self.intent_log.record(intent)
            rows = self.intent_log.entries()
            if not any(isinstance(row, dict) and row.get("asset") == intent.get("asset") for row in rows):
                raise ModeGateError("INTENT_NOT_DURABLE", "intent was not visible after record")
        return self._dispatch(verb, path, body)

    def create(self, path, body, intent):
        resource = str((intent or {}).get("resource") or "")
        contract = CONTRACTS.get(resource)
        if contract is None:
            raise ModeGateError("WRITE_NOT_WHITELISTED", "create resource is not whitelisted: " + resource)
        if str(contract.create_method) != "POST" or not _template_match(contract.create_path, path):
            raise ModeGateError("WRITE_NOT_WHITELISTED", "create path does not match the contract for " + resource)
        return self.send("POST", path, body, intent)

    def delete(self, path, expected_status, body=None, resource=None):
        if not resource:
            raise ModeGateError("WRITE_NOT_WHITELISTED", "delete requires a contract resource")
        contract = CONTRACTS.get(resource)
        if contract is None or not _template_match(contract.delete_path, path):
            raise ModeGateError("WRITE_NOT_WHITELISTED", "delete path does not match the contract")
        if int(expected_status) != int(contract.delete_status):
            raise ModeGateError("WRITE_NOT_WHITELISTED", "delete status does not match the contract")
        response = self.send("DELETE", path, body)
        status = status_of(response)
        if status != expected_status:
            raise AssertionError("DELETE " + path + " returned " + str(status) + ", expected " + str(expected_status))
        if int(expected_status) != 204:
            common_data(response)
        return status

    def read(self, path):
        return self.send("GET", path)


def status_of(response):
    if isinstance(response, dict):
        return int(response.get("status", 0))
    return int(getattr(response, "status", 0))


def headers_of(response):
    if isinstance(response, dict):
        raw = response.get("headers") or {}
    else:
        raw = getattr(response, "headers", {}) or {}
    return {str(key).lower(): value for key, value in dict(raw).items()}


def payload_of(response):
    if isinstance(response, dict):
        body = response.get("body")
    else:
        body = getattr(response, "body", None)
        if body is None and hasattr(response, "json"):
            return response.json()
    if isinstance(body, (bytes, bytearray)):
        if not body:
            return None
        return json.loads(body.decode("utf-8"))
    if isinstance(body, str):
        if not body:
            return None
        return json.loads(body)
    return body


def common_data(response):
    """Unwrap a CommonResult envelope. The payload lives in `data`."""
    body = payload_of(response)
    if isinstance(body, dict) and "req_result" in body:
        if body.get("req_result") is not True:
            raise AssertionError("CommonResult req_result is not true")
        return body.get("data")
    raise AssertionError("response is not a CommonResult envelope")


def require_success(response, expected):
    status = status_of(response)
    if status != expected:
        raise AssertionError("expected status " + str(expected) + ", got " + str(status))
    return response


def whitelisted(resource):
    return resource in CONTRACTS


def cookie_of(plan):
    auth = plan.get("auth") or {}
    return _credential(auth.get("cookie"))


def bearer_of(plan):
    auth = plan.get("auth") or {}
    token = _credential(auth.get("token")) or _credential(auth.get("bearer"))
    if token:
        return token
    authorization = auth.get("authorization")
    if isinstance(authorization, str):
        text = authorization.strip()
        if text.lower().startswith("bearer "):
            return text[7:].strip()
    return ""


def _bearer_present(plan):
    return bool(bearer_of(plan))


def _cookie_present(plan):
    return bool(cookie_of(plan))


def oci_user_tokens_mounted(plan):
    """storage-only token routes exist only through merge_oci_user_tokens."""
    features = plan.get("features") or {}
    auth = plan.get("auth") or {}
    targets = plan.get("targets") or {}
    accept = _flag(features.get("tokens")) or _flag(auth.get("accept_user_tokens"))
    website = str(auth.get("website_api_base_url") or targets.get("website_api_base_url") or "").strip()
    return bool(_flag(features.get("oci")) and accept and website)


def shape_matrix(plan):
    """Shape x auth x resource decisions, including deferred SSH/GPG rows."""
    mode = str(plan.get("mode") or "megaui")
    features = plan.get("features") or {}
    matrix = {}
    for resource in RESOURCE_CLASSES:
        reason = ""
        if resource == "ssh_key":
            if not _flag(features.get("ssh")):
                reason = "ssh-disabled"
            elif mode == "storage-only":
                reason = "storage-only-no-ssh"
            else:
                reason = "deferred-dl-128"
        elif resource == "gpg_key":
            if not _flag(features.get("gpg")):
                reason = "gpg-disabled"
            elif mode == "storage-only":
                reason = "storage-only-no-gpg"
            else:
                reason = "deferred-dl-128"
        elif resource == "webhook":
            if mode == "storage-only":
                reason = "storage-only-no-webhook"
            elif not _bearer_present(plan):
                reason = "auth-required"
        elif resource == "access_token":
            if mode == "storage-only" and not oci_user_tokens_mounted(plan):
                reason = "storage-only-no-user-tokens"
            elif not _cookie_present(plan):
                reason = "session-required"
        elif resource == "oci_upload":
            if not _flag(features.get("oci")):
                reason = "oci-disabled"
            elif not _bearer_present(plan):
                reason = "auth-required"
        elif resource == "tag":
            if not _bearer_present(plan):
                reason = "auth-required"
        matrix[resource] = reason
    return matrix


def webhook_payload(url, secret="dltest-webhook-secret"):
    """webhook_router.rs CreateWebhookRequest: active false and no name."""
    return {
        "target_url": url,
        "secret": secret,
        "event_types": ["cl.created"],
        "active": False,
    }


def mask_listed_token(value):
    """Same mask as Mega2 ListToken::from: replace plaintext[7:32]."""
    text = str(value)
    if len(text) >= 32:
        return text[:7] + "-******-" + text[32:]
    return "******"


def resolve_access_token_id(listing, token):
    """Resolve the numeric id from a listing by the Mega2 masked token form."""
    if not isinstance(listing, dict) or "req_result" not in listing:
        raise AssertionError("token listing is not a CommonResult envelope")
    if listing.get("req_result") is not True:
        raise AssertionError("token listing req_result is not true")
    items = listing.get("data")
    if not isinstance(items, list):
        raise AssertionError("token listing is not a list")
    value = token.reveal() if isinstance(token, SecretHandle) else str(token)
    if not value:
        raise AssertionError("token plaintext is empty")
    if (not value.isascii()) or len(value) < 32:
        raise AssertionError("token is too short for a discriminating Mega2 mask")
    masked = mask_listed_token(value)
    if masked == "******" or "-******-" not in masked:
        raise AssertionError("token mask is not discriminating")
    matches = []
    for item in items:
        if not isinstance(item, dict):
            raise AssertionError("token listing entry is not an object")
        listed = item.get("token")
        if listed == "******":
            continue
        if isinstance(listed, str) and listed == masked:
            matches.append(item)
    if len(matches) != 1:
        raise AssertionError("expected exactly one token listing match")
    identifier = matches[0].get("id")
    if isinstance(identifier, bool) or not isinstance(identifier, int):
        raise AssertionError("token listing id is not a non-bool integer")
    return identifier


def upload_uuid(response):
    """OCI upload UUID comes from Docker-Upload-UUID or Location, never the body."""
    require_success(response, CREATE_STATUS["oci_upload"])
    headers = headers_of(response)
    uuid = headers.get("docker-upload-uuid")
    if uuid:
        return str(uuid)
    location = str(headers.get("location") or "")
    marker = "/blobs/uploads/"
    if marker in location:
        tail = location.rsplit(marker, 1)[-1].strip("/")
        if tail:
            return tail
    raise AssertionError("upload session response carried no uuid")


def auth_headers(plan, path=None, resource=None):
    """Cookie session for LoginUser routes; Bearer for tag, webhook, and OCI."""
    use_cookie = False
    if resource in ("access_token", "ssh_key", "gpg_key"):
        use_cookie = True
    elif path is not None and _cookie_path(path):
        use_cookie = True
    if use_cookie:
        cookie = cookie_of(plan)
        if cookie:
            remember_secret(cookie)
            return {"Cookie": cookie}
        return {}
    token = bearer_of(plan)
    if token:
        remember_secret(token)
        return {"Authorization": "Bearer " + token}
    return {}


def _http_of(transport):
    """Return the HTTP callable. Dict transports keep listing probes optional."""
    if transport is None:
        return None
    if isinstance(transport, dict):
        http = transport.get("http")
        if http is None:
            return None
        if not callable(http):
            raise ValueError("transport http must be callable")
        return http
    return transport


def _writer(plan, transport):
    root = default_intent_root(plan)
    if isinstance(transport, dict) and transport.get("intent_root"):
        root = str(transport.get("intent_root"))
        targets = dict(plan.get("targets") or {})
        if not targets.get("intent_root"):
            plan = dict(plan)
            targets["intent_root"] = root
            plan["targets"] = targets
    log = IntentLog(root)
    http = _http_of(transport)
    if not callable(http):
        raise ValueError("transport must be callable")
    base = str((plan.get("targets") or {}).get("core") or "")
    return log, ReversibleWriter(
        http, log, base_url=base, headers=auth_headers(plan, path="/api/v1/tags"), plan=plan,
    )


def _intent_fields(plan, resource, asset, **extra):
    row = {
        "asset": asset,
        "resource": resource,
        "project": str(plan.get("project") or ""),
        "run_id": str(plan.get("run_id") or ""),
    }
    row.update(extra)
    return row


def _persist_locator(log, plan, resource, asset, **fields):
    log.append_update(_intent_fields(plan, resource, asset, **fields))


def _retire_asset(log, plan, resource, asset, **fields):
    log.append_update(_intent_fields(plan, resource, asset, done=True, **fields))


def fold_intent_entries(entries):
    """Merge later locator rows onto the first record for each asset."""
    folded = {}
    order = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        asset = str(entry.get("asset") or "")
        if not asset:
            continue
        if asset not in folded:
            folded[asset] = dict(entry)
            order.append(asset)
            continue
        current = folded[asset]
        for key, value in entry.items():
            if value in (None, ""):
                continue
            current[key] = value
        if entry.get("done") is True:
            current["done"] = True
    return [folded[asset] for asset in order]


def intent_in_critical():
    return _INTENT_CRITICAL > 0


def _drain_pending_signal():
    name = _PENDING_SIGNAL.get("name")
    if not name or _PENDING_SIGNAL.get("busy") or intent_in_critical():
        return
    callback = _PENDING_SIGNAL.get("callback")
    if not callable(callback):
        return
    _PENDING_SIGNAL["busy"] = True
    try:
        callback(name)
    finally:
        _PENDING_SIGNAL["busy"] = False
        _PENDING_SIGNAL["name"] = None


def _plan_repo(plan):
    return plan.get("project") or "project"


def _case_whitelist(plan, transport):
    if set(CONTRACTS) != set(RESOURCE_CLASSES):
        raise AssertionError("contract table drifted from the whitelisted classes")
    for resource in DELETED_WITHOUT_CONTRACT:
        if whitelisted(resource):
            raise AssertionError("resource outside the whitelist: " + resource)
    for resource, contract in CONTRACTS.items():
        if contract.delete_status != DELETE_STATUS[resource]:
            raise AssertionError("delete status drifted for " + resource)
        if resource in CREATE_STATUS and contract.create_status != CREATE_STATUS[resource]:
            raise AssertionError("create status drifted for " + resource)
    if CONTRACTS["tag"].create_path != "/api/v1/tags" or CONTRACTS["tag"].delete_path != "/api/v1/tags/{name}":
        raise AssertionError("tag contract drifted from tag_router")
    if CONTRACTS["access_token"].delete_status != 200 or CONTRACTS["ssh_key"].delete_status != 200:
        raise AssertionError("user_router delete status drifted")
    return {"classes": len(CONTRACTS)}


def _case_shape_matrix(plan, transport):
    matrix = shape_matrix(plan)
    unknown = sorted(set(matrix) - set(RESOURCE_CLASSES))
    if unknown:
        raise AssertionError("matrix contains unknown resources")
    if not matrix.get("ssh_key") or not matrix.get("gpg_key"):
        raise AssertionError("deferred SSH/GPG cases must carry a skip reason")
    return {"applicable": sorted(k for k, v in matrix.items() if not v), "matrix": matrix}


def _case_webhook(plan, transport):
    log, writer = _writer(plan, transport)
    payload = webhook_payload("https://hooks.example.test/dltest")
    if "name" in payload:
        raise AssertionError("webhook payload must not carry a name field")
    if payload["active"] is not False:
        raise AssertionError("webhook payload must be inactive")
    if payload.get("event_types") not in (["cl.created"], ["*"]):
        raise AssertionError("webhook event_types must be a source-verified event")
    identifier = asset_id("webhook")
    create = writer.create(
        CONTRACTS["webhook"].create_path, payload,
        _intent_fields(plan, "webhook", identifier, target_url=payload["target_url"]),
    )
    require_success(create, CREATE_STATUS["webhook"])
    created = common_data(create)
    webhook_id = created.get("id") if isinstance(created, dict) else None
    if isinstance(webhook_id, bool) or not isinstance(webhook_id, int):
        raise AssertionError("webhook create response carried no integer id")
    _persist_locator(log, plan, "webhook", identifier, id=webhook_id, target_url=payload["target_url"])
    proof = _prove_before_delete(plan, transport, "webhook", {"id": webhook_id})
    status = writer.delete(
        CONTRACTS["webhook"].delete_path.format(id=webhook_id),
        DELETE_STATUS["webhook"], resource="webhook",
    )
    _retire_asset(log, plan, "webhook", identifier, id=webhook_id)
    after = _prove_after_delete(plan, transport, "webhook", {"id": webhook_id}, proof)
    return {
        "asset": identifier, "fields": sorted(payload), "id": webhook_id, "status": status,
        "resource": "webhook", "state": after.get("state"), "reason": after.get("reason", ""),
    }


def _remember_token_payload(response):
    try:
        body = payload_of(response)
    except Exception:
        return
    if isinstance(body, dict) and isinstance(body.get("data"), str) and body.get("data"):
        remember_secret(body.get("data"))
    elif isinstance(body, str) and body:
        remember_secret(body)


def _case_access_token(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("access_token")
    try:
        create = writer.create(
            CONTRACTS["access_token"].create_path, {"expires_in_days": 1},
            _intent_fields(plan, "access_token", identifier),
        )
    except Exception:
        raise AssertionError(TOKEN_GENERATE_FAILED)
    _remember_token_payload(create)
    try:
        require_success(create, CREATE_STATUS["access_token"])
        plaintext = common_data(create)
    except Exception:
        _remember_token_payload(create)
        raise AssertionError(TOKEN_GENERATE_FAILED)
    if not isinstance(plaintext, str) or not plaintext:
        raise AssertionError("token create response carried no plaintext token")
    remember_secret(plaintext)
    token = SecretHandle(plaintext)
    try:
        listing = writer.read(CONTRACTS["access_token"].list_path)
        require_success(listing, 200)
        body = payload_of(listing)
        numeric_id = resolve_access_token_id(body, token)
    except AssertionError:
        raise
    except Exception:
        raise AssertionError(TOKEN_LIST_FAILED)
    _persist_locator(log, plan, "access_token", identifier, id=numeric_id)
    proof = _prove_before_delete(plan, transport, "access_token", {"id": numeric_id})
    status = writer.delete(
        CONTRACTS["access_token"].delete_path.format(key_id=numeric_id),
        DELETE_STATUS["access_token"], resource="access_token",
    )
    _retire_asset(log, plan, "access_token", identifier, id=numeric_id)
    after = _prove_after_delete(plan, transport, "access_token", {"id": numeric_id}, proof)
    return {
        "asset": identifier, "id": numeric_id, "status": status, "resource": "access_token",
        "state": after.get("state"), "reason": after.get("reason", ""),
    }


def _case_tag_delete(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("tag")
    create = writer.create(
        CONTRACTS["tag"].create_path, {"name": identifier, "target": "HEAD"},
        _intent_fields(plan, "tag", identifier, name=identifier),
    )
    require_success(create, CREATE_STATUS["tag"])
    created = common_data(create)
    if not isinstance(created, dict) or created.get("name") != identifier:
        raise AssertionError("tag create response did not echo the tag name")
    _persist_locator(log, plan, "tag", identifier, name=identifier)
    proof = _prove_before_delete(plan, transport, "tag", {"name": identifier})
    status = writer.delete(
        CONTRACTS["tag"].delete_path.format(name=identifier),
        DELETE_STATUS["tag"], resource="tag",
    )
    _retire_asset(log, plan, "tag", identifier, name=identifier)
    after = _prove_after_delete(plan, transport, "tag", {"name": identifier}, proof)
    return {
        "asset": identifier, "status": status, "name": identifier, "resource": "tag",
        "state": after.get("state"), "reason": after.get("reason", ""),
    }


def _case_oci_upload(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("oci-upload")
    repo = _plan_repo(plan)
    create = writer.create(
        CONTRACTS["oci_upload"].create_path.format(repo=repo), None,
        _intent_fields(plan, "oci_upload", identifier, repo_name=repo),
    )
    uuid = upload_uuid(create)
    _persist_locator(log, plan, "oci_upload", identifier, uuid=uuid, repo_name=repo)
    target = {"uuid": uuid, "repo_name": repo}
    proof = _prove_before_delete(plan, transport, "oci_upload", target)
    status = writer.delete(
        CONTRACTS["oci_upload"].delete_path.format(repo=repo, uuid=uuid),
        DELETE_STATUS["oci_upload"], resource="oci_upload",
    )
    _retire_asset(log, plan, "oci_upload", identifier, uuid=uuid, repo_name=repo)
    after = _prove_after_delete(plan, transport, "oci_upload", target, proof)
    return {
        "asset": identifier, "status": status, "uuid": uuid, "repo_name": repo,
        "resource": "oci_upload", "state": after.get("state"), "reason": after.get("reason", ""),
    }


def _case_deferred_key(plan, transport):
    raise AssertionError("SSH and GPG deletion is deferred to DL-128")


def _case_intent_log(plan, transport):
    log, writer = _writer(plan, transport)
    log.prepare()
    mode = stat.S_IMODE(log.root.stat().st_mode)
    if mode != INTENT_DIR_MODE:
        raise AssertionError("intent directory mode is not 0700: " + oct(mode))
    identifier = asset_id("tag")
    create = writer.create(
        CONTRACTS["tag"].create_path, {"name": identifier, "target": "HEAD"},
        _intent_fields(plan, "tag", identifier, name=identifier),
    )
    require_success(create, CREATE_STATUS["tag"])
    created = common_data(create)
    if not isinstance(created, dict) or created.get("name") != identifier:
        raise AssertionError("tag create response did not echo the tag name")
    entries = log.entries()
    mine = [entry for entry in entries if isinstance(entry, dict) and entry.get("asset") == identifier]
    if len(mine) != 1:
        raise AssertionError("intent entry missing before the create request")
    if not str(mine[0].get("at") or "").strip():
        raise AssertionError("intent entry is missing a timestamp")
    mode = stat.S_IMODE(log.path.stat().st_mode)
    if mode != INTENT_FILE_MODE:
        raise AssertionError("intent log mode is not 0600: " + oct(mode))
    proof = _prove_before_delete(plan, transport, "tag", {"name": identifier})
    status = writer.delete(
        CONTRACTS["tag"].delete_path.format(name=identifier),
        DELETE_STATUS["tag"], resource="tag",
    )
    _retire_asset(log, plan, "tag", identifier, name=identifier)
    after = _prove_after_delete(plan, transport, "tag", {"name": identifier}, proof)
    return {
        "asset": identifier, "status": status, "resource": "tag",
        "state": after.get("state"), "reason": after.get("reason", ""),
    }


def _case_token_redaction(plan, transport):
    token = SecretHandle("dltest-secret-token-value")
    if str(token) == token.reveal() or repr(token) == token.reveal():
        raise AssertionError("credential handle revealed its value")
    if str(token) != REDACTED:
        raise AssertionError("credential handle did not use the redaction marker")
    rendered = redact("Authorization: Bearer " + token.reveal(), [token])
    if token.reveal() in rendered:
        raise AssertionError("plaintext credential survived redaction")
    if REDACTED not in rendered:
        raise AssertionError("redaction marker missing")
    return {"redacted": True}


def _case_cli_gate(plan, transport):
    try:
        cli_gate()
    except ModeGateError as exc:
        if exc.code != REVERSIBLE_WRITE_NOT_YET_ENABLED:
            raise AssertionError("unexpected gate code: " + exc.code)
        return {"refused": exc.code}
    raise AssertionError("reversible-write CLI entry must stay closed until DL-128")


def cases(plan):
    """Ordered reversible-write whitelist for this plan."""
    matrix = shape_matrix(plan)
    return [
        ReversibleCase("reversible.whitelist", "reversible.contracts", "tag",
                       "only the six source-verified classes may delete", _case_whitelist),
        ReversibleCase("reversible.shape_matrix", "reversible.contracts", "tag",
                       "uncovered classes report a structured shape reason", _case_shape_matrix),
        ReversibleCase("reversible.webhook", "reversible.contracts", "webhook",
                       "webhook create sends active:false without a name field", _case_webhook, matrix["webhook"]),
        ReversibleCase("reversible.access_token", "reversible.contracts", "access_token",
                       "token deletion resolves the numeric id from the plaintext", _case_access_token,
                       matrix["access_token"]),
        ReversibleCase("reversible.tag_delete", "reversible.contracts", "tag",
                       "tag DELETE answers 200", _case_tag_delete, matrix["tag"]),
        ReversibleCase("reversible.oci_upload", "reversible.contracts", "oci_upload",
                       "empty upload session DELETE answers 204", _case_oci_upload, matrix["oci_upload"]),
        ReversibleCase("reversible.ssh_key", "reversible.contracts", "ssh_key",
                       "SSH key deletion is deferred to DL-128", _case_deferred_key, matrix["ssh_key"]),
        ReversibleCase("reversible.gpg_key", "reversible.contracts", "gpg_key",
                       "GPG key deletion is deferred to DL-128", _case_deferred_key, matrix["gpg_key"]),
        ReversibleCase("reversible.intent_log", "reversible.intents", "tag",
                       "intent log is durable and 0600 inside a 0700 directory", _case_intent_log,
                       matrix["tag"]),
        ReversibleCase("reversible.token_redaction", "reversible.secrets", "access_token",
                       "temporary credentials never print in plaintext", _case_token_redaction),
        ReversibleCase("reversible.cli_gate", "reversible.cli", "tag",
                       "CLI entry refuses with REVERSIBLE_WRITE_NOT_YET_ENABLED", _case_cli_gate),
    ]


MAX_PROBE_PAGES = 100
LISTING_PAGE_SIZE = 20
VERIFIED_ABSENT = "VERIFIED_ABSENT"
UNVERIFIED_MANUAL_CHECK = "UNVERIFIED_MANUAL_CHECK"
RESIDUE_DETECTED = "RESIDUE_DETECTED"
REPORT_STATES = (VERIFIED_ABSENT, "SKIP", UNVERIFIED_MANUAL_CHECK)
TABLE_PROBES = {
    "gpg_key": {"table": "gpg_key", "locator": "key_id", "filters": ("user_id", "key_id", "fingerprint")},
    "oci_upload": {"table": "oci_upload", "locator": "uuid", "filters": ("uuid", "repo_name")},
}
LISTING_RESOURCES = ("tag", "access_token", "ssh_key", "webhook")
OPERATIONAL_CASES = (
    "reversible.webhook",
    "reversible.access_token",
    "reversible.tag_delete",
    "reversible.oci_upload",
    "reversible.intent_log",
    "reversible.ssh_key",
    "reversible.gpg_key",
)


@dataclass(frozen=True)
class DatabaseIdentity:
    """Database instance identity: name plus the instance behind it."""

    database: str
    instance_id: str
    host: str = ""


@dataclass(frozen=True)
class ProbeQuery:
    sql: str
    params: dict


def build_absence_query(resource, target):
    """Controlled read-only COUNT over the table-specific locator and filters."""
    spec = TABLE_PROBES.get(resource)
    if spec is None:
        raise ModeGateError("PROBE_RESOURCE_UNKNOWN", "no independent SQL probe for resource: " + str(resource))
    locator = spec["locator"]
    if locator not in target:
        raise ModeGateError("PROBE_LOCATOR_REQUIRED", "target is missing the locator field: " + locator)
    keys = [name for name in spec["filters"] if name in target]
    if locator not in keys:
        keys.append(locator)
    clauses = " AND ".join(name + " = %(" + name + ")s" for name in keys)
    sql = "SELECT count(*) AS rows FROM " + spec["table"] + " WHERE " + clauses
    params = {name: target[name] for name in keys}
    if resource == "gpg_key" and "user_id" in params and not isinstance(params["user_id"], str):
        raise ModeGateError("PROBE_LOCATOR_REQUIRED", "gpg_key.user_id is text")
    return ProbeQuery(sql, params)


def identity_matches(identity, expected):
    """Same-named database on another instance is a different database."""
    if identity is None or expected is None:
        return False
    if not identity.database or not identity.instance_id:
        return False
    if identity.database != expected.database:
        return False
    if identity.instance_id != expected.instance_id:
        return False
    if expected.host and identity.host != expected.host:
        return False
    return True


def _manual(reason):
    return {"state": UNVERIFIED_MANUAL_CHECK, "count": None, "reason": reason}


def _observed_identity(reader, identity):
    """Observed identity comes only from reader.identity(). A caller value cannot override it."""
    if reader is None or not callable(getattr(reader, "identity", None)):
        return None, "missing-read-only-credential" if reader is None else "identity-unavailable"
    try:
        observed = reader.identity()
    except Exception:  # noqa: BLE001 - identity lookup failure degrades
        return None, "identity-unavailable"
    if observed is None or not getattr(observed, "database", None) or not getattr(observed, "instance_id", None):
        return None, "identity-unavailable"
    if identity is not None and not identity_matches(identity, observed):
        return None, "contradictory-identity"
    return observed, ""


def independent_probe(resource, target, *, reader, expected_identity, identity=None, read_only=True):
    """Read-only SQL evidence for one test asset.

    Observed identity is taken from the reader connection. Missing expected
    identity stays UNVERIFIED_MANUAL_CHECK and is never replaced by the reader.
    """
    if not read_only:
        raise ModeGateError("PROBE_READ_ONLY_REQUIRED", "independent_probe is read-only")
    query = build_absence_query(resource, target)
    if reader is None or not callable(getattr(reader, "count", None)):
        return _manual("missing-read-only-credential")
    observed, reason = _observed_identity(reader, identity)
    if observed is None:
        return _manual(reason or "identity-unavailable")
    if expected_identity is None:
        return _manual("missing-expected-identity")
    if not identity_matches(observed, expected_identity):
        why = "wrong-database"
        if observed.database == expected_identity.database:
            why = "same-name-other-instance"
            if expected_identity.host and observed.host != expected_identity.host:
                why = "same-name-other-host"
        return _manual(why)
    try:
        rows = reader.count(query)
    except Exception:  # noqa: BLE001 - a probe query failure degrades, never guesses
        return _manual("probe-query-failed")
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
        return _manual("probe-query-failed")
    if rows == 0:
        return {"state": VERIFIED_ABSENT, "count": 0, "reason": "", "identity": observed, "target": dict(target)}
    return {"state": "PRESENT", "count": rows, "reason": "", "identity": observed, "target": dict(target)}


def pre_delete_visibility(resource, target, *, reader, expected_identity, identity=None):
    """The target record must be visible on the same instance before delete."""
    result = independent_probe(
        resource, target, reader=reader, identity=identity, expected_identity=expected_identity,
    )
    if result["state"] != "PRESENT" or not isinstance(result.get("count"), int) or result["count"] < 1:
        raise AssertionError("target is not visible before delete: " + result["state"] + " " + result.get("reason", ""))
    return result


def listing_match(resource, target):
    """Exact per-resource locator match. Malformed locator types are decode errors."""
    def match(item):
        if not isinstance(item, dict):
            raise AssertionError("decoded listing entry is not an object")
        if resource == "tag":
            name = item.get("name")
            if not isinstance(name, str) or not name:
                raise AssertionError("tag listing locator is not a string")
            return name == target.get("name")
        if resource in ("access_token", "webhook"):
            identifier = item.get("id")
            if isinstance(identifier, bool) or not isinstance(identifier, int):
                raise AssertionError("listing locator type is invalid")
            expected = target.get("id")
            if isinstance(expected, bool) or not isinstance(expected, int):
                raise AssertionError("listing target locator type is invalid")
            return identifier == expected
        if resource == "ssh_key":
            finger = item.get("finger", item.get("fingerprint"))
            if not isinstance(finger, str) or not finger:
                raise AssertionError("ssh listing fingerprint is not a string")
            return finger == target.get("fingerprint") or finger == target.get("finger")
        return False
    return match


def verify_absent_in_listing(fetch_page, *, match, max_pages=MAX_PROBE_PAGES):
    """Cursor-terminated paginated listing check bounded by MAX_PROBE_PAGES."""
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1 or max_pages > MAX_PROBE_PAGES:
        raise ModeGateError("PROBE_PAGE_BOUND", "page bound above MAX_PROBE_PAGES")
    cursor = None
    seen = set()
    pages = 0
    items = []
    while True:
        if pages >= max_pages:
            raise AssertionError("page limit reached at " + str(MAX_PROBE_PAGES))
        response = fetch_page(cursor)
        if not isinstance(response, dict):
            raise AssertionError("decoded listing page is not an object")
        status = int(response.get("status", 0))
        if not 200 <= status < 300:
            raise AssertionError("listing page answered " + str(status))
        pages += 1
        page_items = response.get("items")
        if not isinstance(page_items, list):
            raise AssertionError("decoded listing page is not a list")
        for item in page_items:
            if not isinstance(item, dict):
                raise AssertionError("decoded listing entry is not an object")
            match(item)
        items.extend(page_items)
        nxt = response.get("next")
        total = response.get("total")
        if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
            raise AssertionError("listing total is not an integer")
        if nxt in (None, ""):
            if total is None and len(page_items) >= LISTING_PAGE_SIZE and response.get("complete") is not True:
                raise AssertionError("listing page is truncated without total or cursor")
            if isinstance(total, int) and len(items) < total:
                raise AssertionError("listing ended before total")
            break
        if nxt in seen or nxt == cursor:
            raise AssertionError("cursor did not advance")
        seen.add(nxt)
        cursor = nxt
    found = [item for item in items if match(item)]
    if found:
        return {"state": RESIDUE_DETECTED, "pages": pages, "count": len(found), "items": len(items)}
    return {"state": VERIFIED_ABSENT, "pages": pages, "count": 0, "items": len(items)}


def report_entry(resource, asset, state, reason=""):
    if state not in REPORT_STATES:
        raise ModeGateError("REPORT_STATE_UNKNOWN", "unknown report state: " + str(state))
    return {"resource": resource, "asset": asset, "state": state, "reason": reason}


def build_report(entries):
    counts = {state: 0 for state in REPORT_STATES}
    for entry in entries:
        state = entry["state"]
        if state not in counts:
            raise ModeGateError("REPORT_STATE_UNKNOWN", "unknown report state: " + str(state))
        counts[state] += 1
    return {
        "entries": list(entries),
        "counts": counts,
        "complete": counts[UNVERIFIED_MANUAL_CHECK] == 0,
    }


def probe_context(plan, transport):
    """Injected probe handles. A bare HTTP callable is not a probe context."""
    ctx = transport if isinstance(transport, dict) else {}
    return {
        "reader": ctx.get("reader"),
        "expected": ctx.get("expected"),
        "pages": ctx.get("pages"),
        "deleter": ctx.get("deleter"),
        "intent_root": ctx.get("intent_root") or (plan.get("targets") or {}).get("intent_root"),
        "http": _http_of(transport) if transport is not None else None,
        "verify_listing": bool(ctx.get("verify_listing")),
    }


def _listing_http(transport):
    """HTTP handle used for post-delete listing checks.

    A three-argument recorder keeps the inherited DL-17 call sequence.
    The four-argument production transport, and an explicit listing probe,
    both read the paginated listing after tag, token and webhook deletes.
    """
    if isinstance(transport, dict):
        http = transport.get("http")
        if transport.get("verify_listing") and callable(http):
            return http
        if callable(http) and _arity(http) >= 4:
            return http
        return None
    if callable(transport) and _arity(transport) >= 4:
        return transport
    return None


def _decode_listing_page(resource, status, body, page):
    items = None
    nxt = None
    total = None
    complete = False
    if isinstance(body, dict) and "req_result" in body:
        if body.get("req_result") is not True:
            raise AssertionError("listing req_result is not true")
        data = body.get("data")
        if isinstance(data, list):
            items = data
            complete = True
        elif isinstance(data, dict):
            items = data.get("items")
            total = data.get("total")
            nxt = data.get("next")
        else:
            raise AssertionError("decoded listing page is not a list")
    elif isinstance(body, list):
        items = body
        complete = True
    elif isinstance(body, dict):
        items = body.get("items")
        nxt = body.get("next")
        total = body.get("total")
    else:
        raise AssertionError("decoded listing page is not a list")
    if not isinstance(items, list):
        raise AssertionError("decoded listing page is not a list")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int)):
        raise AssertionError("listing total is not an integer")
    if nxt in (None, "") and isinstance(total, int) and page * LISTING_PAGE_SIZE < total:
        nxt = str(page + 1)
    if nxt in (None, "") and total is None and not complete and len(items) >= LISTING_PAGE_SIZE:
        raise AssertionError("listing page is truncated without total or cursor")
    return {"status": status, "items": items, "next": nxt, "total": total, "complete": complete}


def _listing_fetch(plan, transport, resource):
    ctx = probe_context(plan, transport)
    if ctx["pages"] is not None:
        return ctx["pages"]
    http = _listing_http(transport)
    if not callable(http):
        return None
    contract = CONTRACTS[resource]
    if not contract.list_path:
        return None

    def fetch(cursor):
        path = contract.list_path
        page = 1 if cursor in (None, "") else int(cursor)
        if resource in ("tag", "webhook", "access_token", "ssh_key"):
            path = path + "?page=" + str(page) + "&per_page=" + str(LISTING_PAGE_SIZE)
            if resource == "tag":
                path = path + "&path=/"
        _, writer = _writer(plan, http)
        response = writer.read(path)
        status = status_of(response)
        body = payload_of(response)
        return _decode_listing_page(resource, status, body, page)

    return fetch


def _same_target(before, target):
    recorded = before.get("target")
    if recorded in (None, {}):
        return True
    return dict(recorded) == dict(target)


def _prove_before_delete(plan, transport, resource, target):
    ctx = probe_context(plan, transport)
    if resource in TABLE_PROBES:
        if ctx["reader"] is None:
            return dict(_manual("missing-read-only-credential"), target=dict(target), resource=resource)
        expected = ctx["expected"]
        if expected is None:
            return dict(_manual("missing-expected-identity"), target=dict(target), resource=resource)
        try:
            visible = pre_delete_visibility(
                resource, target, reader=ctx["reader"], expected_identity=expected,
            )
        except AssertionError as exc:
            return {"state": UNVERIFIED_MANUAL_CHECK, "count": None, "reason": str(exc),
                    "target": dict(target), "resource": resource}
        visible = dict(visible)
        visible["target"] = dict(target)
        visible["resource"] = resource
        return visible
    fetch = _listing_fetch(plan, transport, resource)
    if fetch is None:
        return dict(_manual("missing-listing"), target=dict(target), resource=resource)
    try:
        report = verify_absent_in_listing(fetch, match=listing_match(resource, target))
    except (AssertionError, ModeGateError, ValueError) as exc:
        if ctx.get("verify_listing"):
            raise
        return dict(_manual("listing-unavailable"), target=dict(target), resource=resource, reason_detail=str(exc))
    if report["state"] != RESIDUE_DETECTED:
        return dict(_manual("target-not-visible-before-delete"), target=dict(target), resource=resource)
    return {"state": "PRESENT", "count": report["count"], "reason": "", "target": dict(target), "resource": resource}


def _prove_after_delete(plan, transport, resource, target, before):
    if not _same_target(before, target):
        return _manual("probe-target-mismatch")
    ctx = probe_context(plan, transport)
    if resource in TABLE_PROBES:
        if ctx["reader"] is None:
            return _manual("missing-read-only-credential")
        expected = ctx["expected"]
        if expected is None:
            return _manual("missing-expected-identity")
        before_identity = before.get("identity")
        result = independent_probe(resource, target, reader=ctx["reader"], expected_identity=expected)
        after_identity = result.get("identity")
        if before_identity is not None and after_identity is not None and not identity_matches(after_identity, before_identity):
            return _manual("probe-identity-mismatch")
        if result["state"] == "PRESENT":
            result = dict(result)
            result["state"] = RESIDUE_DETECTED
        if before.get("state") != "PRESENT" and result["state"] == VERIFIED_ABSENT:
            return _manual("pre-delete-visibility-missing")
        return result
    fetch = _listing_fetch(plan, transport, resource)
    if fetch is None:
        return _manual("missing-listing")
    try:
        report = verify_absent_in_listing(fetch, match=listing_match(resource, target))
    except (AssertionError, ModeGateError, ValueError) as exc:
        if ctx.get("verify_listing"):
            raise
        return _manual("listing-failed:" + str(exc))
    if before.get("state") != "PRESENT" and report["state"] == VERIFIED_ABSENT:
        return _manual(before.get("reason") or "pre-delete-visibility-missing")
    return report


class RowReader:
    """Read-only SQL reader double holding the identity of its own instance."""

    def __init__(self, database, instance_id, rows, host=""):
        self._identity = DatabaseIdentity(database, instance_id, host)
        self.rows = rows
        self.queries = []

    def identity(self):
        return self._identity

    def count(self, query):
        self.queries.append(query)
        value = self.rows(query) if callable(self.rows) else self.rows
        return value


GPG_TARGET = {"user_id": "dltest-user", "key_id": "dltest-gpg-1"}
GPG_IDENTITY = DatabaseIdentity("mega2", "instance-a")


def _owned_entry(entry, plan=None):
    asset = str((entry or {}).get("asset") or "")
    if not asset.startswith(DLTEST_PREFIX):
        raise ModeGateError("CLEANUP_OWNERSHIP", "cleanup asset is outside the dltest- namespace")
    resource = str((entry or {}).get("resource") or "")
    if resource not in CONTRACTS:
        raise ModeGateError("WRITE_NOT_WHITELISTED", "cleanup resource is not whitelisted")
    if plan is not None:
        project = str(plan.get("project") or "")
        recorded = str(entry.get("project") or "")
        if project and recorded and recorded != project:
            raise ModeGateError("CLEANUP_OWNERSHIP", "cleanup asset belongs to another project")
        run_id = str(plan.get("run_id") or "")
        recorded_run = str(entry.get("run_id") or "")
        if plan.get("enforce_run_id") and run_id and recorded_run and recorded_run != run_id:
            raise ModeGateError("CLEANUP_OWNERSHIP", "cleanup asset belongs to another run")
    if resource == "tag":
        name = entry.get("name") or asset
        if str(name) != asset:
            raise ModeGateError("CLEANUP_OWNERSHIP", "tag locator is not bound to the intent asset")
    return True


def _cleanup_delete_path(entry):
    resource = entry.get("resource")
    contract = CONTRACTS[resource]
    if resource == "tag":
        name = entry.get("name") or entry.get("asset")
        if not name:
            raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "tag cleanup is missing a name")
        return contract.delete_path.format(name=name), None
    if resource == "access_token":
        identifier = entry.get("id")
        if isinstance(identifier, bool) or not isinstance(identifier, int):
            raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "token cleanup is missing a numeric id")
        return contract.delete_path.format(key_id=identifier), None
    if resource == "webhook":
        identifier = entry.get("id")
        if isinstance(identifier, bool) or not isinstance(identifier, int):
            raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "webhook cleanup is missing a numeric id")
        return contract.delete_path.format(id=identifier), None
    if resource == "oci_upload":
        uuid = entry.get("uuid")
        repo = entry.get("repo_name")
        if not uuid or not repo:
            raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "upload cleanup is missing uuid or repo_name")
        return contract.delete_path.format(repo=repo, uuid=uuid), None
    if resource == "ssh_key":
        identifier = entry.get("id") or entry.get("key_id")
        if isinstance(identifier, bool) or not isinstance(identifier, int):
            raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "ssh cleanup is missing a numeric id")
        return contract.delete_path.format(key_id=identifier), None
    if resource == "gpg_key":
        key_id = entry.get("key_id")
        if not key_id:
            raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "gpg cleanup is missing key_id")
        return contract.delete_path, {"key_id": key_id}
    raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "cleanup entry is missing a locator")


class SignalCleanup:
    """Idempotent re-delete of `dltest-` assets recorded in the intent log."""

    def __init__(self, intent_log, deleter, plan=None):
        self.intent_log = intent_log
        self.deleter = deleter
        self.plan = plan

    def pending(self):
        self.intent_log.prepare()
        pending = []
        for entry in self.intent_log.folded_entries():
            asset = str(entry.get("asset", ""))
            if entry.get("done") is True:
                continue
            if not asset.startswith(DLTEST_PREFIX):
                continue
            pending.append(entry)
        return pending

    def cleanup(self, signal_name="SIGINT"):
        pending = self.pending()
        if self.deleter is None:
            assets = [entry["asset"] for entry in pending]
            return {"signal": signal_name, "removed": [], "deleted": False,
                    "unresolved": assets, "remaining": assets}
        removed = []
        unresolved = []
        for entry in list(pending):
            current = None
            for row in self.pending():
                if row.get("asset") == entry.get("asset"):
                    current = row
                    break
            if current is None:
                continue
            try:
                _owned_entry(current, self.plan)
                result = self.deleter(current)
            except Exception as exc:
                status = getattr(exc, "status", None)
                if status == 404:
                    result = {"status": 404, "absent": True}
                else:
                    unresolved.append(current["asset"])
                    continue
            status = None
            if isinstance(result, dict):
                status = result.get("status")
            elif isinstance(result, int):
                status = result
            if status not in (None, 200, 204, 404) and not (isinstance(result, dict) and result.get("absent") is True):
                unresolved.append(current["asset"])
                continue
            self.intent_log.append_update({
                "asset": current["asset"],
                "resource": current.get("resource", "tag"),
                "done": True,
            })
            removed.append(current["asset"])
        remaining = [entry["asset"] for entry in self.pending()]
        return {"signal": signal_name, "removed": removed, "deleted": bool(removed),
                "unresolved": unresolved, "remaining": remaining}


def resource_deleter(plan, transport):
    """Delete one intent entry through the source-verified contract."""
    if isinstance(transport, dict) and callable(transport.get("deleter")) and not callable(_http_of(transport)):
        return transport.get("deleter")
    http = _http_of(transport)
    if not callable(http):
        return None

    def delete(entry):
        _owned_entry(entry, plan)
        path, body = _cleanup_delete_path(entry)
        log, writer = _writer(plan, transport if isinstance(transport, dict) else http)
        response = writer.send("DELETE", path, body)
        status = status_of(response)
        expected = CONTRACTS[entry["resource"]].delete_status
        if status == 404:
            return {"status": 404, "absent": True}
        if status != expected:
            error = AssertionError("DELETE " + path + " returned " + str(status))
            error.status = status
            raise error
        if int(expected) != 204:
            common_data(response)
        return {"status": status, "absent": False, "log": str(log.path)}

    return delete


def _case_probe_absence(plan, transport):
    """Function-level absence probe. Not an operational report row."""
    ctx = probe_context(plan, transport)
    result = independent_probe("gpg_key", GPG_TARGET, reader=ctx["reader"], expected_identity=ctx["expected"])
    return {"state": result["state"], "reason": result.get("reason", ""), "fixture": True}


def _case_probe_visibility(plan, transport):
    ctx = probe_context(plan, transport)
    if ctx["reader"] is None or ctx["expected"] is None:
        return {"state": UNVERIFIED_MANUAL_CHECK, "reason": "missing-read-only-credential", "fixture": True}
    result = pre_delete_visibility("gpg_key", GPG_TARGET, reader=ctx["reader"], expected_identity=ctx["expected"])
    return {"visible": result["count"], "state": "PRESENT", "fixture": True}


def _case_probe_degraded(plan, transport):
    expected = GPG_IDENTITY
    degraded = {}
    degraded["missing-credential"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=None, expected_identity=expected)

    def failing(query):
        raise RuntimeError("probe query failed")

    degraded["query-failed"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=RowReader("mega2", "instance-a", failing), expected_identity=expected)
    degraded["wrong-database"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=RowReader("otherdb", "instance-a", 0), expected_identity=expected)
    degraded["same-name-other-instance"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=RowReader("mega2", "instance-b", 0), expected_identity=expected)
    degraded["missing-expected"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=RowReader("mega2", "instance-a", 0), expected_identity=None)
    degraded["caller-identity-override"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=RowReader("mega2", "instance-b", 0),
        identity=GPG_IDENTITY, expected_identity=GPG_IDENTITY)
    for name, result in degraded.items():
        if result["state"] != UNVERIFIED_MANUAL_CHECK:
            raise AssertionError("degradation missing for " + name)
    if degraded["caller-identity-override"]["reason"] != "contradictory-identity":
        raise AssertionError("caller identity override was trusted")
    if degraded["missing-expected"]["reason"] != "missing-expected-identity":
        raise AssertionError("missing expected identity was trusted")
    return {"degraded": sorted(degraded), "fixture": True}


def _case_listing_pagination(plan, transport):
    def paged(pages, statuses=None):
        statuses = statuses or {}

        def fetch(cursor):
            index = 0 if cursor is None else int(cursor)
            page = pages[index]
            return {"status": statuses.get(index, 200), "items": page,
                    "next": None if index + 1 >= len(pages) else str(index + 1),
                    "complete": True}

        return fetch

    report = verify_absent_in_listing(paged([[], [{"name": "other"}], []]), match=listing_match("tag", {"name": "dltest-x"}))
    if report["state"] != VERIFIED_ABSENT or report["pages"] != 3:
        raise AssertionError("cursor terminated listing did not verify absence")
    return {"pages": report["pages"], "bound": MAX_PROBE_PAGES, "state": report["state"], "fixture": True}


def _case_signal_cleanup(plan, transport):
    """Private synthetic replay. Never touches the operational journal."""
    import tempfile
    root = Path(tempfile.mkdtemp(prefix="dltest-signal-"))
    os.chmod(root, 0o700)
    log = IntentLog(root)
    asset = asset_id("tag")
    log.record({"asset": asset, "resource": "tag", "name": asset})
    deleted = []
    cleanup = SignalCleanup(log, lambda entry: deleted.append(entry["asset"]) or {"status": 200})
    first = cleanup.cleanup("SIGINT")
    second = cleanup.cleanup("SIGINT")
    if first["removed"] != [asset] or second["removed"]:
        raise AssertionError("signal cleanup is not idempotent")
    return {"removed": 1, "fixture": True}
