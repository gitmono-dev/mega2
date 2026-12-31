"""Reversible-write suite for `deploy-local.sh test --mode=reversible-write`.

Only the six resource classes verified against the Mega2 routers may create
and delete: tag, access token, SSH key, GPG key, webhook and empty OCI upload
session. Every create HTTP request is preceded by a durable intent entry
written into a 0700 project directory, and temporary credentials never reach
standard output in plaintext. The public CLI and shell adapters share this matrix.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import inspect
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from contextlib import contextmanager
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
CLI_ENABLED = True
PUBLIC_CLI_OPEN = True
DELIVERED_CLOSURES = frozenset({128})
ADAPTER_RUN = False
KEEP_TEST_DATA = False
KEEP_TEST_DATA_STATE = "KEEP_TEST_DATA_RETAINED"
_ACTIVE_SECRETS = []
_RUN_KEYS = {}


class ModeGateError(ValueError):
    """CLI entry refused with a stable code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def cli_gate():
    """Check availability for direct calls and the adapter."""
    if not (CLI_ENABLED and PUBLIC_CLI_OPEN and 128 in DELIVERED_CLOSURES):
        raise ModeGateError(
            REVERSIBLE_WRITE_NOT_YET_ENABLED,
            "test --mode=reversible-write is not enabled until DL-128 opens the CLI gate",
        )
    return True


def residue_verdict(keep_test_data, removed=()):
    """`--keep-test-data` can never be reported as a zero-residue pass."""
    if keep_test_data:
        return {"state": KEEP_TEST_DATA_STATE, "zero_residue_claim": False, "kept": True,
                "removed": list(removed)}
    return {"state": "ZERO_RESIDUE", "zero_residue_claim": True, "kept": False, "removed": list(removed)}


def openssh_sha256_fingerprint(ssh_key):
    """OpenSSH SHA256 fingerprint of a public-key line."""
    parts = str(ssh_key).split()
    if len(parts) < 2:
        raise ModeGateError("SSH_KEY_INVALID", "ssh public key line is incomplete")
    blob = base64.b64decode(parts[1])
    digest = hashlib.sha256(blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _listing_items(listing):
    if isinstance(listing, dict) and "req_result" in listing:
        if listing.get("req_result") is not True:
            raise AssertionError("listing req_result is not true")
        items = listing.get("data")
        if isinstance(items, dict):
            items = items.get("items")
    elif isinstance(listing, dict):
        items = listing.get("data", listing.get("items", listing))
    else:
        items = listing
    if not isinstance(items, list):
        raise AssertionError("listing is not a list")
    return items


def resolve_ssh_key_id(listing, fingerprint):
    """Resolve the numeric SSH id by matching the server-reported finger."""
    matches = []
    for item in _listing_items(listing):
        if not isinstance(item, dict):
            raise AssertionError("ssh listing entry is not an object")
        finger = item.get("finger", item.get("fingerprint"))
        if finger == fingerprint:
            matches.append(item)
    if len(matches) != 1:
        raise AssertionError("expected exactly one ssh listing match")
    identifier = matches[0].get("id")
    if isinstance(identifier, bool) or not isinstance(identifier, int):
        raise AssertionError("ssh listing id is not a non-bool integer")
    return identifier


def resolve_gpg_key_id(listing, *, fingerprint=None, key_id=None):
    """Read key_id from GET /api/v1/gpg/list. A missing locator matches nothing."""
    if not key_id and not fingerprint:
        raise AssertionError("gpg resolution requires key_id or fingerprint")
    matches = []
    for item in _listing_items(listing):
        if not isinstance(item, dict):
            raise AssertionError("gpg listing entry is not an object")
        if key_id and item.get("key_id") == key_id:
            matches.append(item)
        elif fingerprint and item.get("fingerprint") == fingerprint:
            matches.append(item)
    if len(matches) != 1:
        raise AssertionError("expected exactly one gpg listing match")
    identifier = matches[0].get("key_id")
    if not isinstance(identifier, str) or not identifier:
        raise AssertionError("gpg listing key_id is missing")
    return identifier


def generate_ssh_material():
    """Create a fresh Ed25519 public key and discard the private half."""
    directory = tempfile.mkdtemp(prefix="dltest-ssh-")
    os.chmod(directory, 0o700)
    private = os.path.join(directory, "id")
    try:
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "dltest", "-f", private],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        public = Path(private + ".pub").read_text(encoding="utf-8").strip()
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return public, openssh_sha256_fingerprint(public)


