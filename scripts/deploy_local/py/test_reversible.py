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
    ("GET", re.compile(r"^/api/v1/user/token/list$")),
    ("DELETE", re.compile(r"^/api/v1/user/token/[0-9]+$")),
    ("POST", re.compile(r"^/api/v1/webhooks$")),
    ("GET", re.compile(r"^/api/v1/webhooks(?:\?.*)?$")),
    ("DELETE", re.compile(r"^/api/v1/webhooks/[0-9]+$")),
    ("POST", re.compile(r"^/v2/.+/blobs/uploads/$")),
    ("DELETE", re.compile(r"^/v2/.+/blobs/uploads/[^/]+$")),
    ("POST", re.compile(r"^/api/v1/user/ssh$")),
    ("GET", re.compile(r"^/api/v1/user/ssh/list$")),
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
    """0700 intent directory. Never the process working directory."""
    plan = plan or {}
    targets = plan.get("targets") or {}
    explicit = targets.get("intent_root")
    if explicit:
        return str(explicit)
    root = plan.get("state_dir") or plan.get("authority_root")
    if not root:
        raise ModeGateError("INTENT_ROOT_REQUIRED", "intent root must be the project directory")
    return str(Path(root) / DEFAULT_INTENT_DIRNAME)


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
        self.prepare()
        if self.path.exists():
            self._validate_file()
        handle = os.open(str(self.path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, INTENT_FILE_MODE)
        try:
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode):
                raise ModeGateError("INTENT_UNSAFE_PATH", "intent log must be a regular file")
            current = stat.S_IMODE(info.st_mode)
            if current not in (0, INTENT_FILE_MODE) and current != INTENT_FILE_MODE:
                raise ModeGateError("INTENT_FILE_MODE", "intent log must be 0600")
            if current != INTENT_FILE_MODE:
                os.fchmod(handle, INTENT_FILE_MODE)
            fcntl.flock(handle, fcntl.LOCK_EX)
            return handle
        except Exception:
            os.close(handle)
            raise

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
        previous = None
        appended = False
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
            appended = True
            view = memoryview(payload)
            while view:
                written = os.write(handle, view)
                if written is None or written <= 0:
                    raise ModeGateError("INTENT_WRITE_FAILED", "intent log write made no progress")
                view = view[written:]
            os.fsync(handle)
        except Exception:
            if appended and previous is not None:
                try:
                    os.ftruncate(handle, previous)
                    os.fsync(handle)
                except OSError:
                    pass
            raise
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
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
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)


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


def _admin_present(plan):
    """Webhook routes call ensure_admin. Only an explicit admin credential runs."""
    auth = plan.get("auth") or {}
    if _flag(auth.get("admin")) or _flag(plan.get("admin")):
        return True
    admin_token = _credential(auth.get("admin_token")) or _credential(auth.get("admin_bearer"))
    return bool(admin_token)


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
            elif not _admin_present(plan):
                reason = "admin-required"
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


def _writer(plan, transport):
    root = default_intent_root(plan)
    log = IntentLog(root)
    base = str((plan.get("targets") or {}).get("core") or "")
    return log, ReversibleWriter(
        transport, log, base_url=base, headers=auth_headers(plan, path="/api/v1/tags"), plan=plan,
    )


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
        {"asset": identifier, "resource": "webhook"},
    )
    require_success(create, CREATE_STATUS["webhook"])
    created = common_data(create)
    webhook_id = created.get("id") if isinstance(created, dict) else None
    if isinstance(webhook_id, bool) or not isinstance(webhook_id, int):
        raise AssertionError("webhook create response carried no integer id")
    status = writer.delete(
        CONTRACTS["webhook"].delete_path.format(id=webhook_id),
        DELETE_STATUS["webhook"], resource="webhook",
    )
    return {"asset": identifier, "fields": sorted(payload), "id": webhook_id, "status": status}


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
            {"asset": identifier, "resource": "access_token"},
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
    status = writer.delete(
        CONTRACTS["access_token"].delete_path.format(key_id=numeric_id),
        DELETE_STATUS["access_token"], resource="access_token",
    )
    return {"id": numeric_id, "status": status}


def _case_tag_delete(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("tag")
    create = writer.create(
        CONTRACTS["tag"].create_path, {"name": identifier, "target": "HEAD"},
        {"asset": identifier, "resource": "tag"},
    )
    require_success(create, CREATE_STATUS["tag"])
    created = common_data(create)
    if not isinstance(created, dict) or created.get("name") != identifier:
        raise AssertionError("tag create response did not echo the tag name")
    status = writer.delete(
        CONTRACTS["tag"].delete_path.format(name=identifier),
        DELETE_STATUS["tag"], resource="tag",
    )
    return {"status": status, "name": identifier}


def _case_oci_upload(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("oci-upload")
    repo = _plan_repo(plan)
    create = writer.create(
        CONTRACTS["oci_upload"].create_path.format(repo=repo), None,
        {"asset": identifier, "resource": "oci_upload"},
    )
    uuid = upload_uuid(create)
    status = writer.delete(
        CONTRACTS["oci_upload"].delete_path.format(repo=repo, uuid=uuid),
        DELETE_STATUS["oci_upload"], resource="oci_upload",
    )
    return {"status": status, "uuid": uuid, "repo_name": repo}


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
        {"asset": identifier, "resource": "tag"},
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
    status = writer.delete(
        CONTRACTS["tag"].delete_path.format(name=identifier),
        DELETE_STATUS["tag"], resource="tag",
    )
    return {"asset": identifier, "status": status}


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