@contextmanager
def _gpg_environment():
    """Keep agent sockets short even when the caller has a long TMPDIR."""
    with tempfile.TemporaryDirectory(prefix="dltest-gpg-", dir="/tmp") as home:
        os.chmod(home, 0o700)
        env = dict(os.environ, GNUPGHOME=home, TMPDIR=home)
        try:
            yield env
        finally:
            # Stop only this isolated agent before deleting its socket and keys.
            subprocess.run(
                ["gpgconf", "--homedir", home, "--kill", "gpg-agent"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
            )


def generate_gpg_material():
    """Create a fresh OpenPGP public key and discard the private half."""
    with _gpg_environment() as env:
        subprocess.run(
            ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "",
             "--quick-gen-key", "dltest <dltest@example.test>", "ed25519", "sign", "1d"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        )
        listed = subprocess.run(
            ["gpg", "--batch", "--with-colons", "--fingerprint"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True,
        )
        fingerprint = ""
        for line in listed.stdout.splitlines():
            if line.startswith("fpr:"):
                fingerprint = line.split(":")[9]
                break
        exported = subprocess.run(
            ["gpg", "--batch", "--armor", "--export", fingerprint],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True,
        )
    if not fingerprint or "BEGIN PGP PUBLIC KEY BLOCK" not in exported.stdout:
        raise ModeGateError("GPG_KEY_INVALID", "generated GPG public key is incomplete")
    return exported.stdout, fingerprint, fingerprint[-16:]


def run_ssh_material():
    cached = _RUN_KEYS.get("ssh")
    if cached is None:
        cached = generate_ssh_material()
        _RUN_KEYS["ssh"] = cached
    return cached


def run_gpg_material():
    cached = _RUN_KEYS.get("gpg")
    if cached is None:
        cached = generate_gpg_material()
        _RUN_KEYS["gpg"] = cached
    return cached


def gpg_ids_from_armored(armored):
    """Fingerprint and key id of an armored public key. The secret half is not kept."""
    with _gpg_environment() as env:
        key_path = os.path.join(env["GNUPGHOME"], "pub.asc")
        Path(key_path).write_text(str(armored), encoding="utf-8")
        subprocess.run(
            ["gpg", "--batch", "--import", key_path],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
        )
        listed = subprocess.run(
            ["gpg", "--batch", "--with-colons", "--fingerprint"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True,
        )
    fingerprint = ""
    for line in listed.stdout.splitlines():
        if line.startswith("fpr:"):
            fingerprint = line.split(":")[9]
            break
    if not fingerprint:
        raise ModeGateError("GPG_KEY_INVALID", "armored GPG key has no fingerprint")
    return fingerprint, fingerprint[-16:]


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
    ("GET", re.compile(r"^/api/v1/gpg/list(?:\?.*)?$")),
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
    fixture: bool = False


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
    """Persistent 0700 project directory. Never a temporary directory."""
    targets = (plan or {}).get("targets") or {}
    root = targets.get("intent_root")
    if root:
        return str(root)
    state_dir = (plan or {}).get("state_dir")
    if not state_dir:
        raise ModeGateError("INTENT_ROOT_REQUIRED", "set state_dir or targets.intent_root")
    return str(Path(state_dir) / DEFAULT_INTENT_DIRNAME)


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
            self.root.mkdir(parents=True, mode=INTENT_DIR_MODE)
            os.chmod(self.root, INTENT_DIR_MODE)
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
        handle = os.open(str(self.path), os.O_RDWR | os.O_CREAT, INTENT_FILE_MODE)
        try:
            os.fchmod(handle, INTENT_FILE_MODE)
            fcntl.flock(handle, fcntl.LOCK_EX)
            info = os.fstat(handle)
            if not stat.S_ISREG(info.st_mode):
                raise ModeGateError("INTENT_UNSAFE_PATH", "intent log must be a regular file")
            if stat.S_IMODE(info.st_mode) != INTENT_FILE_MODE:
                raise ModeGateError("INTENT_FILE_MODE", "intent log must be 0600")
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

    def record(self, intent, *, update=False):
        """Validate, append, and fsync the file and directory before any create."""
        if not str(intent.get("asset", "")).startswith(DLTEST_PREFIX):
            raise ModeGateError("INTENT_ASSET_REQUIRED", "intent asset must carry the " + DLTEST_PREFIX + " marker")
        with _defer_cleanup():
            self._append(intent, update)
        return intent["asset"]

    def _append(self, intent, update):
        handle = self._lock()
        try:
            raw = self._read_locked(handle)
            if raw and not raw.endswith(b"\n"):
                raise ModeGateError("INTENT_PARTIAL_TAIL", "intent log ends with an unterminated line")
            rows = (json.loads(line) for line in raw.splitlines() if line.strip())
            prior = next((row for row in rows if row.get("asset") == intent["asset"]), None)
            if update:
                if prior is None or prior.get("resource") != intent.get("resource"):
                    raise ModeGateError("INTENT_UNKNOWN_ASSET", "update requires a matching intent")
            elif prior is not None:
                raise ModeGateError("INTENT_DUPLICATE_ASSET", "asset already recorded")
            stamped = dict(intent)
            if not str(stamped.get("at") or "").strip():
                stamped["at"] = _utc_now()
            line = json.dumps(stamped, sort_keys=True) + "\n"
            os.lseek(handle, 0, os.SEEK_END)
            pending = line.encode("utf-8")
            try:
                while pending:
                    written = os.write(handle, pending)
                    if written <= 0:
                        raise OSError("intent write made no progress")
                    pending = pending[written:]
                os.fsync(handle)
            except BaseException:
                os.ftruncate(handle, len(raw))
                os.fsync(handle)
                raise
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
            os.close(handle)
        dir_fd = os.open(str(self.root), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def append_update(self, intent):
        return self.record(intent, update=True)

    def folded_entries(self):
        return fold_intent_entries(self.entries())

    def entries(self):
        self.prepare()
        if not self.path.exists():
            return []
        self._validate_file()
        raw = self.path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            raise ModeGateError("INTENT_PARTIAL_TAIL", "intent log ends with an unterminated line")
        rows = []
        for line in raw.decode("utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows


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
        self.plan = plan
        self.headers = dict(headers or {})
        self.calls = []

    def _dispatch(self, method, path, body=None):
        verb = str(method).upper()
        if not path_allowed(verb, path):
            raise ModeGateError("WRITE_NOT_WHITELISTED", "request is outside the reversible whitelist: " + verb + " " + str(path))
        self.calls.append((verb, path))
        if _arity(self.transport) >= 4:
            url = path if str(path).startswith("http") else (self.base_url.rstrip("/") + path)
            headers = auth_headers(self.plan, path=path) if self.plan is not None else dict(self.headers)
            if body is not None and "Content-Type" not in headers:
                headers["Content-Type"] = "application/json"
            return self.transport(verb, url, headers, _encode_body(body))
        return self.transport(verb, path, body)

    def send(self, method, path, body=None, intent=None):
        verb = str(method).upper()
        if verb in ("POST", "PUT", "PATCH"):
            if intent is None:
                raise ModeGateError("CREATE_WITHOUT_INTENT", "create request requires an intent entry")
            if not path_allowed(verb, path):
                raise ModeGateError("WRITE_NOT_WHITELISTED", "request is outside the reversible whitelist: " + verb + " " + str(path))
            if self.plan is not None:
                intent = {**_intent_fields(self.plan, intent["resource"], intent["asset"]), **intent}
            self.intent_log.record(intent)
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
        if resource:
            contract = CONTRACTS.get(resource)
            if contract is None or not _template_match(contract.delete_path, path):
                raise ModeGateError("WRITE_NOT_WHITELISTED", "delete path does not match the contract")
            if int(expected_status) != int(contract.delete_status):
                raise ModeGateError("WRITE_NOT_WHITELISTED", "delete status does not match the contract")
        response = self.send("DELETE", path, body)
        status = status_of(response)
        if status != expected_status:
            raise AssertionError("DELETE " + path + " returned " + str(status) + ", expected " + str(expected_status))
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


def oci_user_tokens_mounted(plan):
    """storage-only token routes exist only through merge_oci_user_tokens."""
    features = plan.get("features") or {}
    auth = plan.get("auth") or {}
    targets = plan.get("targets") or {}
    accept = _flag(features.get("tokens")) or _flag(auth.get("accept_user_tokens"))
    website = str(auth.get("website_api_base_url") or targets.get("website_api_base_url") or "").strip()
    return bool(features.get("oci") and accept and website)


def shape_matrix(plan):
    """Shape x auth x resource decisions. SSH and GPG run when the feature is on."""
    mode = str(plan.get("mode") or "megaui")
    features = plan.get("features") or {}
    matrix = {}
    for resource in RESOURCE_CLASSES:
        reason = ""
        if resource == "ssh_key":
            if not features.get("ssh"):
                reason = "ssh-disabled"
            elif mode == "storage-only":
                reason = "storage-only-no-ssh"
            elif not _cookie_present(plan):
                reason = "session-required"
        elif resource == "gpg_key":
            if not features.get("gpg"):
                reason = "gpg-disabled"
            elif mode == "storage-only":
                reason = "storage-only-no-gpg"
            elif not _cookie_present(plan):
                reason = "session-required"
        elif resource == "webhook":
            if mode == "storage-only":
                reason = "storage-only-no-webhook"
            elif not _bearer_present(plan):
                reason = "auth-required"
            elif not _flag((plan.get("auth") or {}).get("admin")):
                reason = "admin-required"
        elif resource == "access_token":
            if mode == "storage-only" and not oci_user_tokens_mounted(plan):
                reason = "storage-only-no-user-tokens"
            elif not _cookie_present(plan):
                reason = "session-required"
        elif resource == "oci_upload":
            if not features.get("oci"):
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


def resolve_access_token_id(listing, token, *, created_id=None):
    """A lossy mask only corroborates an independently identified creation."""
    items = _listing_items(listing)
    if created_id is not None and (type(created_id) is not int or created_id <= 0):
        raise AssertionError("invalid created token id")
    value = token.reveal() if isinstance(token, SecretHandle) else str(token)
    if not value:
        raise AssertionError("token plaintext is empty")
    matches = []
    ids = set()
    for item in items:
        if not isinstance(item, dict):
            raise AssertionError("token listing entry is not an object")
        identifier = item.get("id")
        if type(identifier) is not int or identifier <= 0 or identifier in ids:
            raise AssertionError("invalid or repeated token id")
        ids.add(identifier)
        listed = item.get("token")
        if isinstance(listed, str) and (listed == value or (len(value) >= 32 and listed == mask_listed_token(value))):
            matches.append(item)
    if len(matches) != 1:
        raise AssertionError("expected exactly one token listing match")
    identifier = matches[0].get("id")
    if created_id is None and matches[0]["token"] != value:
        raise AssertionError("masked token lacks a creation locator")
    if created_id is not None and identifier != created_id:
        raise AssertionError("listed token id differs from creation locator")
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


def auth_headers(plan, path=""):
    if _cookie_path(path):
        cookie = cookie_of(plan)
        if cookie:
            remember_secret(cookie)
            return {"Cookie": cookie}
        return {}
    token = bearer_of(plan)
    if token:
        remember_secret(token)
        return {"Authorization": "Bearer " + str(token)}
    return {}


def _writer(plan, transport):
    root = default_intent_root(plan)
    log = IntentLog(root)
    base = str((plan.get("targets") or {}).get("core") or "")
    http = transport.get("http") if isinstance(transport, dict) else transport
    if not callable(http):
        raise ModeGateError("TRANSPORT_REQUIRED", "reversible writes require an HTTP transport")
    return log, ReversibleWriter(http, log, base_url=base, plan=plan)


def _plan_repo(plan):
    return plan.get("project") or "project"


def _retain_created(log, asset, resource, extra=None):
    """Omit the delete and persist a kept marker with the resolved locator."""
    entry = {"asset": asset, "resource": resource, "kept": True}
    if extra:
        entry.update(extra)
    log.append_update(entry)
    return {"asset": asset, "kept": True, "state": KEEP_TEST_DATA_STATE, "reason": "keep-test-data",
            "resource": resource}


def _record_locator(log, asset, resource, extra):
    entry = {"asset": asset, "resource": resource}
    entry.update(extra)
    log.append_update(entry)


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
    features = plan.get("features") or {}
    if not features.get("ssh") and not matrix.get("ssh_key"):
        raise AssertionError("disabled SSH case must carry a skip reason")
    if not features.get("gpg") and not matrix.get("gpg_key"):
        raise AssertionError("disabled GPG case must carry a skip reason")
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
    with _defer_cleanup():
        create = writer.create(
            CONTRACTS["webhook"].create_path, payload,
            {"asset": identifier, "resource": "webhook", "locator": ""},
        )
        require_success(create, CREATE_STATUS["webhook"])
        created = common_data(create)
        webhook_id = created.get("id") if isinstance(created, dict) else None
        if isinstance(webhook_id, bool) or not isinstance(webhook_id, int):
            raise AssertionError("webhook create response carried no integer id")
        _record_locator(log, identifier, "webhook", {"id": webhook_id})
    proof = _prove_before_delete(plan, transport, "webhook", {"id": webhook_id})
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "webhook", {"id": webhook_id})
    status = writer.delete(
        CONTRACTS["webhook"].delete_path.format(id=webhook_id),
        DELETE_STATUS["webhook"], resource="webhook",
    )
    after = _prove_after_delete(plan, transport, "webhook", {"id": webhook_id}, proof)
    _record_locator(log, identifier, "webhook", {"id": webhook_id, "done": True})
    return {"asset": identifier, "fields": sorted(payload), "id": webhook_id, "status": status,
            "state": after["state"], "reason": after.get("reason", ""), "resource": "webhook"}


def _case_access_token(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("access_token")
    with _defer_cleanup():
        try:
            create = writer.create(
                CONTRACTS["access_token"].create_path, {"expires_in_days": 1},
                {"asset": identifier, "resource": "access_token"},
            )
            _remember_token_payload(create)
            require_success(create, CREATE_STATUS["access_token"])
            plaintext = common_data(create)
        except Exception:
            raise AssertionError(TOKEN_GENERATE_FAILED) from None
        if not isinstance(plaintext, str) or not plaintext:
            raise AssertionError("token create response carried no plaintext token")
        token = SecretHandle(plaintext)
        try:
            body = _listed_items(plan, transport, writer, "access_token")
            location = headers_of(create).get("location")
            created_id = None
            if location is not None:
                match = re.fullmatch(r"/api/v1/user/token/([1-9][0-9]*)", location)
                if not match:
                    raise AssertionError("invalid token creation location")
                created_id = int(match.group(1))
            numeric_id = resolve_access_token_id(body, token, created_id=created_id)
        except Exception:
            raise AssertionError(TOKEN_LIST_FAILED) from None
        _record_locator(log, identifier, "access_token", {"id": numeric_id})
    proof = _prove_before_delete(plan, transport, "access_token", {"id": numeric_id})
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "access_token", {"id": numeric_id})
    status = writer.delete(
        CONTRACTS["access_token"].delete_path.format(key_id=numeric_id),
        DELETE_STATUS["access_token"], resource="access_token",
    )
    after = _prove_after_delete(plan, transport, "access_token", {"id": numeric_id}, proof)
    _record_locator(log, identifier, "access_token", {"id": numeric_id, "done": True})
    return {"asset": identifier, "id": numeric_id, "status": status, "state": after["state"],
            "reason": after.get("reason", ""), "resource": "access_token"}


def _case_tag_delete(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("tag")
    with _defer_cleanup():
        create = writer.create(
            CONTRACTS["tag"].create_path, {"name": identifier, "target": "HEAD"},
            {"asset": identifier, "resource": "tag", "name": identifier},
        )
        require_success(create, CREATE_STATUS["tag"])
        created = common_data(create)
        if not isinstance(created, dict) or created.get("name") != identifier:
            raise AssertionError("tag create response did not echo the tag name")
        _record_locator(log, identifier, "tag", {"name": identifier})
    proof = _prove_before_delete(plan, transport, "tag", {"name": identifier})
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "tag", {"name": identifier})
    status = writer.delete(
        CONTRACTS["tag"].delete_path.format(name=identifier),
        DELETE_STATUS["tag"], resource="tag",
    )
    after = _prove_after_delete(plan, transport, "tag", {"name": identifier}, proof)
    _record_locator(log, identifier, "tag", {"name": identifier, "done": True})
    return {"asset": identifier, "status": status, "name": identifier, "state": after["state"],
            "reason": after.get("reason", ""), "resource": "tag"}


def _case_oci_upload(plan, transport):
    log, writer = _writer(plan, transport)
    identifier = asset_id("oci-upload")
    repo = _plan_repo(plan)
    with _defer_cleanup():
        create = writer.create(
            CONTRACTS["oci_upload"].create_path.format(repo=repo), None,
            {"asset": identifier, "resource": "oci_upload", "repo_name": repo},
        )
        uuid = upload_uuid(create)
        target = {"uuid": uuid, "repo_name": repo}
        _record_locator(log, identifier, "oci_upload", {"uuid": uuid, "repo_name": repo})
    proof = _prove_before_delete(plan, transport, "oci_upload", target)
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "oci_upload", {"uuid": uuid, "repo_name": repo})
    status = writer.delete(
        CONTRACTS["oci_upload"].delete_path.format(repo=repo, uuid=uuid),
        DELETE_STATUS["oci_upload"], resource="oci_upload",
    )
    after = _prove_after_delete(plan, transport, "oci_upload", target, proof)
    _record_locator(log, identifier, "oci_upload", {"uuid": uuid, "repo_name": repo, "done": True})
    return {"asset": identifier, "status": status, "uuid": uuid, "repo_name": repo,
            "state": after["state"], "reason": after.get("reason", ""), "resource": "oci_upload"}


def _case_ssh_key(plan, transport):
    """Create a fresh Ed25519 key, resolve the id by fingerprint, delete by id."""
    log, writer = _writer(plan, transport)
    identifier = asset_id("ssh-key")
    ssh_key, fingerprint = run_ssh_material()
    with _defer_cleanup():
        create = writer.create(
            CONTRACTS["ssh_key"].create_path,
            {"title": identifier, "ssh_key": ssh_key},
            {"asset": identifier, "resource": "ssh_key", "fingerprint": fingerprint, "finger": fingerprint},
        )
        require_success(create, CONTRACTS["ssh_key"].create_status)
        numeric_id = resolve_ssh_key_id(_listed_items(plan, transport, writer, "ssh_key"), fingerprint)
        _record_locator(log, identifier, "ssh_key",
                        {"key_id": numeric_id, "fingerprint": fingerprint, "finger": fingerprint})
    proof = _prove_before_delete(
        plan, transport, "ssh_key",
        {"fingerprint": fingerprint, "finger": fingerprint, "id": numeric_id},
    )
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "ssh_key",
                               {"key_id": numeric_id, "fingerprint": fingerprint})
    status = writer.delete(
        CONTRACTS["ssh_key"].delete_path.format(key_id=numeric_id),
        DELETE_STATUS["ssh_key"], resource="ssh_key",
    )
    after = _prove_after_delete(
        plan, transport, "ssh_key",
        {"fingerprint": fingerprint, "finger": fingerprint, "id": numeric_id}, proof,
    )
    _record_locator(log, identifier, "ssh_key", {"key_id": numeric_id, "done": True})
    return {"asset": identifier, "id": numeric_id, "fingerprint": fingerprint, "status": status,
            "state": after["state"], "reason": after.get("reason", ""), "resource": "ssh_key"}


def _case_gpg_key(plan, transport):
    """Create a fresh GPG key, record key_id before create, delete by key_id."""
    log, writer = _writer(plan, transport)
    identifier = asset_id("gpg-key")
    armored, fingerprint, key_id = run_gpg_material()
    with _defer_cleanup():
        create = writer.create(
            CONTRACTS["gpg_key"].create_path,
            {"gpg_content": armored},
            {"asset": identifier, "resource": "gpg_key", "key_id": key_id, "fingerprint": fingerprint},
        )
        require_success(create, CONTRACTS["gpg_key"].create_status)
        listed = resolve_gpg_key_id(_listed_items(plan, transport, writer, "gpg_key"),
                                    fingerprint=fingerprint, key_id=key_id)
        if listed != key_id:
            raise AssertionError("listed GPG key_id does not match the created key")
        _record_locator(log, identifier, "gpg_key", {"key_id": key_id, "fingerprint": fingerprint})
    user_id = str((plan.get("auth") or {}).get("user_id") or (plan.get("targets") or {}).get("user_id") or "dltest-user")
    target = {"user_id": user_id, "key_id": key_id, "fingerprint": fingerprint}
    proof = _prove_before_delete(plan, transport, "gpg_key", target)
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "gpg_key", {"key_id": key_id})
    status = writer.delete(
        CONTRACTS["gpg_key"].delete_path, DELETE_STATUS["gpg_key"],
        body={"key_id": key_id}, resource="gpg_key",
    )
    after = _prove_after_delete(plan, transport, "gpg_key", target, proof)
    _record_locator(log, identifier, "gpg_key", {"key_id": key_id, "done": True})
    return {"asset": identifier, "key_id": key_id, "status": status, "state": after["state"],
            "reason": after.get("reason", ""), "resource": "gpg_key"}


def _case_deferred_key(plan, transport):
    raise AssertionError("SSH and GPG deletion is deferred to DL-128")


def _case_intent_log(plan, transport):
    log, writer = _writer(plan, transport)
    log.prepare()
    mode = stat.S_IMODE(log.root.stat().st_mode)
    if mode != INTENT_DIR_MODE:
        raise AssertionError("intent directory mode is not 0700: " + oct(mode))
    identifier = asset_id("tag")
    with _defer_cleanup():
        create = writer.create(
            CONTRACTS["tag"].create_path, {"name": identifier, "target": "HEAD"},
            {"asset": identifier, "resource": "tag"},
        )
        require_success(create, CREATE_STATUS["tag"])
        created = common_data(create)
        if not isinstance(created, dict) or created.get("name") != identifier:
            raise AssertionError("tag create did not confirm the intended name")
    entries = log.entries()
    if not entries or entries[-1]["asset"] != identifier:
        raise AssertionError("intent entry missing before the create request")
    if not str(entries[-1].get("at") or "").strip():
        raise AssertionError("intent entry is missing a timestamp")
    mode = stat.S_IMODE(log.path.stat().st_mode)
    if mode != INTENT_FILE_MODE:
        raise AssertionError("intent log mode is not 0600: " + oct(mode))
    if KEEP_TEST_DATA:
        return _retain_created(log, identifier, "tag", {"name": identifier})
    status = writer.delete(
        CONTRACTS["tag"].delete_path.format(name=identifier),
        DELETE_STATUS["tag"], resource="tag",
    )
    _record_locator(log, identifier, "tag", {"done": True})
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
    return {"enabled": cli_gate()}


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
                       "SSH key deletion resolves the numeric id from the public-key fingerprint",
                       _case_ssh_key, matrix["ssh_key"]),
        ReversibleCase("reversible.gpg_key", "reversible.contracts", "gpg_key",
                       "GPG key deletion addresses the listed key_id", _case_gpg_key, matrix["gpg_key"]),
        ReversibleCase("reversible.intent_log", "reversible.intents", "tag",
                       "intent log is durable and 0600 inside a 0700 directory", _case_intent_log,
                       matrix["tag"]),
        ReversibleCase("reversible.token_redaction", "reversible.secrets", "access_token",
                       "temporary credentials never print in plaintext", _case_token_redaction),
        ReversibleCase("reversible.cli_gate", "reversible.cli", "tag",
                       "public reversible-write entry is enabled", _case_cli_gate),
        ReversibleCase("reversible.probe_absence", "reversible.probe", "gpg_key",
                       "independent_probe proves zero rows or degrades to manual check", _case_probe_absence, fixture=True),
        ReversibleCase("reversible.probe_visibility", "reversible.probe", "gpg_key",
                       "independent_probe shows the target row before delete", _case_probe_visibility, fixture=True),
        ReversibleCase("reversible.probe_degraded", "reversible.probe", "gpg_key",
                       "missing credentials, query errors, wrong database and same-named instances degrade",
                       _case_probe_degraded, fixture=True),
        ReversibleCase("reversible.listing_pagination", "reversible.probe", "tag",
                       "listing verification is cursor terminated and bounded by MAX_PROBE_PAGES",
                       _case_listing_pagination, fixture=True),
        ReversibleCase("reversible.report_states", "reversible.probe", "tag",
                       "cleanup report classifies VERIFIED_ABSENT, SKIP and UNVERIFIED_MANUAL_CHECK",
                       _case_report_states, fixture=True),
        ReversibleCase("reversible.signal_cleanup", "reversible.signals", "tag",
                       "SIGINT cleanup re-deletes dltest assets idempotently", _case_signal_cleanup,
                       fixture=True),
    ]


MAX_PROBE_PAGES = 100
VERIFIED_ABSENT = "VERIFIED_ABSENT"
UNVERIFIED_MANUAL_CHECK = "UNVERIFIED_MANUAL_CHECK"
RESIDUE_DETECTED = "RESIDUE_DETECTED"
REPORT_STATES = (VERIFIED_ABSENT, "SKIP", UNVERIFIED_MANUAL_CHECK)
# SQL probes cover only the tables whose columns are verified in callisto.
# Tag, token, SSH and webhook absence is checked through paginated listings.
TABLE_PROBES = {
    "gpg_key": {"table": "gpg_key", "locator": "key_id", "filters": ("user_id", "key_id", "fingerprint")},
    "oci_upload": {"table": "oci_upload", "locator": "uuid", "filters": ("uuid", "repo_name")},
}
LISTING_RESOURCES = ("tag", "access_token", "ssh_key", "webhook")


@dataclass(frozen=True)
class DatabaseIdentity:
    """Database instance identity: name plus the instance behind it."""

    database: str
    instance_id: str
    host: str = ""
    port: int = 0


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


def independent_probe(resource, target, *, reader, expected_identity, identity=None, read_only=True):
    """Read-only SQL evidence for one test asset.

    Observed identity is taken from the reader connection. A caller-supplied
    identity is never trusted on its own. Missing, negative, invalid or
    contradictory identity degrades to UNVERIFIED_MANUAL_CHECK.
    """
    if not read_only:
        raise ModeGateError("PROBE_READ_ONLY_REQUIRED", "independent_probe is read-only")
    query = build_absence_query(resource, target)
    if reader is None:
        return _manual("missing-read-only-credential")
    if not callable(getattr(reader, "observe", None)):
        return _manual("identity-unavailable")
    try:
        observed, rows = reader.observe(query)
    except Exception:
        return _manual("probe-query-failed")
    if not isinstance(observed, DatabaseIdentity) or not observed.database or not observed.instance_id:
        return _manual("identity-unavailable")
    if identity is not None and not identity_matches(identity, observed):
        return _manual("contradictory-identity")
    if expected_identity is None:
        return _manual("missing-expected-identity")
    if not identity_matches(observed, expected_identity):
        why = "wrong-database"
        if expected_identity is not None and observed.database == expected_identity.database:
            why = "same-name-other-instance"
        return _manual(why)
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
        return _manual("probe-query-failed")
    if rows == 0:
        return {"state": VERIFIED_ABSENT, "count": 0, "reason": "", "identity": observed}
    return {"state": "PRESENT", "count": rows, "reason": "", "identity": observed}


def pre_delete_visibility(resource, target, *, reader, expected_identity, identity=None):
    """The target record must be visible on the same instance before delete."""
    result = independent_probe(
        resource, target, reader=reader, identity=identity, expected_identity=expected_identity,
    )
    if result["state"] != "PRESENT" or not isinstance(result.get("count"), int) or result["count"] < 1:
        raise AssertionError("target is not visible before delete: " + result["state"] + " " + result.get("reason", ""))
    return result


def listing_match(resource, target):
    """Exact per-resource locator match for a listing row."""
    def locator(row):
        if resource in ("access_token", "webhook"):
            value = row.get("id")
            if type(value) is not int or value <= 0:
                raise AssertionError("listing id is not an integer")
        elif resource in ("tag", "ssh_key"):
            value = row.get("name") if resource == "tag" else row.get("finger", row.get("fingerprint"))
            if not isinstance(value, str) or not value.strip():
                raise AssertionError("listing locator is empty")
        else:
            raise AssertionError("unsupported listing resource")
        return value

    expected = locator(target)
    seen = set()

    def match(item):
        value = locator(item)
        if value in seen:
            raise AssertionError("repeated listing locator")
        seen.add(value)
        return value == expected
    return match


def _collect_listing(fetch_page, max_pages=MAX_PROBE_PAGES):
    """Cursor-terminated paginated listing check bounded by MAX_PROBE_PAGES."""
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages < 1 or max_pages > MAX_PROBE_PAGES:
        raise ModeGateError("PROBE_PAGE_BOUND", "page bound above MAX_PROBE_PAGES")
    cursor = None
    seen = set()
    pages = 0
    items = []
    total = None
    while True:
        if pages >= max_pages:
            raise AssertionError("page limit reached at " + str(MAX_PROBE_PAGES))
        response = fetch_page(cursor)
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
        reported = response.get("total")
        if reported is not None and (type(reported) is not int or reported < 0):
            raise AssertionError("invalid listing total")
        if pages > 1 and reported != total:
            raise AssertionError("listing total changed")
        total = reported
        items.extend(page_items)
        nxt = response.get("next")
        if total is not None:
            if nxt in (None, "") and len(items) != total:
                raise AssertionError("incomplete listing coverage")
            if nxt not in (None, "") and (not page_items or len(items) >= total):
                raise AssertionError("inconsistent listing continuation")
        if nxt not in (None, "") and (type(nxt) not in (str, int) or not str(nxt).strip()):
            raise AssertionError("invalid listing cursor")
        if nxt in (None, ""):
            if len(page_items) >= LISTING_PAGE_SIZE and response.get("total") is None and not response.get("complete"):
                raise AssertionError("listing page is truncated without total or cursor")
            break
        if nxt in seen or nxt == cursor:
            raise AssertionError("cursor did not advance")
        seen.add(nxt)
        cursor = nxt
    return items, pages


def verify_absent_in_listing(fetch_page, *, match, max_pages=MAX_PROBE_PAGES):
    items, pages = _collect_listing(fetch_page, max_pages)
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
    counts[RESIDUE_DETECTED] = 0
    for entry in entries:
        state = entry["state"]
        if state not in counts:
            raise ModeGateError("REPORT_STATE_UNKNOWN", "unknown report state: " + str(state))
        counts[state] += 1
    public = {state: counts[state] for state in REPORT_STATES}
    return {
        "entries": list(entries),
        "counts": public,
        "residue": counts[RESIDUE_DETECTED],
        "complete": counts[UNVERIFIED_MANUAL_CHECK] == 0 and counts[RESIDUE_DETECTED] == 0,
    }


def configured_identity(plan):
    """Independently configured database identity. The reader cannot supply it."""
    database = (plan or {}).get("database") or {}
    name = str(database.get("name") or database.get("database") or "").strip()
    instance = str(database.get("instance_id") or database.get("instance") or "").strip()
    host = str(database.get("host") or "").strip()
    if not name or not instance:
        return None
    return DatabaseIdentity(name, instance, host)


def configured_reader(plan):
    """Read-only SQL reader from the configured database path, or None."""
    database = (plan or {}).get("database") or {}
    dsn = str(database.get("readonly_dsn") or database.get("url") or "").strip()
    if not dsn:
        return None
    return SqlReader(dsn, configured_identity(plan))


class SqlReader:
    """Read-only COUNT reader. Query failure stays manual at the probe."""

    def __init__(self, dsn, identity):
        self.dsn = dsn
        self._identity = identity

    def _query(self, sql):
        psql = shutil.which("psql")
        if not psql:
            raise RuntimeError("psql is not available for the read-only probe")
        proc = subprocess.run(
            [psql, "-X", "-w", "-q", "-d", self.dsn, "-v", "ON_ERROR_STOP=1", "-t", "-A", "-c", sql],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15,
        )
        if proc.returncode != 0:
            raise RuntimeError("read-only query failed")
        return proc.stdout.strip()

    def observe(self, query):
        # Bind the count to this cluster and endpoint in the same SQL statement.
        literals = {key: "'" + str(value).replace("'", "''") + "'"
                    for key, value in query.params.items()}
        sql = (
            "BEGIN READ ONLY; SET LOCAL standard_conforming_strings = on; "
            "SELECT json_build_array(current_database(), system_identifier::text, "
            "host(inet_server_addr()), inet_server_port(), (" + query.sql % literals +
            ")) FROM pg_control_system(); ROLLBACK"
        )
        name, cluster, host, port, rows = json.loads(self._query(sql))
        if not all(isinstance(value, str) and value.strip() for value in (name, cluster, host)) \
                or type(port) is not int or not 0 < port <= 65535:
            raise ValueError("incomplete database identity")
        return DatabaseIdentity(name, cluster, host, port), rows


def probe_context(plan, transport):
    """Injected probe handles. A bare HTTP callable is not a probe context."""
    ctx = transport if isinstance(transport, dict) else {}
    reader = ctx.get("reader")
    if reader is None:
        reader = configured_reader(plan)
    expected = ctx.get("expected")
    if expected is None:
        expected = configured_identity(plan)
    return {
        "reader": reader,
        "expected": expected,
        "pages": ctx.get("pages"),
        "deleter": ctx.get("deleter"),
        "intent_root": ctx.get("intent_root") or (plan.get("targets") or {}).get("intent_root"),
        "http": None if isinstance(transport, dict) else transport,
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


def _listed_items(plan, transport, writer, resource):
    """Collect every listing page when the transport can paginate. Otherwise read once."""
    fetch = _listing_fetch(plan, transport, resource)
    if fetch is None:
        listing = writer.read(CONTRACTS[resource].list_path)
        require_success(listing, 200)
        return payload_of(listing)
    items, _ = _collect_listing(fetch)
    return {"req_result": True, "data": items}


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
        if resource == "tag":
            path = path + "?page=" + str(page) + "&per_page=20&path=/"
        elif page > 1 or resource == "webhook":
            path = path + "?page=" + str(page) + "&per_page=20"
        _, writer = _writer(plan, http)
        response = writer.read(path)
        status = status_of(response)
        body = payload_of(response)
        return _decode_listing_page(resource, status, body, page)

    return fetch


def _prove_before_delete(plan, transport, resource, target):
    ctx = probe_context(plan, transport)
    if resource in TABLE_PROBES:
        if ctx["reader"] is None:
            return _manual("missing-read-only-credential")
        expected = ctx["expected"]
        if expected is None:
            return _manual("missing-expected-identity")
        try:
            visible = pre_delete_visibility(
                resource, target, reader=ctx["reader"], expected_identity=expected,
            )
        except AssertionError as exc:
            return {"state": UNVERIFIED_MANUAL_CHECK, "count": None, "reason": str(exc), "target": dict(target)}
        visible = dict(visible)
        visible["target"] = dict(target)
        visible["resource"] = resource
        return visible
    fetch = _listing_fetch(plan, transport, resource)
    if fetch is None:
        return dict(_manual("missing-listing"), target=dict(target), resource=resource)
    try:
        report = verify_absent_in_listing(fetch, match=listing_match(resource, target))
    except (AssertionError, ModeGateError, ValueError):
        return dict(_manual("listing-unavailable"), target=dict(target), resource=resource)
    if report["state"] != RESIDUE_DETECTED:
        return dict(_manual("target-not-visible-before-delete"), target=dict(target), resource=resource)
    return {"state": "PRESENT", "count": report["count"], "reason": "", "target": dict(target), "resource": resource}


def _prove_after_delete(plan, transport, resource, target, before):
    if before.get("target") not in (None, dict(target)) and before.get("target") != dict(target):
        return _manual("probe-target-mismatch")
    ctx = probe_context(plan, transport)
    if resource in TABLE_PROBES:
        if ctx["reader"] is None:
            return _manual("missing-read-only-credential")
        expected = ctx["expected"]
        if expected is None:
            return _manual("missing-expected-identity")
        result = independent_probe(resource, target, reader=ctx["reader"], expected_identity=expected)
        if (result["state"] == VERIFIED_ABSENT and before.get("state") == "PRESENT"
                and (not before.get("identity") or before["identity"] != result.get("identity"))):
            return _manual("database-instance-changed")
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

    def observe(self, query):
        return self._identity, self.count(query)

    def identity(self):
        return self._identity

    def count(self, query):
        self.queries.append(query)
        value = self.rows(query) if callable(self.rows) else self.rows
        return value


GPG_TARGET = {"user_id": "dltest-user", "key_id": "dltest-gpg-1"}
GPG_IDENTITY = DatabaseIdentity("mega2", "instance-a")


def _case_probe_absence(plan, transport):
    ctx = probe_context(plan, transport)
    expected = ctx["expected"] or GPG_IDENTITY
    result = independent_probe("gpg_key", GPG_TARGET, reader=ctx["reader"], expected_identity=expected)
    if ctx["reader"] is None:
        if result["state"] != UNVERIFIED_MANUAL_CHECK:
            raise AssertionError("missing credential did not degrade to UNVERIFIED_MANUAL_CHECK")
        return {"state": result["state"], "reason": result["reason"], "asset": GPG_TARGET["key_id"], "resource": "gpg_key"}
    if result["state"] != VERIFIED_ABSENT:
        raise AssertionError("absence probe did not verify an absent row: " + result["state"])
    return {"state": result["state"], "reason": result.get("reason", ""), "asset": GPG_TARGET["key_id"], "resource": "gpg_key"}


def _case_probe_visibility(plan, transport):
    ctx = probe_context(plan, transport)
    if ctx["reader"] is None:
        return {"state": UNVERIFIED_MANUAL_CHECK, "reason": "missing-read-only-credential",
                "asset": GPG_TARGET["key_id"], "resource": "gpg_key"}
    expected = ctx["expected"] or GPG_IDENTITY
    result = pre_delete_visibility("gpg_key", GPG_TARGET, reader=ctx["reader"], expected_identity=expected)
    return {"visible": result["count"], "state": "PRESENT", "asset": GPG_TARGET["key_id"], "resource": "gpg_key"}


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
    degraded["caller-identity-override"] = independent_probe(
        "gpg_key", GPG_TARGET, reader=RowReader("mega2", "instance-b", 0),
        identity=GPG_IDENTITY, expected_identity=GPG_IDENTITY)
    for name, result in degraded.items():
        if result["state"] != UNVERIFIED_MANUAL_CHECK:
            raise AssertionError("degradation missing for " + name)
    if degraded["caller-identity-override"]["reason"] != "contradictory-identity":
        raise AssertionError("caller identity override was trusted")
    return {"degraded": sorted(degraded), "state": UNVERIFIED_MANUAL_CHECK, "reason": "degradation-matrix",
            "asset": "dltest-gpg-degraded", "resource": "gpg_key"}


def _case_listing_pagination(plan, transport):
    ctx = probe_context(plan, transport)

    def paged(pages, statuses=None):
        statuses = statuses or {}

        def fetch(cursor):
            index = 0 if cursor is None else int(cursor)
            page = pages[index]
            return {"status": statuses.get(index, 200), "items": page,
                    "next": None if index + 1 >= len(pages) else str(index + 1)}

        return fetch

    report = verify_absent_in_listing(paged([[], [{"name": "other"}], []]), match=lambda item: item.get("name") == "dltest-x")
    if report["state"] != VERIFIED_ABSENT or report["pages"] != 3:
        raise AssertionError("cursor terminated listing did not verify absence")
    surviving = verify_absent_in_listing(
        paged([[{"id": 1, "name": "other"}], [{"id": 7, "target_url": "https://hooks.example.test/dltest"}]]),
        match=listing_match("webhook", {"id": 7}),
    )
    if surviving["state"] != RESIDUE_DETECTED:
        raise AssertionError("webhook id on a later page was missed")
    if ctx["pages"] is not None:
        custom = verify_absent_in_listing(ctx["pages"], match=listing_match("tag", {"name": "dltest-x"}))
        if custom["state"] != VERIFIED_ABSENT:
            raise AssertionError("injected listing is not absent")
    try:
        verify_absent_in_listing(paged([[], []], {1: 503}), match=lambda item: False)
    except AssertionError as exc:
        if "503" not in str(exc):
            raise
    else:
        raise AssertionError("non-2xx page was accepted")
    try:
        verify_absent_in_listing(lambda cursor: {"status": 200, "items": {"id": 7}, "next": None}, match=lambda item: False)
    except AssertionError as exc:
        if "not a list" not in str(exc):
            raise
    else:
        raise AssertionError("non-list items were accepted")

    def repeating(cursor):
        return {"status": 200, "items": [], "next": "same"}

    try:
        verify_absent_in_listing(repeating, match=lambda item: False)
    except AssertionError as exc:
        if "cursor did not advance" not in str(exc):
            raise
    else:
        raise AssertionError("repeating cursor was accepted")
    try:
        verify_absent_in_listing(paged([[] for _ in range(MAX_PROBE_PAGES + 2)]), match=lambda item: False)
    except AssertionError as exc:
        if str(MAX_PROBE_PAGES) not in str(exc):
            raise
    else:
        raise AssertionError("page bound was not enforced")
    if MAX_PROBE_PAGES != 100:
        raise AssertionError("MAX_PROBE_PAGES drifted")
    return {"pages": report["pages"], "bound": MAX_PROBE_PAGES, "state": VERIFIED_ABSENT,
            "asset": "dltest-listing", "resource": "tag"}


def _case_report_states(plan, transport):
    entries = [
        report_entry("tag", "dltest-tag-1", VERIFIED_ABSENT),
        report_entry("oci_upload", "dltest-upload-1", "SKIP", "oci-disabled"),
        report_entry("gpg_key", "dltest-gpg-1", UNVERIFIED_MANUAL_CHECK, "missing-read-only-credential"),
    ]
    report = build_report(entries)
    if report["counts"] != {VERIFIED_ABSENT: 1, "SKIP": 1, UNVERIFIED_MANUAL_CHECK: 1}:
        raise AssertionError("report states are not classified exactly")
    if report["complete"]:
        raise AssertionError("a manual-check entry must not be reported complete")
    try:
        report_entry("tag", "dltest-tag-2", "CLEAN")
    except ModeGateError as exc:
        if exc.code != "REPORT_STATE_UNKNOWN":
            raise
    else:
        raise AssertionError("unknown report state accepted")
    return {"counts": report["counts"], "entries": entries, "state": UNVERIFIED_MANUAL_CHECK,
            "reason": "missing-read-only-credential", "asset": "dltest-gpg-1", "resource": "gpg_key"}


class SignalCleanup:
    """Idempotent re-delete of `dltest-` assets recorded in the intent log."""

    def __init__(self, intent_log, deleter, include_kept=True, plan=None):
        self.plan = plan
        self.intent_log = intent_log
        self.deleter = deleter
        self.include_kept = include_kept

    def pending(self):
        return [entry for entry in self.intent_log.folded_entries()
                if str(entry.get("asset", "")).startswith(DLTEST_PREFIX)
                and entry.get("done") is not True
                and (self.include_kept or entry.get("kept") is not True)]

    def cleanup(self, signal_name="SIGINT"):
        lock_path = self.intent_log.root / "cleanup.lock"
        self.intent_log.prepare()
        lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            if self.deleter is None:
                pending = self.pending()
                return {"signal": signal_name, "removed": [], "deleted": False,
                        "unresolved": [entry["asset"] for entry in pending],
                        "remaining": [entry["asset"] for entry in pending]}
            removed = []
            unresolved = []
            for entry in list(self.pending()):
                try:
                    _owned_entry(entry, self.plan)
                    self.deleter(entry)
                except Exception:
                    unresolved.append(entry["asset"])
                    continue
                self.intent_log.append_update({
                    "asset": entry["asset"],
                    "resource": entry.get("resource", "tag"),
                    "done": True,
                })
                removed.append(entry["asset"])
            return {"signal": signal_name, "removed": removed, "deleted": bool(removed),
                    "unresolved": unresolved, "remaining": [entry["asset"] for entry in self.pending()]}
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)


def resource_deleter(plan, transport):
    """Delete one intent entry through the source-verified contract."""
    http = transport.get("http") if isinstance(transport, dict) else transport
    if not callable(http):
        return None

    def delete(entry):
        resource = entry.get("resource")
        contract = CONTRACTS.get(resource)
        if contract is None:
            raise ModeGateError("WRITE_NOT_WHITELISTED", "cleanup resource is not whitelisted")
        _owned_entry(entry, plan)
        log, writer = _writer(plan, http)
        if resource == "ssh_key" and not (entry.get("id") or entry.get("key_id")):
            fingerprint = entry.get("fingerprint") or entry.get("finger")
            if not fingerprint:
                raise ModeGateError("CLEANUP_LOCATOR_REQUIRED", "missing SSH fingerprint")
            listing = writer.read(contract.list_path)
            require_success(listing, 200)
            entry = dict(entry, id=resolve_ssh_key_id(payload_of(listing), fingerprint))
        path, body = _cleanup_delete_path(entry)
        status = status_of(writer.send("DELETE", path, body))
        if status not in (404, contract.delete_status):
            raise AssertionError("cleanup delete returned " + str(status))
        return log

    return delete


def _case_signal_cleanup(plan, transport):
    ctx = probe_context(plan, transport)
    # Synthetic cleanup must not retire intents in the operational project log.
    root = Path(tempfile.mkdtemp(prefix="dltest-signal-"))
    os.chmod(root, 0o700)
    if ctx.get("deleter"):
        root = Path(ctx["intent_root"] or default_intent_root(plan))
    log = IntentLog(root)
    log.record({"asset": asset_id("tag"), "resource": "tag"})
    log.record({"asset": asset_id("webhook"), "resource": "webhook", "id": 11})
    deleted = []
    deleter = ctx["deleter"] or (lambda entry: deleted.append(entry["asset"]))
    cleanup = SignalCleanup(log, deleter)
    first = cleanup.cleanup("SIGINT")
    second = cleanup.cleanup("SIGINT")
    if not first["removed"] or second["removed"]:
        raise AssertionError("signal cleanup is not idempotent")
    if first["remaining"]:
        raise AssertionError("signal cleanup left dltest assets behind")
    return {"removed": len(first["removed"]), "state": VERIFIED_ABSENT, "asset": first["removed"][0], "resource": "tag"}


_INTENT_CRITICAL = 0


_PENDING_SIGNAL = {"name": None, "busy": False}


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


def mask_listed_token(value):
    """Same mask as Mega2 ListToken::from: replace plaintext[7:32]."""
    text = str(value)
    if len(text) >= 32:
        return text[:7] + "-******-" + text[32:]
    return "******"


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


@contextmanager
def _defer_cleanup():
    """Drain interrupts only after the outer create and locator append finish."""
    global _INTENT_CRITICAL
    _INTENT_CRITICAL += 1
    try:
        yield
    finally:
        _INTENT_CRITICAL -= 1
        _drain_pending_signal()


def intent_in_critical():
    return _INTENT_CRITICAL > 0


def _drain_pending_signal():
    name = _PENDING_SIGNAL.get("name")
    if not name or _PENDING_SIGNAL.get("busy") or intent_in_critical():
        return
    callback = _PENDING_SIGNAL.get("callback")
    if not callable(callback):
        return
    _PENDING_SIGNAL["name"] = None
    callback(name)


def _remember_token_payload(response):
    try:
        body = payload_of(response)
    except Exception:
        return
    if isinstance(body, dict) and isinstance(body.get("data"), str) and body.get("data"):
        remember_secret(body.get("data"))
    elif isinstance(body, str) and body:
        remember_secret(body)


LISTING_PAGE_SIZE = 20


OPERATIONAL_CASES = (
    "reversible.webhook",
    "reversible.access_token",
    "reversible.tag_delete",
    "reversible.oci_upload",
    "reversible.intent_log",
    "reversible.ssh_key",
    "reversible.gpg_key",
)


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
            total = body.get("total")
            nxt = body.get("next")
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
    if nxt not in (None, "") and (type(nxt) not in (str, int) or str(nxt) != str(page + 1)):
        raise AssertionError("listing page is not consecutive")
    if nxt in (None, "") and total is None and not complete and len(items) >= LISTING_PAGE_SIZE:
        raise AssertionError("listing page is truncated without total or cursor")
    return {"status": status, "items": items, "next": nxt, "total": total, "complete": complete}


def _same_target(before, target):
    recorded = before.get("target")
    if recorded in (None, {}):
        return True
    return dict(recorded) == dict(target)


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
