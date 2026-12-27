"""Durable write-authority manifest v1, sandbox lock container and dual anchors.

The authority manifest is the single mutable decision record. Every manifest
write goes through ``sync_manifest_durable``: fsync the temporary file, call
``os.replace`` on the target and then fsync the parent directory. If the parent
directory sync fails after the replace, a private pending marker stays behind
and ``inspect_local_write_authority`` refuses irreversible operations until
``sync_manifest_durable(manifest_path)`` reconciles the durable write.

Read-only inspection and adoption are separate: ``inspect_local_write_authority``
never writes, creates or removes Docker objects, while
``commit_local_write_authority_adoption`` performs the claim state machine
(.claim-intent.json -> mega2-auth-* container and labelled volume ->
deployment-manifest.json -> remove intent) only after the caller's read-only
prechecks passed.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA_VERSION = 1
MANIFEST_NAME = "deployment-manifest.json"
CLAIM_INTENT_NAME = ".claim-intent.json"
SCOPE_NAME = ".mega2-scope.json"
PENDING_SYNC_NAME = ".manifest-sync-pending"
OVERRIDE_NAME = "pinned-images-override.yml"
AUTHORITY_COMPOSE_NAME = "authority-compose.override.yml"
AUTHORITY_SCHEMA_V1 = "1"

LOCK_NAME_PREFIX = "mega2-lock-"
AUTH_NAME_PREFIX = "mega2-auth-"

CONTAINER_ID_RE = re.compile(r"^[0-9a-f]{64}$")
LOCK_TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")

LABEL_DEPLOYMENT_ID = "com.mega2.deployment_id"
LABEL_AUTHORITY_ROOT = "com.mega2.authority_root"
LABEL_PROJECT = "com.mega2.project"
LABEL_SCHEMA = "com.mega2.authority_schema"
LABEL_LOCK_TOKEN = "com.mega2.lock_token"
LABEL_OWNER_HOST = "com.mega2.owner_host_id"
LABEL_OWNER_MACHINE = "com.mega2.owner_machine_id"
LABEL_OWNER_BOOT = "com.mega2.owner_boot_id"
LABEL_OWNER_PID = "com.mega2.owner_pid"
LABEL_OWNER_START = "com.mega2.owner_pid_starttime"
LABEL_LOCK_ROOT = "com.mega2.authority_root"

LOCK_LOOP = 'trap "exit 0" TERM INT; while :; do sleep 3600 & wait $!; done'

ANCHOR_ROLE_ORDER = ("nginx", "redis", "postgres", "mega2")
DEFAULT_DEPLOY_IMAGES = {
    "nginx": "nginx:stable-alpine",
    "redis": "redis:8.10.1-alpine3.23",
    "postgres": "postgres:18.7-alpine3.24",
    "mega2": "genedna/mega2:latest",
}

CHALLENGE_STATES = (
    "clean",
    "active",
    "cutover_committed",
    "cutover-frozen",
    "migrated-out",
    "revoke_unfreezing",
    "PENDING",
    "committing",
    "COMMITTED",
    "REVOKED",
)

WRITE_AUTHORITY_STATES = frozenset({"clean", "active", "cutover_committed"})
ORDINARY_WRITE_OPS = frozenset({"deploy", "start", "rebuild", "backup", "restore", "update"})
READ_ONLY_OPS = frozenset({"status", "update_check", "show_grant_pubkey"})

# Per-operation state matrix from the unified entry state transition table.
OP_MATRIX = {
    "status": {"states": CHALLENGE_STATES, "grant": "any"},
    "update_check": {"states": CHALLENGE_STATES, "grant": "any"},
    "show_grant_pubkey": {"states": CHALLENGE_STATES, "grant": "any"},
    "authority_repair": {"states": CHALLENGE_STATES, "grant": "any"},
    "authority_unlock": {"states": CHALLENGE_STATES, "grant": "any"},
    "authority_adopt": {"states": CHALLENGE_STATES, "grant": "any"},
    "deploy": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "start": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "rebuild": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "backup": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "restore": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "update": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "migrate_export": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
    "migrate_unfreeze": {"states": {"cutover-frozen"}, "grant": "none"},
    "migrate_unfreeze_revoke": {"states": {"migrated-out", "revoke_unfreezing"}, "grant": "required"},
    "migrate_authorize_cutover": {"states": {"cutover-frozen", "migrated-out"}, "grant": "any"},
    "migrate_prepare_target": {"states": {"clean", "active", "REVOKED"}, "grant": "any"},
    "migrate_import_cutover": {
        "states": {"clean", "active", "PENDING", "committing", "COMMITTED", "REVOKED"},
        "grant": "any",
    },
    "migrate_revoke_cutover": {"states": {"PENDING", "REVOKED"}, "grant": "any"},
    "migrate_import_drill": {"states": {"clean", "active", "cutover_committed"}, "grant": "any"},
    "migrate_drill_cleanup": {"states": CHALLENGE_STATES, "grant": "any"},
    "wipe": {"states": frozenset({"clean", "active", "cutover_committed", "REVOKED"}), "grant": "none"},
    "test": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
}

CREDENTIAL_KEY_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|pgpass|(?:^|[_.\-])pass(?:$|[_.\-])|secret|token|passphrase|api[_-]?key|private[_-]?key|access[_-]?key)"
)
DSN_CREDENTIAL_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://(?:[^\s/@]*:[^\s@]+@|[^\s/?#]*\?[^\s]*password=)"
)
LIBPQ_PASSWORD_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9])(?:[A-Za-z0-9_.-]*?)(?:password|passwd|pwd)\s*[:=]\s*\S+"
)
URL_QUERY_PASSWORD_RE = re.compile(r"(?i)(?:^|[?&])[A-Za-z0-9_.-]*password=")
BEARER_RE = re.compile(r"(?i)authorization\s*:\s*bearer\s+\S+")
FLAG_PASSWORD_RE = re.compile(r"(?i)--pass(?:word|wd)?(?:\s+|=)\S+")
CREDENTIAL_ASSIGN_RE = re.compile(
    r"(?i)(?:^|[^A-Za-z0-9_])([A-Za-z_][A-Za-z0-9_.-]*)\s*[:=]\s*\S+"
)
PINNED_IMAGE_FIELDS = frozenset({"image", "digest", "id", "platform", "reference"})
MANIFEST_FIELDS = frozenset({
    "schema_version",
    "deployment_id",
    "project",
    "authority_root",
    "generation",
    "authority_tx_id",
    "challenge_state",
    "active_grant",
    "maintenance_fence",
    "pinned_images",
    "created_at",
    "updated_at",
    "adoption_source",
    "compose_reference",
})
DECISION_FIELDS = ("challenge_state", "active_grant")
PIN_MOUNT_TARGET = "/var/run/mega2-authority-pin"
LOCAL_AUTHORITY_NAME = ".mega2-authority.json"
SYSTEM_LOCAL_AUTHORITY_DIR = "/var/lib/mega2"
LEGACY_ARTIFACT_NAMES = (
    "deploy-state.json",
    "deploy-local.compose.yml",
    "generation.json",
    "postgres.env",
)
PROJECT_LOCK_NAME = ".lock"
ABSENCE_MARKERS = (
    "no such object",
    "no such container",
    "no such volume",
    "no such image",
)


class AuthorityError(RuntimeError):
    """Fail-closed authority error carrying a stable machine code."""

    def __init__(self, code, message=""):
        self.code = code
        self.message = message or code
        super().__init__(f"{code}: {self.message}" if message else code)

    def as_dict(self):
        return {"code": self.code, "message": self.message}


# ---------------------------------------------------------------------------
# Durable private writes and parent-directory fsync
# ---------------------------------------------------------------------------


def utc_now(now=None):
    if now is None:
        now = datetime.now(timezone.utc)
    if isinstance(now, str):
        return now
    return now.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _full_fsync(fd):
    if hasattr(fcntl, "F_FULLFSYNC"):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError:
            pass
    os.fsync(fd)


def fsync_dir(path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        _full_fsync(fd)
    finally:
        os.close(fd)


def manifest_path(authority_root):
    return Path(authority_root) / MANIFEST_NAME


def claim_intent_path(authority_root):
    return Path(authority_root) / CLAIM_INTENT_NAME


def scope_path(authority_root):
    return Path(authority_root) / SCOPE_NAME


def pending_sync_path(manifest_file):
    return Path(manifest_file).parent / PENDING_SYNC_NAME


def manifest_sync_pending(manifest_file):
    return pending_sync_path(manifest_file).exists()


def _write_private_file(path, payload, mode=0o600):
    path = Path(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
        handle.flush()
        _full_fsync(handle.fileno())
    os.chmod(str(path), mode)
    return path


def _write_pending_marker(manifest_file, fsync_parent=fsync_dir):
    marker = pending_sync_path(manifest_file)
    payload = json.dumps({"target": str(manifest_file), "pid": os.getpid()}, sort_keys=True).encode("utf-8") + b"\n"
    written = _write_private_file(marker, payload)
    try:
        fsync_parent(Path(manifest_file).parent)
    except OSError as exc:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        raise AuthorityError("MANIFEST_DIR_SYNC_PENDING", f"pending marker directory sync failed: {exc}")
    return written


class _DirSyncError(OSError):
    """Raised when parent directory fsync fails after os.replace."""


def _sweep_stale_temps(path):
    path = Path(path)
    parent = path.parent
    if not parent.is_dir():
        return
    prefix = f".{path.name}.tmp-"
    for child in parent.iterdir():
        if child.name.startswith(prefix) and child.is_file() and not child.is_symlink():
            try:
                child.unlink()
            except FileNotFoundError:
                pass


def _durable_write(path, payload, mode=0o600, fsync_parent=fsync_dir):
    path = Path(path)
    parent = path.parent
    tmp = parent / f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(6)}"
    replaced = False
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            _full_fsync(handle.fileno())
        os.replace(str(tmp), str(path))
        replaced = True
        os.chmod(str(path), mode)
    except OSError:
        if replaced:
            raise _DirSyncError("manifest replace completed but the durable follow-up failed")
        raise
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
    try:
        fsync_parent(parent)
    except OSError as exc:
        raise _DirSyncError(str(exc)) from exc
    return path


def _remove_pending_marker(manifest_file, fsync_parent):
    marker = pending_sync_path(manifest_file)
    try:
        marker.unlink()
    except FileNotFoundError:
        return
    try:
        fsync_parent(Path(manifest_file).parent)
    except OSError:
        # The durable write itself already completed; a non-durable marker
        # removal only causes a harmless extra reconcile on the next run.
        return


def _durable_tx_id(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    tx = data.get("authority_tx_id", 0) if isinstance(data, dict) else None
    if not isinstance(tx, int) or isinstance(tx, bool) or tx < 0:
        return None
    return tx


def sync_manifest_durable(manifest_file, manifest=None, *, fsync_parent=None, now=None, ownership_guard=None):
    """Atomically persist a 0600 manifest with parent directory fsync.

    With ``manifest=None`` the existing file is re-synced (file and parent
    directory) and the pending marker is cleared, completing a durable write
    whose directory sync failed before a restart. A pre-replace interruption
    leaves no committed manifest; reconcile then sweeps stale temps and clears
    the uncommitted marker so Prefix 0a can resume.
    """
    path = Path(manifest_file)
    if fsync_parent is None:
        fsync_parent = fsync_dir
    if manifest is None:
        _sweep_stale_temps(path)
        if path.is_symlink():
            raise AuthorityError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
        if not path.is_file():
            if manifest_sync_pending(path):
                _remove_pending_marker(path, fsync_parent)
            return None
        payload = path.read_bytes()
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise AuthorityError("MANIFEST_CORRUPT", str(exc))
        validate_manifest(data)
        fd = os.open(str(path), os.O_RDONLY)
        try:
            _full_fsync(fd)
        finally:
            os.close(fd)
        try:
            fsync_parent(path.parent)
        except OSError as exc:
            raise AuthorityError("MANIFEST_DIR_SYNC_PENDING", f"parent directory sync failed: {exc}")
        if ownership_guard is not None:
            ownership_guard()
        _remove_pending_marker(path, fsync_parent)
        intent = read_claim_intent(path.parent)
        if intent is not None and intent.get("deployment_id") == data.get("deployment_id"):
            remove_claim_intent(path.parent, fsync_parent=fsync_parent)
        return data
    candidate = copy.deepcopy(manifest)
    candidate["schema_version"] = candidate.get("schema_version", SCHEMA_VERSION)
    current_tx = candidate.get("authority_tx_id", 0)
    if not isinstance(current_tx, int) or isinstance(current_tx, bool) or current_tx < 0:
        raise AuthorityError("MANIFEST_CORRUPT", "authority_tx_id must be a non-negative integer")
    if manifest_sync_pending(path):
        raise AuthorityError(
            "MANIFEST_DIR_SYNC_REQUIRED",
            "an unresolved .manifest-sync-pending marker blocks a new manifest write",
        )
    durable_tx = _durable_tx_id(path)
    if durable_tx is not None and current_tx < durable_tx:
        raise AuthorityError(
            "MANIFEST_STALE",
            f"refusing stale manifest write: caller tx {current_tx} is behind durable tx {durable_tx}",
        )
    candidate["authority_tx_id"] = (durable_tx if durable_tx is not None else current_tx) + 1
    candidate["updated_at"] = utc_now(now)
    validate_manifest(candidate)
    payload = (json.dumps(candidate, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    _write_pending_marker(path, fsync_parent=fsync_dir)
    if ownership_guard is not None:
        try:
            ownership_guard()
        except Exception:
            try:
                pending_sync_path(path).unlink()
            except FileNotFoundError:
                pass
            raise
    try:
        _durable_write(path, payload, mode=0o600, fsync_parent=fsync_parent)
    except _DirSyncError as exc:
        raise AuthorityError("MANIFEST_DIR_SYNC_PENDING", f"parent directory sync failed after replace: {exc}")
    except OSError:
        if path.is_file() and manifest_sync_pending(path):
            # Replace already published the new bytes; keep the marker.
            raise AuthorityError("MANIFEST_DIR_SYNC_PENDING", "manifest replace completed before a later failure")
        try:
            pending_sync_path(path).unlink()
        except FileNotFoundError:
            pass
        raise
    _remove_pending_marker(path, fsync_parent)
    return candidate


# ---------------------------------------------------------------------------
# Manifest validation and credential refusal
# ---------------------------------------------------------------------------


def find_plaintext_credentials(value, pointer="$"):
    hits = []
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            child = f"{pointer}.{name}"
            if CREDENTIAL_KEY_RE.search(name):
                hits.append(child)
            hits.extend(find_plaintext_credentials(item, child))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(find_plaintext_credentials(item, f"{pointer}[{index}]"))
    elif isinstance(value, str):
        if (
            DSN_CREDENTIAL_RE.search(value)
            or LIBPQ_PASSWORD_RE.search(value)
            or URL_QUERY_PASSWORD_RE.search(value)
            or BEARER_RE.search(value)
            or FLAG_PASSWORD_RE.search(value)
        ):
            hits.append(pointer)
        else:
            for match in CREDENTIAL_ASSIGN_RE.finditer(value):
                if CREDENTIAL_KEY_RE.search(match.group(1)):
                    hits.append(pointer)
                    break
    return hits


def validate_manifest(manifest):
    if not isinstance(manifest, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "manifest must be an object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise AuthorityError("MANIFEST_CORRUPT", "unsupported manifest schema_version")
    for key in ("deployment_id", "project", "authority_root"):
        value = manifest.get(key)
        if not isinstance(value, str) or not value:
            raise AuthorityError("MANIFEST_CORRUPT", f"missing {key}")
    unknown = sorted(set(manifest) - MANIFEST_FIELDS)
    hits = find_plaintext_credentials(manifest)
    if hits:
        raise AuthorityError(
            "MANIFEST_PLAINTEXT_CREDENTIAL",
            "authority manifest must not contain plaintext credentials: " + ", ".join(sorted(hits)),
        )
    generation = manifest.get("generation", 0)
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
        raise AuthorityError("MANIFEST_CORRUPT", "generation must be a non-negative integer")
    tx = manifest.get("authority_tx_id", 0)
    if not isinstance(tx, int) or isinstance(tx, bool) or tx < 0:
        raise AuthorityError("MANIFEST_CORRUPT", "authority_tx_id must be a non-negative integer")
    for key in DECISION_FIELDS:
        if key not in manifest:
            raise AuthorityError("MANIFEST_CORRUPT", f"decision field {key} is required")
    state = manifest.get("challenge_state")
    if state not in CHALLENGE_STATES:
        raise AuthorityError("MANIFEST_CORRUPT", f"unknown challenge_state {state!r}")
    grant = manifest.get("active_grant")
    if grant is not None and not isinstance(grant, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "active_grant must be an object or null")
    if unknown:
        raise AuthorityError("MANIFEST_CORRUPT", "manifest field is not in the schema: " + ", ".join(unknown))
    pinned = manifest.get("pinned_images", {})
    if not isinstance(pinned, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "pinned_images must be an object")
    _validate_pinned_images(pinned)
    reference = manifest.get("compose_reference")
    if reference is not None and reference != compose_authority_reference(manifest["project"]):
        raise AuthorityError("MANIFEST_CORRUPT", "compose_reference does not match the project pin")
    return manifest


def _validate_pinned_images(pinned):
    """pinned_images values are image strings or a closed object of string fields."""
    for role, spec in pinned.items():
        if not isinstance(role, str) or not role:
            raise AuthorityError("MANIFEST_CORRUPT", "pinned_images role must be a non-empty string")
        if isinstance(spec, str):
            continue
        if not isinstance(spec, dict):
            raise AuthorityError("MANIFEST_CORRUPT", "pinned_images entry must be a string or object")
        extra = sorted(set(spec) - PINNED_IMAGE_FIELDS)
        if extra:
            raise AuthorityError(
                "MANIFEST_CORRUPT",
                "pinned_images field is not in the schema: " + ", ".join(extra),
            )
        for key, item in spec.items():
            if not isinstance(item, str):
                raise AuthorityError("MANIFEST_CORRUPT", f"pinned_images.{role}.{key} must be a string")


def new_deployment_id():
    return str(uuid.uuid4())


def new_manifest(deployment_id, project, authority_root, *, generation=0, challenge_state="clean", now=None):
    return {
        "schema_version": SCHEMA_VERSION,
        "deployment_id": deployment_id,
        "project": project,
        "authority_root": str(authority_root),
        "generation": int(generation),
        "authority_tx_id": 0,
        "challenge_state": challenge_state,
        "active_grant": None,
        "maintenance_fence": None,
        "pinned_images": {},
        "created_at": utc_now(now),
        "updated_at": utc_now(now),
    }


def load_manifest(manifest_file):
    path = Path(manifest_file)
    if path.is_symlink():
        raise AuthorityError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthorityError("MANIFEST_CORRUPT", str(exc))
    return validate_manifest(data)


# ---------------------------------------------------------------------------
# Docker CLI adapter
# ---------------------------------------------------------------------------


class DockerClient:
    """Thin docker CLI adapter. Tests inject an object exposing ``run``.

    ``environ`` is the only environment passed to docker. A session must not
    inherit a different ``DOCKER_HOST`` from the process while the caller
    passed another map.
    """

    def __init__(self, environ=None):
        self.environ = None if environ is None else dict(environ)

    def run(self, *args):
        env = None
        if self.environ is not None:
            env = dict(self.environ)
            env.setdefault("PATH", os.environ.get("PATH", "/usr/bin:/bin"))
        proc = subprocess.run(
            ["docker", *[str(a) for a in args]],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr


REAL_DOCKER_CLIENT = DockerClient


DAEMON_ERROR_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "dial unix",
    "connection refused",
)


def is_daemon_error(stderr):
    text = (stderr or "").lower()
    return any(marker in text for marker in DAEMON_ERROR_MARKERS)


def is_positive_absence(stderr):
    text = (stderr or "").lower()
    return any(marker in text for marker in ABSENCE_MARKERS)


def _transport_failure(text):
    lowered = (text or "").lower()
    return any(token in lowered for token in (
        "deadline exceeded",
        "i/o timeout",
        "timed out",
        "tls:",
        "x509",
        "failed to connect",
        "cannot connect",
        "connection refused",
        "error during connect",
    ))


def _check_rc(rc, out, err, action):
    if rc == 0:
        return
    blob = f"{err or ''} {out or ''}"
    detail = (err or out or "").strip()
    if is_daemon_error(blob) or _transport_failure(blob):
        raise AuthorityError("DAEMON_UNREACHABLE", f"{action}: Docker daemon is unreachable: {detail}")
    if "image pull" in action:
        raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", f"{action} failed: {detail}")
    raise AuthorityError("DOCKER_COMMAND_FAILED", f"{action} failed: {detail}")


def _parse_inspect_payload(out):
    try:
        data = json.loads(out)
    except ValueError as exc:
        raise AuthorityError("DOCKER_OUTPUT_INVALID", str(exc))
    if data is None:
        raise AuthorityError("DOCKER_OUTPUT_INVALID", "inspect payload is null")
    if isinstance(data, list):
        if not data:
            raise AuthorityError("DOCKER_OUTPUT_INVALID", "empty inspect list is not explicit absence")
        if not isinstance(data[0], dict):
            raise AuthorityError("DOCKER_OUTPUT_INVALID", "inspect payload item must be an object")
        return data[0]
    if not isinstance(data, dict):
        raise AuthorityError("DOCKER_OUTPUT_INVALID", "inspect payload must be an object")
    return data


def _inspect_or_absent(docker, args, action):
    try:
        rc, out, err = docker.run(*args)
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"{action}: Docker daemon is unreachable: {exc}")
    if rc == 0:
        if not (out or "").strip():
            raise AuthorityError("DOCKER_OUTPUT_INVALID", f"{action}: empty inspect payload")
        return _parse_inspect_payload(out)
    if is_positive_absence(err):
        return None
    blob = f"{err or ''} {out or ''}"
    detail = (err or out or "").strip()
    if is_daemon_error(blob) or _transport_failure(blob):
        raise AuthorityError("DAEMON_UNREACHABLE", f"{action}: Docker daemon is unreachable: {detail}")
    raise AuthorityError("DOCKER_COMMAND_FAILED", f"{action}: {detail}")


def docker_json(docker, *args):
    rc, out, err = docker.run(*args)
    _check_rc(rc, out, err, "docker " + " ".join(str(a) for a in args))
    text = out.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise AuthorityError("DOCKER_OUTPUT_INVALID", str(exc))


def inspect_object(docker, ref):
    """Inspect a container only. Shared-name volumes must never masquerade as containers."""
    return _inspect_or_absent(docker, ("inspect", "--type", "container", ref), f"inspect container {ref}")


def inspect_volume(docker, name):
    return _inspect_or_absent(docker, ("volume", "inspect", name), f"volume inspect {name}")


def inspect_image(docker, ref):
    return _inspect_or_absent(docker, ("image", "inspect", ref), f"image inspect {ref}")


def container_labels(container):
    if not isinstance(container, dict):
        return {}
    config = container.get("Config") or {}
    labels = config.get("Labels") or {}
    return labels if isinstance(labels, dict) else {}


def volume_labels(volume):
    if not isinstance(volume, dict):
        return {}
    labels = volume.get("Labels") or {}
    return labels if isinstance(labels, dict) else {}


def container_running(container):
    state = (container or {}).get("State") or {}
    if isinstance(state, dict):
        return bool(state.get("Running"))
    return False


def container_image_id(container):
    if not isinstance(container, dict):
        return ""
    return str(container.get("Image") or "")


def container_name(container):
    if not isinstance(container, dict):
        return ""
    return str(container.get("Name") or "").lstrip("/")


def auth_names(project):
    return f"{AUTH_NAME_PREFIX}{project}", f"{AUTH_NAME_PREFIX}{project}"


def lock_name(project):
    return f"{LOCK_NAME_PREFIX}{project}"


def expected_labels(project, deployment_id, authority_root):
    return {
        LABEL_DEPLOYMENT_ID: str(deployment_id),
        LABEL_AUTHORITY_ROOT: str(authority_root),
        LABEL_PROJECT: str(project),
        LABEL_SCHEMA: AUTHORITY_SCHEMA_V1,
    }


def labels_match(labels, expected):
    if not isinstance(labels, dict):
        return False
    return all(str(labels.get(key)) == str(value) for key, value in expected.items())


# ---------------------------------------------------------------------------
# Anchor image resolution and lock container
# ---------------------------------------------------------------------------


def process_state(pid):
    """Return (exists, starttime) for a PID using kernel/OS evidence."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False, None
    if pid <= 0:
        return False, None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        pass
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            fields = stat.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()
            return True, fields[19] if len(fields) > 19 else None
        except (OSError, IndexError):
            return True, None
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["TZ"] = "UTC"
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            env=env,
        )
    except OSError:
        # kill(pid, 0) already proved the PID exists. Missing ps is unknown.
        return True, None
    if proc.returncode != 0 or not proc.stdout.strip():
        # kill(pid, 0) already proved the PID exists. Missing ps evidence is unknown.
        return True, None
    return True, proc.stdout.strip()


def process_lost(labels, owner, probe=None):
    """True only when kernel evidence proves the recorded lock owner exited.

    A boot-id change proves exit only after machine identity matches. Hostname
    equality is not machine identity: two clients of one daemon can share it.
    """
    probe = probe or process_state
    recorded_boot = str(labels.get(LABEL_OWNER_BOOT) or "")
    current_boot = str(owner.get("boot_id") or "")
    recorded_machine = str(labels.get(LABEL_OWNER_MACHINE) or "")
    current_machine = str(owner.get("machine_id") or "")
    if recorded_boot and current_boot and recorded_boot != current_boot:
        if recorded_machine and current_machine and recorded_machine == current_machine:
            return True
        return False
    raw_pid = labels.get(LABEL_OWNER_PID) or ""
    try:
        pid = int(raw_pid)
    except ValueError:
        return False
    exists, starttime = probe(pid)
    if not exists:
        return True
    if starttime is None:
        return False
    recorded_start = labels.get(LABEL_OWNER_START) or ""
    if recorded_start and str(starttime) != str(recorded_start):
        return True
    return False


def _read_text(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _run_quiet(argv):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True)
    except OSError:
        return ""
    if proc.returncode != 0:
        return ""
    return (proc.stdout or "").strip()


def _sysctl(name):
    for binary in ("/usr/sbin/sysctl", "/sbin/sysctl", "sysctl"):
        value = _run_quiet([binary, "-n", name])
        if value:
            return value
    return ""


def _darwin_platform_uuid():
    text = _run_quiet(["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
    if not text:
        text = _run_quiet(["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"])
    match = re.search(r'"IOPlatformUUID"\s*=\s*"([^"]+)"', text or "")
    return match.group(1).strip() if match else ""


def host_identity():
    boot_id = _read_text("/proc/sys/kernel/random/boot_id") or _sysctl("kern.bootsessionuuid")
    machine_id = _read_text("/etc/machine-id") or _read_text("/var/lib/dbus/machine-id")
    if not machine_id:
        machine_id = _darwin_platform_uuid() or _sysctl("kern.uuid")
    host_id = _read_text("/etc/hostname") or socket.gethostname()
    return {"host_id": host_id, "boot_id": boot_id, "machine_id": machine_id}


def current_owner(authority_root):
    identity = host_identity()
    if not identity.get("machine_id") and not identity.get("boot_id"):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "cannot establish a stable machine identity")
    exists, starttime = process_state(os.getpid())
    if not exists or starttime is None:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "cannot establish the local lock owner identity")
    identity["pid"] = os.getpid()
    identity["pid_starttime"] = str(starttime)
    identity["authority_root"] = str(authority_root)
    return identity


def lock_owner_is_local(labels, owner):
    """Local only when machine identity or the same boot id is established.

    Matching hostnames with different boot ids are ambiguous and are not local.
    A boot transition may prove exit only after ``process_lost`` sees the same
    machine id.
    """
    recorded_machine = str(labels.get(LABEL_OWNER_MACHINE) or "")
    current_machine = str(owner.get("machine_id") or "")
    if recorded_machine and current_machine:
        return recorded_machine == current_machine
    recorded_boot = str(labels.get(LABEL_OWNER_BOOT) or "")
    current_boot = str(owner.get("boot_id") or "")
    if recorded_boot and current_boot and recorded_boot == current_boot:
        return True
    return False


def supports_posix_shell(docker, image_ref):
    try:
        rc, out, err = docker.run(
            "run", "--rm", "--network", "none", "--entrypoint", "/bin/sh", image_ref, "-c", "command -v sleep >/dev/null 2>&1"
        )
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"anchor image probe failed: {exc}")
    if rc == 0:
        return True
    text = ((err or "") + " " + (out or "")).lower()
    if is_daemon_error(err) or is_daemon_error(out):
        raise AuthorityError("DAEMON_UNREACHABLE", f"anchor image probe failed: {(err or out).strip()}")
    # Exit 1 is a negative `command -v sleep`; 126/127 mean the shell or binary is missing.
    if rc in (1, 126, 127) or "no such file" in text or "executable file not found" in text or "not found" in text:
        return False
    raise AuthorityError("DAEMON_UNREACHABLE", f"anchor image probe failed: {(err or out).strip()}")


def resolve_anchor_image(project, docker, *, explicit=None, deploy_images=None, allow_pull=True):
    """Ordered anchor image resolution: explicit, mega2-auth-*, nginx, redis, postgres, mega2."""
    images = dict(DEFAULT_DEPLOY_IMAGES)
    if deploy_images:
        images.update(deploy_images)
    if explicit:
        if inspect_image(docker, explicit) is None:
            if not allow_pull:
                raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", f"anchor image {explicit} is not present locally")
            rc, out, err = docker.run("image", "pull", explicit)
            _check_rc(rc, out, err, f"image pull {explicit}")
        if not supports_posix_shell(docker, explicit):
            raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", f"anchor image {explicit} lacks /bin/sh and sleep")
        return explicit
    auth_ctr = inspect_object(docker, f"{AUTH_NAME_PREFIX}{project}")
    if auth_ctr is not None:
        image_id = container_image_id(auth_ctr)
        if image_id and supports_posix_shell(docker, image_id):
            return image_id
    unsupported = []
    local_candidates = []
    for role in ANCHOR_ROLE_ORDER:
        ref = images.get(role)
        if not ref:
            continue
        if inspect_image(docker, ref) is None:
            continue
        local_candidates.append(ref)
        if supports_posix_shell(docker, ref):
            return ref
        unsupported.append(ref)
    # A pull is only the initial-deploy case with no local candidate at all.
    # Wipe, resume, and a present-but-unsupported local image never pull.
    if allow_pull and not local_candidates:
        target = images.get("mega2")
        if target:
            if inspect_image(docker, target) is None:
                rc, out, err = docker.run("image", "pull", target)
                _check_rc(rc, out, err, f"image pull {target}")
            if supports_posix_shell(docker, target):
                return target
            unsupported.append(target)
    raise AuthorityError(
        "ANCHOR_IMAGE_UNSUPPORTED",
        "no deployment image supports POSIX /bin/sh and sleep" + (f": {', '.join(unsupported)}" if unsupported else ""),
    )


def lock_run_argv(name, token, anchor_image, owner):
    return [
        "run",
        "-d",
        "--name",
        name,
        "--restart=always",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "16m",
        "--pids-limit",
        "8",
        "--label",
        f"{LABEL_LOCK_TOKEN}={token}",
        "--label",
        f"{LABEL_OWNER_HOST}={owner['host_id']}",
        "--label",
        f"{LABEL_OWNER_MACHINE}={owner.get('machine_id') or ''}",
        "--label",
        f"{LABEL_OWNER_BOOT}={owner['boot_id']}",
        "--label",
        f"{LABEL_OWNER_PID}={owner['pid']}",
        "--label",
        f"{LABEL_OWNER_START}={owner['pid_starttime']}",
        "--label",
        f"{LABEL_LOCK_ROOT}={owner['authority_root']}",
        "--entrypoint",
        "/bin/sh",
        anchor_image,
        "-c",
        LOCK_LOOP,
    ]


class LockHandle:
    def __init__(self, name, cid, token, project, authority_root):
        self.name = name
        self.cid = cid
        self.token = token
        self.project = project
        self.authority_root = str(authority_root)


def _verify_lock_container(docker, cid, token, expected_name=None):
    container = inspect_object(docker, cid)
    if container is None:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container disappeared before verification")
    if container.get("Id") != cid:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container id does not match docker run output")
    labels = container_labels(container)
    if labels.get(LABEL_LOCK_TOKEN) != token:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container lock_token label mismatch")
    if expected_name and container_name(container) != expected_name:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container name mismatch")
    if not container_running(container):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container is not running")
    restart = (container.get("HostConfig") or {}).get("RestartPolicy") or {}
    if isinstance(restart, dict):
        restart_name = restart.get("Name")
    else:
        restart_name = None
    if restart_name != "always":
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container restart policy is not always")
    return container


def acquire_lock(project, authority_root, docker, anchor_image, owner, *, token=None, attempts=2, probe=None):
    """Acquire the runtime sandbox lock container mega2-lock-<project>."""
    token = token or secrets.token_hex(32)
    if not LOCK_TOKEN_RE.match(token):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock token must be 64 lowercase hex characters")
    owner = dict(owner)
    owner["authority_root"] = str(authority_root)
    name = lock_name(project)
    last_error = None
    for _ in range(max(1, attempts)):
        existing = inspect_object(docker, name)
        if existing is not None:
            labels = container_labels(existing)
            if not labels.get(LABEL_OWNER_HOST) or not labels.get(LABEL_OWNER_BOOT) or not labels.get(LABEL_OWNER_PID):
                raise AuthorityError("LOCK_HELD", f"lock {name} is missing owner identity labels")
            if not lock_owner_is_local(labels, owner):
                raise AuthorityError(
                    "LOCK_REMOTE",
                    f"lock {name} is owned by another host; release it only after verifying the owner exited",
                )
            if not process_lost(labels, owner, probe):
                raise AuthorityError("LOCK_HELD", f"lock {name} is held by a live or stopped local process")
            old_id = str(existing.get("Id") or "")
            if not CONTAINER_ID_RE.match(old_id):
                raise AuthorityError("LOCK_IDENTITY_MISMATCH", "existing lock container id is not a 64-hex id")
            rc, out, err = docker.run("rm", "-f", old_id)
            _check_rc(rc, out, err, f"remove stale lock {old_id}")
        rc, out, err = docker.run(*lock_run_argv(name, token, anchor_image, owner))
        if rc != 0:
            last_error = (err or out).strip()
            lowered = last_error.lower()
            if "already in use" in lowered or "is already in use by container" in lowered:
                continue
            if is_daemon_error(last_error) or _transport_failure(last_error):
                raise AuthorityError("DAEMON_UNREACHABLE", f"lock create failed: {last_error}")
            raise AuthorityError("DOCKER_COMMAND_FAILED", f"lock create failed: {last_error}")
        cid = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not CONTAINER_ID_RE.match(cid):
            raise AuthorityError("LOCK_IDENTITY_MISMATCH", "docker run did not return a 64-hex container id")
        _verify_lock_container(docker, cid, token, expected_name=name)
        return LockHandle(name, cid, token, project, authority_root)
    raise AuthorityError("LOCK_CREATE_FAILED", f"could not create lock container {name}: {last_error or 'unknown error'}")


def release_lock(handle, docker):
    """Release the lock container by exact 64-hex id after the full identity check.

    Name, running state and restart policy are part of that check. A mismatch
    keeps the container.
    """
    if not CONTAINER_ID_RE.match(handle.cid or ""):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "refusing to release a non 64-hex lock id")
    _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
    rc, out, err = docker.run("rm", "-f", handle.cid)
    _check_rc(rc, out, err, f"release lock {handle.cid}")
    return True


# ---------------------------------------------------------------------------
# Claim intent, dual anchors and the claim state machine
# ---------------------------------------------------------------------------


def read_claim_intent(authority_root):
    path = claim_intent_path(authority_root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"unreadable claim intent: {exc}")
    if not isinstance(data, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "claim intent must be an object")
    return data


def write_claim_intent(authority_root, intent, *, fsync_parent=fsync_dir):
    payload = (json.dumps(intent, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    path = claim_intent_path(authority_root)
    try:
        _durable_write(path, payload, mode=0o600, fsync_parent=fsync_parent)
    except OSError as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"cannot write claim intent: {exc}")
    return path


def remove_claim_intent(authority_root, *, fsync_parent=fsync_dir):
    path = claim_intent_path(authority_root)
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    try:
        fsync_parent(path.parent)
    except OSError as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"cannot sync intent removal: {exc}")
    return True


def read_scope(authority_root):
    path = scope_path(authority_root)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"unreadable scope marker: {exc}")
    if not isinstance(data, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker must be an object")
    return data


def _same_path(left, right):
    """Compare physical paths. Symlinks compare equal to the DL-06 writer."""
    try:
        return os.path.realpath(os.path.expanduser(str(left))) == os.path.realpath(os.path.expanduser(str(right)))
    except OSError:
        return False


def _identity_pair(record):
    if not isinstance(record, dict):
        return None, None
    dev = record.get("dev", record.get("st_dev"))
    ino = record.get("ino", record.get("st_ino"))
    if dev is None or ino is None or dev == "" or ino == "":
        return None, None
    return str(dev), str(ino)


def _live_identity(realpath):
    try:
        st = os.stat(realpath)
    except OSError as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"bind path is not present on disk: {realpath}: {exc}")
    return str(st.st_dev), str(st.st_ino)


def verify_schema0_scope(authority_root, project, scope=None):
    """Validate the DL-06 schema=0 scope file and every bind owner marker."""
    scope = scope if scope is not None else read_scope(authority_root)
    if scope is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "missing .mega2-scope.json")
    if "authority_schema" not in scope or scope.get("authority_schema") != 0:
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker is not authority_schema 0")
    if scope.get("project") != project:
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker project mismatch")
    if "authority_root" not in scope or not _same_path(scope.get("authority_root"), authority_root):
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker authority_root mismatch")
    if "binds" not in scope or not isinstance(scope.get("binds"), list):
        raise AuthorityError("AUTHORITY_CONFLICT", "schema-0 scope is missing binds")
    retained = scope.get("retained_binds", [])
    if not isinstance(retained, list):
        raise AuthorityError("AUTHORITY_CONFLICT", "scope binds must be a list")
    binds = list(scope["binds"])
    if not binds and not retained:
        raise AuthorityError("AUTHORITY_CONFLICT", "schema-0 scope has no binds")
    binds.extend(retained)
    import hashlib

    for entry in binds:
        if not isinstance(entry, dict):
            raise AuthorityError("AUTHORITY_CONFLICT", "scope bind entry must be an object")
        role = str(entry.get("role") or "")
        real = str(entry.get("realpath") or "")
        if not role or not real:
            raise AuthorityError("AUTHORITY_CONFLICT", "scope bind entry is incomplete")
        entry_dev, entry_ino = _identity_pair(entry)
        if entry_dev is None:
            raise AuthorityError("AUTHORITY_CONFLICT", "scope bind entry is missing dev/ino")
        live_dev, live_ino = _live_identity(real)
        if entry_dev != live_dev or entry_ino != live_ino:
            raise AuthorityError("AUTHORITY_CONFLICT", f"scope bind identity does not match live disk at {real}")
        digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:12]
        bind_parent = Path(real).parent
        marker = bind_parent / f".mega2-owner-{role}-{digest}.json"
        if not marker.is_file():
            # DL-06 records the bind only in .mega2-scope.json when the parent
            # directory cannot hold a sibling owner marker.
            parent_writable = False
            try:
                parent_writable = bind_parent.is_dir() and os.access(str(bind_parent), os.W_OK | os.X_OK)
            except OSError:
                parent_writable = False
            if parent_writable:
                raise AuthorityError("AUTHORITY_CONFLICT", f"missing bind owner marker {marker}")
            continue
        try:
            owner = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise AuthorityError("AUTHORITY_CONFLICT", f"unreadable bind owner marker {marker}: {exc}")
        if not isinstance(owner, dict):
            raise AuthorityError("AUTHORITY_CONFLICT", f"bind owner marker must be an object at {marker}")
        if owner.get("project") != project or owner.get("role") != role:
            raise AuthorityError("AUTHORITY_CONFLICT", f"bind owner marker conflict at {marker}")
        if str(owner.get("realpath")) != real:
            raise AuthorityError("AUTHORITY_CONFLICT", f"bind owner marker realpath conflict at {marker}")
        owner_root = owner.get("authority_root")
        if not owner_root or not _same_path(owner_root, authority_root):
            raise AuthorityError("AUTHORITY_CONFLICT", f"bind owner marker authority_root conflict at {marker}")
        owner_dev, owner_ino = _identity_pair(owner)
        if owner_dev is None or owner_dev != live_dev or owner_ino != live_ino:
            raise AuthorityError("AUTHORITY_CONFLICT", f"bind owner marker inode conflict at {marker}")
    return scope


def volume_create_argv(project, deployment_id, authority_root):
    return [
        "volume",
        "create",
        "--name",
        f"{AUTH_NAME_PREFIX}{project}",
        "--label",
        f"{LABEL_DEPLOYMENT_ID}={deployment_id}",
        "--label",
        f"{LABEL_AUTHORITY_ROOT}={authority_root}",
        "--label",
        f"{LABEL_PROJECT}={project}",
        "--label",
        f"{LABEL_SCHEMA}={AUTHORITY_SCHEMA_V1}",
    ]


def auth_mount_spec(project, deployment_id, authority_root):
    if "," in str(authority_root) or "," in str(project) or "," in str(deployment_id):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority mount fields must not contain commas")
    volume = f"{AUTH_NAME_PREFIX}{project}"
    labels = (
        f"volume-label={LABEL_DEPLOYMENT_ID}={deployment_id},"
        f"volume-label={LABEL_AUTHORITY_ROOT}={authority_root},"
        f"volume-label={LABEL_PROJECT}={project},"
        f"volume-label={LABEL_SCHEMA}={AUTHORITY_SCHEMA_V1}"
    )
    return (
        f"type=volume,source={volume},target=/var/run/mega2-authority-pin,"
        f"readonly,volume-nocopy=true,{labels}"
    )


def auth_run_argv(project, deployment_id, authority_root, anchor_image):
    return [
        "run",
        "-d",
        "--name",
        f"{AUTH_NAME_PREFIX}{project}",
        "--restart=always",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "16m",
        "--pids-limit",
        "8",
        "--mount",
        auth_mount_spec(project, deployment_id, authority_root),
        "--label",
        f"{LABEL_DEPLOYMENT_ID}={deployment_id}",
        "--label",
        f"{LABEL_AUTHORITY_ROOT}={authority_root}",
        "--label",
        f"{LABEL_PROJECT}={project}",
        "--label",
        f"{LABEL_SCHEMA}={AUTHORITY_SCHEMA_V1}",
        "--entrypoint",
        "/bin/sh",
        anchor_image,
        "-c",
        LOCK_LOOP,
    ]


def _create_auth_volume(docker, project, deployment_id, authority_root):
    rc, out, err = docker.run(*volume_create_argv(project, deployment_id, authority_root))
    _check_rc(rc, out, err, "create authority volume")
    volume = inspect_volume(docker, f"{AUTH_NAME_PREFIX}{project}")
    if volume is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority volume missing after create")
    expected = expected_labels(project, deployment_id, authority_root)
    if not labels_match(volume_labels(volume), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority volume labels do not match the claim")
    return volume


def _create_auth_container(docker, project, deployment_id, authority_root, anchor_image):
    if not anchor_image:
        raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", "an anchor image is required to create mega2-auth")
    rc, out, err = docker.run(*auth_run_argv(project, deployment_id, authority_root, anchor_image))
    _check_rc(rc, out, err, "create authority container")
    cid = out.strip().splitlines()[-1].strip() if out.strip() else ""
    if not CONTAINER_ID_RE.match(cid):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container create returned no 64-hex id")
    container = inspect_object(docker, cid)
    if container is None or container.get("Id") != cid:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container disappeared after create")
    expected = expected_labels(project, deployment_id, authority_root)
    if not labels_match(container_labels(container), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container labels do not match the claim")
    if not container_running(container):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container is not running")
    return container


def _auth_container_conforms(container, *, project, deployment_id, authority_root, require_running=False):
    expected = expected_labels(project, deployment_id, authority_root)
    cid = str((container or {}).get("Id") or "")
    if not CONTAINER_ID_RE.match(cid):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container id is not a 64-hex id")
    if container_name(container) != f"{AUTH_NAME_PREFIX}{project}":
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container name does not match the claim")
    if not labels_match(container_labels(container), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container labels do not match the claim")
    restart = (container.get("HostConfig") or {}).get("RestartPolicy") or {}
    restart_name = restart.get("Name") if isinstance(restart, dict) else None
    if restart_name != "always":
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container restart policy is not always")
    mounts = container.get("Mounts") or []
    mounted = any(
        isinstance(item, dict)
        and item.get("Type") == "volume"
        and item.get("Name") == f"{AUTH_NAME_PREFIX}{project}"
        and item.get("Destination") == PIN_MOUNT_TARGET
        and bool(item.get("RW") is False)
        for item in mounts
    )
    if not mounted:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container does not mount its labelled volume read-only")
    if require_running and not container_running(container):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container is not running")
    return cid


def _start_auth_container(docker, container, *, project, deployment_id, authority_root):
    cid = _auth_container_conforms(
        container, project=project, deployment_id=deployment_id, authority_root=authority_root
    )
    observed = inspect_object(docker, cid)
    if observed is None or observed.get("Id") != cid:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container id changed before start")
    _auth_container_conforms(
        observed, project=project, deployment_id=deployment_id, authority_root=authority_root
    )
    rc, out, err = docker.run("start", cid)
    _check_rc(rc, out, err, "start authority container")
    refreshed = inspect_object(docker, cid)
    if refreshed is None or refreshed.get("Id") != cid or not container_running(refreshed):
        rc, out, err = docker.run("rm", "-f", cid)
        _check_rc(rc, out, err, "recreate stopped authority container")
        return None
    _auth_container_conforms(
        refreshed,
        project=project,
        deployment_id=deployment_id,
        authority_root=authority_root,
        require_running=True,
    )
    return refreshed


def _observe_anchors(docker, project, deployment_id, authority_root):
    ctr_name, vol_name = auth_names(project)
    auth_ctr = inspect_object(docker, ctr_name)
    auth_vol = inspect_volume(docker, vol_name)
    expected = expected_labels(project, deployment_id, authority_root)
    return auth_ctr, auth_vol, expected


def detect_claim_phase(intent, docker, project, deployment_id, authority_root):
    """Classify Prefix 0a..0e / Prefix 1 for an in-flight claim intent."""
    auth_ctr, auth_vol, expected = _observe_anchors(docker, project, deployment_id, authority_root)
    if auth_vol is not None:
        vlabels = volume_labels(auth_vol)
        if not vlabels.get(LABEL_SCHEMA):
            raise AuthorityError(
                "AUTHORITY_CONFLICT",
                "unlabelled mega2-auth volume present during claiming; keep it intact",
            )
    if auth_vol is None and auth_ctr is None:
        return "0a"
    if auth_vol is not None and not labels_match(volume_labels(auth_vol), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority volume labels conflict with the claim intent")
    if auth_ctr is None:
        if auth_vol is not None:
            return "0b"
        return "0a"
    if not labels_match(container_labels(auth_ctr), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container labels conflict with the claim intent")
    if auth_vol is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container exists without its labelled volume")
    if container_running(auth_ctr):
        return "1"
    return "0c"


def verify_anchors(docker, project, deployment_id, authority_root):
    auth_ctr, auth_vol, expected = _observe_anchors(docker, project, deployment_id, authority_root)
    if auth_vol is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority volume is missing")
    if not labels_match(volume_labels(auth_vol), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority volume labels do not match the manifest")
    if auth_ctr is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container mega2-auth is missing")
    cid = str(auth_ctr.get("Id") or "")
    if not CONTAINER_ID_RE.match(cid):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container id is not a 64-hex id")
    if not labels_match(container_labels(auth_ctr), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container labels do not match the manifest")
    if not container_running(auth_ctr):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container is not running")
    restart = (auth_ctr.get("HostConfig") or {}).get("RestartPolicy") or {}
    restart_name = restart.get("Name") if isinstance(restart, dict) else None
    if restart_name != "always":
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container restart policy is not always")
    mounts = auth_ctr.get("Mounts") or []
    mounted = any(
        isinstance(m, dict)
        and m.get("Type") == "volume"
        and m.get("Name") == f"{AUTH_NAME_PREFIX}{project}"
        and m.get("Destination") == PIN_MOUNT_TARGET
        and bool(m.get("RW") is False)
        for m in mounts
    )
    if not mounted:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container does not mount its labelled volume read-only")
    return {"container": auth_ctr, "volume": auth_vol}


# ---------------------------------------------------------------------------
# Read-only authority inspection
# ---------------------------------------------------------------------------


def _op_state_allowed(manifest, op, supplied_revoke_commit=None):
    spec = OP_MATRIX.get(op)
    if spec is None:
        raise AuthorityError("UNKNOWN_OPERATION", f"unknown operation {op!r}")
    if "challenge_state" not in manifest or "active_grant" not in manifest:
        return False, "MANIFEST_CORRUPT"
    state = manifest.get("challenge_state")
    grant = manifest.get("active_grant")
    if op == "migrate_import_cutover" and state == "REVOKED":
        return False, "TARGET_REVOKED"
    if op == "migrate_unfreeze_revoke":
        if state == "migrated-out" and grant is not None:
            return True, None
        if state == "revoke_unfreezing" and grant is not None:
            consumed = None
            if isinstance(grant, dict):
                consumed = grant.get("consumed_revoke_commit")
            if supplied_revoke_commit is not None and consumed == supplied_revoke_commit:
                return True, None
        return False, "AUTHORITY_STATE_BLOCKED"
    if state not in spec["states"]:
        return False, "AUTHORITY_STATE_BLOCKED"
    requirement = spec["grant"]
    if requirement == "none" and grant is not None:
        return False, "AUTHORITY_STATE_BLOCKED"
    if requirement == "required" and grant is None:
        return False, "AUTHORITY_STATE_BLOCKED"
    return True, None


def _deny(info, code, message=""):
    info["allowed"] = False
    info["error"] = {"code": code, "message": message or code}
    return info


def _normalize_manifest_arg(manifest, authority_root):
    if isinstance(manifest, dict):
        return manifest, Path(authority_root) if authority_root else Path(str(manifest.get("authority_root", ".")))
    if manifest is None:
        root = Path(authority_root)
        return load_manifest(manifest_path(root)), root
    path = Path(manifest)
    return load_manifest(path), Path(authority_root) if authority_root else path.parent


def _compose_declared_project(path):
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        name = doc.get("name") if isinstance(doc, dict) else None
        return name if isinstance(name, str) and name else None
    for line in text.splitlines():
        if not line or line[0].isspace() or line.lstrip().startswith("#"):
            continue
        clean = line.split("#", 1)[0].strip()
        if clean.startswith("name:"):
            raw = clean.split(":", 1)[1].strip().strip("\"'" )
            return raw or None
        break
    return None


def _on_disk_legacy_ownership(authority_root, project):
    """Positive on-disk deployment evidence for this project, not a bare label."""
    root = Path(authority_root)
    compose = root / "deploy-local.compose.yml"
    declared = _compose_declared_project(compose) if compose.is_file() else None
    if declared is not None and declared != project:
        return False
    names = (
        "deploy-local.compose.yml",
        "gateway.json",
        "postgres.env",
        "generation.json",
        ".generation.json",
        "postgres-password",
        "rustfs-access",
        "rustfs-secret",
        "admin-token",
        "auth-secret",
        "collab-token",
        "mail-token",
        "push-token",
    )
    if any((root / name).exists() for name in names):
        return True
    try:
        return any(path.is_file() and path.suffix == ".env" for path in root.iterdir())
    except OSError:
        return False


def _blocking_disk_artifact(authority_root):
    root = Path(authority_root)
    return (root / "deploy-state.json").exists()


def _project_compose_records(docker, project):
    """Read-only compose containers and volumes for one project."""
    if docker is None:
        raise AuthorityError("DAEMON_UNREACHABLE", "legacy probe failed: docker is required")
    try:
        rc, out, err = docker.run(
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.ID}}",
        )
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"legacy probe failed: {exc}")
    if rc != 0:
        raise AuthorityError("DAEMON_UNREACHABLE", f"legacy probe failed: {(err or out).strip()}")
    records = []
    for cid in [line.strip() for line in (out or "").splitlines() if line.strip()]:
        container = inspect_object(docker, cid)
        if container is None:
            continue
        records.append({
            "kind": "container",
            "running": container_running(container),
            "labels": container_labels(container),
        })
    try:
        rc, out, err = docker.run(
            "volume",
            "ls",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            "{{.Name}}",
        )
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"legacy volume probe failed: {exc}")
    if rc != 0:
        blob = f"{err or ''} {out or ''}"
        if is_daemon_error(blob) or _transport_failure(blob):
            raise AuthorityError("DAEMON_UNREACHABLE", f"legacy volume probe failed: {(err or out).strip()}")
        if not is_positive_absence(err):
            raise AuthorityError("DOCKER_COMMAND_FAILED", f"legacy volume probe failed: {(err or out).strip()}")
        out = ""
    for name in [line.strip() for line in (out or "").splitlines() if line.strip()]:
        volume = inspect_volume(docker, name)
        if volume is None:
            continue
        records.append({"kind": "volume", "running": False, "labels": volume_labels(volume)})
    return records


def _record_is_foreign(record, authority_root):
    labels = record.get("labels") or {}
    anchored = labels.get(LABEL_AUTHORITY_ROOT) or labels.get("com.mega2.authority_root")
    if not anchored:
        return False
    return not _same_path(anchored, authority_root)


def _dl33_live_probe(docker, project, authority_root, probe=None):
    """DL-33 read-only liveness check for a running legacy or schema-0 stack.

    Stopped stacks cannot answer a database auth probe. Callers skip this
    function when nothing is running. A running stack is admitted only when
    ``probe`` returns true. The default probe fails closed: credential-bearing
    ``secrets_mgr.live_probe`` needs the caller's secret values and must be
    supplied by that caller.
    """
    if probe is None:
        return False
    try:
        return bool(probe(docker=docker, project=project, authority_root=str(authority_root)))
    except Exception as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"DL-33 live probe failed: {exc}") from exc


def _assert_business_ownership(docker, project, authority_root):
    """Fail closed when a project business object carries a foreign authority root."""
    if docker is None:
        return
    records = _project_compose_records(docker, project)
    if any(_record_is_foreign(record, authority_root) for record in records):
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "compose object authority_root does not match this deployment",
        )
    return records


def wipe_target_visible(project, authority_root, docker):
    """Read-only: a wipe may proceed only with real deployment evidence.

    A compose project label, including a stopped unrelated service, is not
    evidence. Foreign authority anchors fail closed, including on a v1
    manifest. An empty project returns False so the caller can refuse before
    any adoption.
    """
    root = Path(authority_root)
    if docker is not None:
        _assert_business_ownership(docker, project, root)
    if manifest_path(root).is_file() or scope_path(root).is_file() or claim_intent_path(root).is_file():
        return True
    if _on_disk_legacy_ownership(root, project):
        return True
    if docker is None:
        return False
    records = _project_compose_records(docker, project)
    if records:
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "compose project label is not sufficient deployment evidence",
        )
    return False


def classify_legacy_adoption(authority_root, project, docker, *, live_probe=None):
    """Return adopt, blocked, or absent. Never treat a project label alone as adoption."""
    records = _project_compose_records(docker, project)
    if any(_record_is_foreign(record, authority_root) for record in records):
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "compose object authority_root does not match this deployment",
        )
    disk = _on_disk_legacy_ownership(authority_root, project)
    running = any(record.get("running") for record in records)
    compose_present = bool(records)
    if compose_present and not disk:
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "compose project label is not sufficient deployment evidence",
        )
    if disk and running and not _dl33_live_probe(docker, project, authority_root, live_probe):
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "DL-33 live probe did not verify the running deployment",
        )
    if disk:
        return "adopt"
    if _blocking_disk_artifact(authority_root):
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "legacy deployment artifacts exist without live ownership evidence",
        )
    return "absent"


def inspect_local_write_authority(
    manifest,
    op,
    read_only=True,
    *,
    docker=None,
    authority_root=None,
    project=None,
    supplied_revoke_commit=None,
    environ=None,
    deploy_dir=None,
    live_probe=None,
):
    """Pure read-only, operation-indexed authority inspection.

    Returns a dict with ``state`` (v1_ready, adopt_legacy, adopt_schema0,
    resume_claim_intent), ``allowed`` and ``error``. It never writes files or
    mutates Docker objects.
    """
    if read_only is not True:
        raise AuthorityError(
            "READ_ONLY_REQUIRED", "inspect_local_write_authority is read-only; pass read_only=True"
        )
    if op not in OP_MATRIX:
        raise AuthorityError("UNKNOWN_OPERATION", f"unknown operation {op!r}")
    try:
        doc, root = _normalize_manifest_arg(manifest, authority_root)
    except AuthorityError as exc:
        info = {
            "op": op,
            "read_only": True,
            "state": None,
            "allowed": False,
            "authority_root": str(authority_root or ""),
            "project": project or "",
            "error": None,
        }
        return _deny(info, exc.code, exc.message)
    project = project or (doc or {}).get("project") or ""
    info = {
        "op": op,
        "read_only": True,
        "state": None,
        "allowed": False,
        "authority_root": str(root),
        "project": project,
        "error": None,
    }
    if not project:
        return _deny(info, "AUTHORITY_CONFLICT", "project is required for authority inspection")
    if op not in READ_ONLY_OPS and manifest_sync_pending(manifest_path(root)):
        return _deny(
            info,
            "MANIFEST_DIR_SYNC_REQUIRED",
            "parent directory sync failed after os.replace; reconcile with sync_manifest_durable first",
        )
    if op not in READ_ONLY_OPS and docker is None:
        return _deny(info, "DAEMON_UNREACHABLE", "write operations require Docker evidence")
    if doc is not None:
        try:
            validate_manifest(doc)
        except AuthorityError as exc:
            return _deny(info, exc.code, exc.message)
        if doc.get("project") != project:
            return _deny(info, "AUTHORITY_CONFLICT", "manifest project mismatch")
        if not _same_path(doc.get("authority_root"), root):
            return _deny(info, "AUTHORITY_CONFLICT", "manifest authority_root mismatch")
        info["deployment_id"] = doc.get("deployment_id")
        if op == "authority_repair":
            info["state"] = "v1_ready"
            info["allowed"] = True
            info["manifest"] = doc
            info["repair"] = True
            return info
        if docker is not None and op not in READ_ONLY_OPS and op != "authority_unlock":
            try:
                verify_anchors(docker, project, doc["deployment_id"], doc["authority_root"])
                _assert_business_ownership(docker, project, root)
                if op != "authority_repair":
                    verify_local_authority_record(
                        doc["deployment_id"],
                        project,
                        doc["authority_root"],
                        environ=environ,
                        deploy_dir=deploy_dir,
                    )
            except AuthorityError as exc:
                return _deny(info, exc.code, exc.message)
        allowed, code = _op_state_allowed(doc, op, supplied_revoke_commit)
        info["state"] = "v1_ready"
        info["manifest"] = doc
        if not allowed:
            return _deny(info, code, "operation is blocked by the current challenge state")
        info["allowed"] = True
        return info
    intent = read_claim_intent(root)
    if intent is not None:
        if not _same_path(intent.get("authority_root"), root):
            return _deny(info, "AUTHORITY_CONFLICT", "claim intent authority_root mismatch")
        if intent.get("project") != project:
            return _deny(info, "AUTHORITY_CONFLICT", "claim intent project mismatch")
        deployment_id = intent.get("deployment_id")
        if not isinstance(deployment_id, str) or not deployment_id:
            return _deny(info, "AUTHORITY_CONFLICT", "claim intent has no deployment_id")
        info["deployment_id"] = deployment_id
        if intent.get("phase") != "claiming":
            return _deny(info, "AUTHORITY_CONFLICT", "claim intent phase is not claiming")
        if docker is None:
            return _deny(info, "DAEMON_UNREACHABLE", "claim resume requires Docker evidence")
        try:
            phase = detect_claim_phase(intent, docker, project, deployment_id, str(root))
            scope = read_scope(root)
            if scope is not None:
                verify_schema0_scope(root, project, scope)
            records = _project_compose_records(docker, project)
            if any(_record_is_foreign(record, root) for record in records):
                raise AuthorityError(
                    "AUTHORITY_CONFLICT",
                    "compose object authority_root does not match this deployment",
                )
            if any(record.get("running") for record in records) and not _dl33_live_probe(
                docker, project, root, live_probe
            ):
                raise AuthorityError(
                    "AUTHORITY_CONFLICT",
                    "DL-33 live probe did not verify the running deployment",
                )
            _require_matching_local_record(
                deployment_id,
                project,
                root,
                environ=environ,
                deploy_dir=deploy_dir,
                resume=True,
            )
        except AuthorityError as exc:
            return _deny(info, exc.code, exc.message)
        info["state"] = "resume_claim_intent"
        info["phase"] = phase
        info["allowed"] = True
        return info
    if docker is not None:
        ctr_name, vol_name = auth_names(project)
        try:
            auth_ctr = inspect_object(docker, ctr_name)
            auth_vol = inspect_volume(docker, vol_name)
        except AuthorityError as exc:
            return _deny(info, exc.code, exc.message)
        if auth_ctr is not None or auth_vol is not None:
            return _deny(
                info,
                "AUTHORITY_CONFLICT",
                "authority anchors exist without deployment-manifest.json or a claim intent",
            )
    scope = read_scope(root)
    if scope is not None:
        if scope.get("authority_schema") != 0:
            return _deny(info, "AUTHORITY_CONFLICT", "unexpected authority_schema in scope marker")
        try:
            verify_schema0_scope(root, project, scope)
            if docker is not None:
                records = _project_compose_records(docker, project)
                if any(_record_is_foreign(record, root) for record in records):
                    raise AuthorityError(
                        "AUTHORITY_CONFLICT",
                        "compose object authority_root does not match this deployment",
                    )
                if any(record.get("running") for record in records) and not _dl33_live_probe(
                    docker, project, root, live_probe
                ):
                    raise AuthorityError(
                        "AUTHORITY_CONFLICT",
                        "DL-33 live probe did not verify the running deployment",
                    )
            _require_matching_local_record(
                None,
                project,
                root,
                environ=environ,
                deploy_dir=deploy_dir,
                resume=False,
            )
        except AuthorityError as exc:
            return _deny(info, exc.code, exc.message)
        info["state"] = "adopt_schema0"
        info["deployment_id"] = new_deployment_id()
        info["allowed"] = True
        return info
    try:
        legacy = classify_legacy_adoption(root, project, docker, live_probe=live_probe) if docker is not None else "absent"
        if legacy == "adopt":
            _require_matching_local_record(
                None,
                project,
                root,
                environ=environ,
                deploy_dir=deploy_dir,
                resume=False,
            )
    except AuthorityError as exc:
        return _deny(info, exc.code, exc.message)
    if legacy == "adopt":
        info["state"] = "adopt_legacy"
        info["deployment_id"] = new_deployment_id()
        info["allowed"] = True
        return info
    try:
        _require_matching_local_record(
            None,
            project,
            root,
            environ=environ,
            deploy_dir=deploy_dir,
            resume=False,
        )
    except AuthorityError as exc:
        return _deny(info, exc.code, exc.message)
    info["state"] = "first_claim"
    info["deployment_id"] = new_deployment_id()
    if op == "wipe":
        return _deny(
            info,
            "WIPE_PROJECT_NOT_FOUND",
            "No managed Compose resources were found for the specified project.",
        )
    info["allowed"] = True
    return info


def commit_local_write_authority_adoption(
    authority_info,
    docker,
    *,
    anchor_image=None,
    deploy_images=None,
    fsync_parent=fsync_dir,
    now=None,
    environ=None,
    deploy_dir=None,
    ownership_guard=None,
):
    """Complete the claim state machine after every read-only precheck passed."""
    if not isinstance(authority_info, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority info must be a dict")
    if not authority_info.get("allowed", False):
        err = authority_info.get("error") or {}
        raise AuthorityError(err.get("code") or "AUTHORITY_CONFLICT", err.get("message") or "authority not allowed")
    if docker is None:
        raise AuthorityError("DAEMON_UNREACHABLE", "adoption requires Docker evidence")
    root = Path(authority_info["authority_root"])
    project = authority_info["project"]
    state = authority_info.get("state")
    if state == "v1_ready":
        manifest = authority_info.get("manifest") or load_manifest(manifest_path(root))
        if manifest is None:
            raise AuthorityError("AUTHORITY_CONFLICT", "v1_ready requires a manifest")
        if ownership_guard is not None:
            ownership_guard()
        verify_anchors(docker, project, manifest["deployment_id"], manifest["authority_root"])
        _assert_business_ownership(docker, project, root)
        verify_local_authority_record(
            manifest["deployment_id"], project, str(root), environ=environ, deploy_dir=deploy_dir
        )
        verify_pin_volume(docker, project, manifest["deployment_id"], str(root))
        intent = read_claim_intent(root)
        if intent is not None:
            if intent.get("deployment_id") != manifest.get("deployment_id"):
                raise AuthorityError("AUTHORITY_CONFLICT", "residual claim intent deployment_id mismatch")
            remove_claim_intent(root, fsync_parent=fsync_parent)
        write_authority_compose_override(root, project, fsync_parent=fsync_parent)
        return {"state": "v1_ready", "manifest": manifest}
    deployment_id = authority_info.get("deployment_id")
    if not deployment_id:
        deployment_id = new_deployment_id()
    existing_manifest = load_manifest(manifest_path(root))
    if existing_manifest is not None:
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest already exists; adoption is not permitted")
    resume = state == "resume_claim_intent" or read_claim_intent(root) is not None
    _require_matching_local_record(
        deployment_id if resume else None,
        project,
        root,
        environ=environ,
        deploy_dir=deploy_dir,
        resume=resume,
    )
    intent = read_claim_intent(root)
    if intent is None:
        phase = authority_info.get("phase") or "0a"
        if phase not in ("0a", "adopt_legacy", "adopt_schema0", "first_claim") and state not in (
            "adopt_legacy",
            "adopt_schema0",
            "first_claim",
        ):
            raise AuthorityError("AUTHORITY_CONFLICT", "missing claim intent for a resumable phase")
        intent = {
            "phase": "claiming",
            "deployment_id": deployment_id,
            "authority_root": str(root),
            "project": project,
            "created_at": utc_now(now),
        }
        write_claim_intent(root, intent, fsync_parent=fsync_parent)
    else:
        if intent.get("phase") != "claiming":
            raise AuthorityError("AUTHORITY_CONFLICT", "claim intent phase is not claiming")
        if intent.get("deployment_id") != deployment_id:
            raise AuthorityError("AUTHORITY_CONFLICT", "claim intent deployment_id mismatch")
    phase = detect_claim_phase(intent, docker, project, deployment_id, str(root))
    if phase == "0a" and intent.get("phase") != "claiming":
        raise AuthorityError("AUTHORITY_CONFLICT", "Prefix 0a resume requires phase claiming")
    image = anchor_image
    if phase == "0a":
        if image is None:
            image = resolve_anchor_image(project, docker, deploy_images=deploy_images)
        _create_auth_volume(docker, project, deployment_id, str(root))
        _create_auth_container(docker, project, deployment_id, str(root), image)
    elif phase == "0b":
        if image is None:
            image = resolve_anchor_image(project, docker, deploy_images=deploy_images)
        _create_auth_container(docker, project, deployment_id, str(root), image)
    elif phase == "0c":
        auth_ctr = inspect_object(docker, f"{AUTH_NAME_PREFIX}{project}")
        started = _start_auth_container(
            docker, auth_ctr, project=project, deployment_id=deployment_id, authority_root=str(root)
        )
        if started is None:
            if image is None:
                image = resolve_anchor_image(project, docker, deploy_images=deploy_images)
            _create_auth_container(docker, project, deployment_id, str(root), image)
    elif phase == "1":
        pass
    else:
        raise AuthorityError("AUTHORITY_CONFLICT", f"unsupported claim phase {phase}")
    verify_anchors(docker, project, deployment_id, str(root))
    establish_local_authority_record(
        deployment_id,
        project,
        str(root),
        docker,
        fsync_parent=fsync_parent,
        environ=environ,
        deploy_dir=deploy_dir,
    )
    if ownership_guard is not None:
        ownership_guard()
    manifest = new_manifest(deployment_id, project, str(root), now=now)
    manifest["adoption_source"] = authority_info.get("state") or "first_claim"
    manifest["compose_reference"] = compose_authority_reference(project)
    written = sync_manifest_durable(
        manifest_path(root),
        manifest,
        fsync_parent=fsync_parent,
        now=now,
        ownership_guard=ownership_guard,
    )
    remove_claim_intent(root, fsync_parent=fsync_parent)
    write_authority_compose_override(root, project, fsync_parent=fsync_parent)
    return {"state": "v1_ready", "manifest": written}


def _env_map(environ=None):
    return os.environ if environ is None else environ


def _dir_writable(path):
    path = Path(path)
    try:
        if path.exists():
            return os.access(str(path), os.W_OK | os.X_OK)
        parent = path.parent
        return parent.exists() and os.access(str(parent), os.W_OK | os.X_OK)
    except OSError:
        return False


def resolved_deploy_dir(environ=None, deploy_dir=None):
    if deploy_dir:
        return Path(deploy_dir)
    env = _env_map(environ)
    return Path(env.get("MEGA2_DEPLOY_DIR") or str(Path(env.get("HOME") or str(Path.home())) / ".mega2"))


def compose_authority_reference(project):
    """Read-only Compose volume reference required by the authority pin mount."""
    return f"{AUTH_NAME_PREFIX}{project}:{PIN_MOUNT_TARGET}:ro"


def local_authority_dir(environ=None, *, deploy_dir=None, authority_root=None):
    env = _env_map(environ)
    explicit = env.get("MEGA2_LOCAL_AUTHORITY_DIR")
    if explicit:
        return Path(explicit)
    system = Path(SYSTEM_LOCAL_AUTHORITY_DIR)
    if _dir_writable(system):
        return system
    if authority_root:
        root = Path(authority_root)
        if root.parent.name == "secrets":
            return root.parent.parent / ".mega2-local-authority"
    return resolved_deploy_dir(environ, deploy_dir) / ".mega2-local-authority"


def local_authority_path(environ=None, *, project=None, deploy_dir=None, authority_root=None):
    base = local_authority_dir(environ, deploy_dir=deploy_dir, authority_root=authority_root)
    if not project:
        raise AuthorityError("AUTHORITY_CONFLICT", "project is required for the local authority record")
    return base / str(project) / LOCAL_AUTHORITY_NAME


def authority_root_for(project, environ=None, deploy_dir=None):
    return resolved_deploy_dir(environ, deploy_dir) / "secrets" / str(project)


def ensure_authority_root(root, *, create=True, chmod=True):
    """Create or tighten the authority directory.

    Callers that have not yet proven the daemon must pass ``create=False`` and
    ``chmod=False`` so an unreachable daemon cannot change local state.
    """
    path = Path(root)
    if path.is_symlink() or (path.exists() and not path.is_dir()):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority root must be a real directory")
    if not path.exists():
        if not create:
            return path
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if chmod:
        os.chmod(str(path), 0o700)
    return path


def daemon_probe(docker):
    """Return proven, unproven, or raise when the daemon is unreachable.

    Test doubles that expose ``containers`` are proven unless they set
    ``daemon_error``. A CLI shim that exits 0 with an empty version is
    unproven and must not be treated as a live engine.
    """
    if docker is None:
        raise AuthorityError("DAEMON_UNREACHABLE", "Docker daemon is unreachable")
    if getattr(docker, "containers", None) is not None or getattr(docker, "_dl15_double", False):
        if getattr(docker, "daemon_error", ""):
            raise AuthorityError("DAEMON_UNREACHABLE", f"Docker daemon is unreachable: {docker.daemon_error}")
        return "proven"
    try:
        rc, out, err = docker.run("version", "--format", "{{.Server.Version}}")
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"Docker daemon is unreachable: {exc}")
    text = ((err or "") + " " + (out or "")).strip()
    if rc == 0 and (out or "").strip():
        return "proven"
    if rc == 0:
        return "unproven"
    raise AuthorityError("DAEMON_UNREACHABLE", f"Docker daemon is unreachable: {text}")


def verify_pin_volume(docker, project, deployment_id, authority_root):
    expected = expected_labels(project, deployment_id, authority_root)
    volume = inspect_volume(docker, f"{AUTH_NAME_PREFIX}{project}")
    if volume is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "project authority volume is missing")
    if not labels_match(volume_labels(volume), expected):
        raise AuthorityError("AUTHORITY_CONFLICT", "project authority volume labels do not match the claim")
    return volume


def establish_pin_volume(docker, project, deployment_id, authority_root):
    return verify_pin_volume(docker, project, deployment_id, authority_root)


def establish_local_authority_record(
    deployment_id,
    project,
    authority_root,
    docker,
    *,
    fsync_parent=fsync_dir,
    environ=None,
    deploy_dir=None,
):
    establish_pin_volume(docker, project, deployment_id, authority_root)
    directory = local_authority_dir(environ, deploy_dir=deploy_dir, authority_root=authority_root)
    project_dir = directory / str(project)
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(str(directory), 0o700)
        project_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(str(project_dir), 0o700)
    except OSError as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"cannot establish local authority directory: {exc}")
    path = project_dir / LOCAL_AUTHORITY_NAME
    payload = {
        "deployment_id": str(deployment_id),
        "project": str(project),
        "authority_root": str(authority_root),
        "pin_volume": f"{AUTH_NAME_PREFIX}{project}",
        "pin_mount": PIN_MOUNT_TARGET,
        "readonly": True,
        "compose_reference": compose_authority_reference(project),
    }
    if path.exists():
        verify_local_authority_record(
            deployment_id, project, authority_root, environ=environ, deploy_dir=deploy_dir
        )
        return path
    raw = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    try:
        _durable_write(path, raw, mode=0o600, fsync_parent=fsync_parent)
    except OSError as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"cannot write local authority record: {exc}")
    if stat_mode(path) != 0o600:
        raise AuthorityError("AUTHORITY_CONFLICT", "local authority record mode is not 0600")
    return path


def stat_mode(path):
    return os.stat(str(path)).st_mode & 0o777


def verify_local_authority_record(deployment_id, project, authority_root, *, environ=None, deploy_dir=None):
    path = local_authority_path(
        environ, project=project, deploy_dir=deploy_dir, authority_root=authority_root
    )
    if not path.is_file() or path.is_symlink():
        raise AuthorityError("AUTHORITY_CONFLICT", "local volume authority record is missing")
    if stat_mode(path) != 0o600:
        raise AuthorityError("AUTHORITY_CONFLICT", "local volume authority record mode is not 0600")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", f"unreadable local authority record: {exc}")
    expected_volume = f"{AUTH_NAME_PREFIX}{project}"
    if (
        data.get("deployment_id") != str(deployment_id)
        or data.get("project") != str(project)
        or not _same_path(data.get("authority_root"), authority_root)
        or data.get("pin_volume") != expected_volume
        or data.get("compose_reference") != compose_authority_reference(project)
    ):
        raise AuthorityError("AUTHORITY_CONFLICT", "local volume authority record does not match the deployment")
    return data


def _require_matching_local_record(deployment_id, project, authority_root, *, environ=None, deploy_dir=None, resume=False):
    """Read-only local-record check used before any claim intent or Docker object.

    A first claim or legacy adoption refuses an existing record. Resume allows
    a record only when it matches the in-flight claim intent.
    """
    path = local_authority_path(
        environ, project=project, deploy_dir=deploy_dir, authority_root=authority_root
    )
    if not path.exists() and not path.is_symlink():
        return None
    if not resume or not deployment_id:
        raise AuthorityError(
            "AUTHORITY_CONFLICT",
            "local volume authority record exists without a matching claim",
        )
    return verify_local_authority_record(
        deployment_id, project, authority_root, environ=environ, deploy_dir=deploy_dir
    )


def canonical_authority_root(authority_root):
    """Resolve a deploy directory once so symlink and real paths compare equal."""
    path = Path(authority_root)
    try:
        if path.exists() or path.is_symlink():
            return Path(os.path.realpath(str(path)))
        parent = path.parent
        if parent.exists() or parent.is_symlink():
            return Path(os.path.realpath(str(parent))) / path.name
    except OSError:
        return path
    return path


def authority_compose_override_path(authority_root):
    return Path(authority_root) / AUTHORITY_COMPOSE_NAME


def write_authority_compose_override(authority_root, project, *, fsync_parent=fsync_dir):
    """Record the read-only external pin mount the mega2 service must declare."""
    path = authority_compose_override_path(authority_root)
    volume = f"{AUTH_NAME_PREFIX}{project}"
    text = (
        "services:\n"
        "  mega2:\n"
        "    volumes:\n"
        f"      - {volume}:{PIN_MOUNT_TARGET}:ro\n"
        "volumes:\n"
        f"  {volume}:\n"
        "    external: true\n"
    )
    _durable_write(path, text.encode("utf-8"), mode=0o600, fsync_parent=fsync_parent)
    return path


def _release_project_flock(lock_fd):
    if lock_fd is None:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    finally:
        os.close(lock_fd)


class WriteAuthoritySession:
    """Hold the daemon lock and project flock around one write entry."""

    def __init__(
        self,
        op,
        project,
        *,
        docker=None,
        environ=None,
        anchor_image=None,
        owner=None,
        deploy_dir=None,
        authority_root=None,
        deploy_images=None,
        precommit=None,
        live_probe=None,
    ):
        self.op = op
        self.project = project
        if docker is not None:
            self.docker = docker
        elif DockerClient is REAL_DOCKER_CLIENT:
            self.docker = DockerClient(environ=environ)
        else:
            self.docker = DockerClient()
        self.environ = environ
        self.anchor_image = anchor_image
        self.owner = owner
        self.deploy_dir = deploy_dir
        self.deploy_images = deploy_images
        self.precommit = precommit
        self.live_probe = live_probe
        if authority_root is not None:
            self.root = canonical_authority_root(authority_root)
        else:
            self.root = canonical_authority_root(authority_root_for(project, environ, deploy_dir=deploy_dir))
        self.handle = None
        self.lock_fd = None
        self.info = None
        self._created_root = False
        self._created_lock_file = False
        self._prior_mode = None
        self._chmodded = False
        self._committed = False

    def _ownership_guard(self):
        if self.handle is None:
            raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock ownership was lost before publication")
        _verify_lock_container(self.docker, self.handle.cid, self.handle.token, expected_name=self.handle.name)

    def _unwind(self, exc):
        code = getattr(exc, "code", None)
        try:
            if self.handle is not None and code != "LOCK_IDENTITY_MISMATCH":
                try:
                    release_lock(self.handle, self.docker)
                except AuthorityError as release_exc:
                    if release_exc.code != "LOCK_IDENTITY_MISMATCH":
                        raise
                self.handle = None
        finally:
            if self.lock_fd is not None:
                _release_project_flock(self.lock_fd)
                self.lock_fd = None

    def _allow_pull(self):
        if self.op not in {"deploy", "start", "rebuild"}:
            return False
        if not self.root.exists():
            return True
        if manifest_path(self.root).exists() or claim_intent_path(self.root).exists() or scope_path(self.root).exists():
            return False
        if _on_disk_legacy_ownership(self.root, self.project) or _blocking_disk_artifact(self.root):
            return False
        return True

    def _materialize_root(self):
        existed = self.root.exists()
        if existed:
            self._prior_mode = stat_mode(self.root)
        else:
            self._created_root = True
        ensure_authority_root(self.root, create=True, chmod=True)
        self._chmodded = True

    def _restore_root(self):
        """Drop only resources this session created, while its flock is still held.

        A pre-existing ``.lock`` inode is never unlinked. Concurrent callers
        keep the same inode after this session releases it.
        """
        if self._committed:
            return
        lock_path = self.root / PROJECT_LOCK_NAME
        if self._created_lock_file:
            try:
                if lock_path.is_file() and not lock_path.is_symlink():
                    lock_path.unlink()
            except OSError:
                pass
        if self._created_root:
            try:
                if self.root.is_dir() and not self.root.is_symlink() and not manifest_path(self.root).exists():
                    for child in list(self.root.iterdir()):
                        if child.name in {PROJECT_LOCK_NAME, PENDING_SYNC_NAME} and child.is_file():
                            child.unlink()
                    if not any(self.root.iterdir()):
                        self.root.rmdir()
            except OSError:
                pass
            return
        if self._chmodded and self._prior_mode is not None and self.root.exists():
            try:
                os.chmod(str(self.root), self._prior_mode)
            except OSError:
                pass

    def __enter__(self):
        try:
            # Prove the daemon before creating or chmod'ing anything.
            if daemon_probe(self.docker) != "proven":
                raise AuthorityError("DAEMON_UNREACHABLE", "Docker daemon is unreachable")
            manifest_file = manifest_path(self.root)
            allow_pull = self._allow_pull()
            image = self.anchor_image or resolve_anchor_image(
                self.project,
                self.docker,
                deploy_images=self.deploy_images,
                allow_pull=allow_pull,
            )
            owner = self.owner or current_owner(self.root)
            # Plan:279: daemon lock first. The directory is materialized only
            # after that lock exists, and only chmod'd then.
            self.handle = acquire_lock(self.project, self.root, self.docker, image, owner)
            self._materialize_root()
            lock_path = self.root / PROJECT_LOCK_NAME
            self._created_lock_file = not (lock_path.is_file() and not lock_path.is_symlink())
            self.lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX)
            if manifest_sync_pending(manifest_file) or not manifest_file.exists():
                sync_manifest_durable(manifest_file, ownership_guard=self._ownership_guard)
            doc = load_manifest(manifest_file) if manifest_file.exists() else None
            self.info = inspect_local_write_authority(
                doc,
                self.op,
                read_only=True,
                docker=self.docker,
                authority_root=self.root,
                project=self.project,
                environ=self.environ,
                deploy_dir=self.deploy_dir,
                live_probe=self.live_probe,
            )
            if not self.info.get("allowed"):
                err = self.info.get("error") or {}
                raise AuthorityError(err.get("code") or "AUTHORITY_CONFLICT", err.get("message") or "write authority denied")
            if self.precommit is not None:
                self.precommit(self.info)
            self.info = inspect_local_write_authority(
                doc if manifest_file.exists() else None,
                self.op,
                read_only=True,
                docker=self.docker,
                authority_root=self.root,
                project=self.project,
                environ=self.environ,
                deploy_dir=self.deploy_dir,
                live_probe=self.live_probe,
            )
            if not self.info.get("allowed"):
                err = self.info.get("error") or {}
                raise AuthorityError(err.get("code") or "AUTHORITY_CONFLICT", err.get("message") or "write authority denied")
            self._ownership_guard()
            commit_local_write_authority_adoption(
                self.info,
                self.docker,
                anchor_image=image,
                deploy_images=self.deploy_images,
                environ=self.environ,
                deploy_dir=self.deploy_dir,
                ownership_guard=self._ownership_guard,
            )
            self._committed = True
            self._ownership_guard()
            return self
        except Exception as exc:
            try:
                self._restore_root()
            finally:
                self._unwind(exc)
            raise

    def __exit__(self, exc_type, exc, tb):
        try:
            if self.handle is not None:
                release_lock(self.handle, self.docker)
                self.handle = None
        finally:
            if self.lock_fd is not None:
                _release_project_flock(self.lock_fd)
                self.lock_fd = None
        return False


def precheck_write_entry(authority_root, project, op):
    """Read-only refusal for a pending sync or a frozen manifest.

    This check does not adopt and does not take the daemon lock. Callers use it
    before a write entry so a blocked project never reaches an irreversible step.
    """
    if op not in OP_MATRIX:
        raise AuthorityError("UNKNOWN_OPERATION", f"unknown operation {op!r}")
    root = Path(authority_root)
    manifest_file = manifest_path(root)
    if op not in READ_ONLY_OPS and manifest_sync_pending(manifest_file):
        raise AuthorityError(
            "MANIFEST_DIR_SYNC_REQUIRED",
            "parent directory sync failed after os.replace; reconcile with sync_manifest_durable first",
        )
    if not manifest_file.is_file():
        return {"allowed": True, "state": None}
    doc = load_manifest(manifest_file)
    validate_manifest(doc)
    if doc.get("project") != project:
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest project mismatch")
    allowed, code = _op_state_allowed(doc, op, None)
    if not allowed:
        raise AuthorityError(code, "operation is blocked by the current challenge state")
    return {"allowed": True, "state": doc.get("challenge_state")}


def _saved_probe_values(project, authority_root):
    values = {"deployment.project_name": project, "paths.secrets_dir": str(authority_root)}
    root = Path(authority_root)
    if not root.exists():
        return values
    try:
        from deploy_local.py import secrets_mgr
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import secrets_mgr
    try:
        saved = secrets_mgr.saved_values(root, validate_dsns=False)
    except Exception:
        saved = {}
    for key, value in (saved or {}).items():
        if values.get(key) in (None, ""):
            values[key] = value
    return values


def authority_live_probe(project, authority_root):
    """DL-33 probe using saved service credentials, including the external-PG case."""
    values = _saved_probe_values(project, authority_root)
    try:
        from deploy_local.py import secrets_mgr
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import secrets_mgr

    def probe(**_kwargs):
        if values.get("database.mode") == "external":
            secrets_mgr._verify_external_with_migrator(values)
            return True
        return bool(
            secrets_mgr.live_probe(
                project,
                values,
                read_only=True,
                root=str(authority_root),
            )
        )

    return probe


def hold_write_session(op, project, authority_root, *, deploy_dir=None, ready_path, release_fifo):
    """Hold the write-authority session until the caller releases the fifo."""
    ready = Path(ready_path)
    try:
        with WriteAuthoritySession(
            op,
            project,
            authority_root=authority_root,
            deploy_dir=deploy_dir,
            live_probe=authority_live_probe(project, authority_root),
        ):
            ready.write_text("ok\n", encoding="utf-8")
            with open(release_fifo, "r", encoding="utf-8") as handle:
                handle.read()
        return 0
    except AuthorityError as exc:
        ready.write_text(json.dumps({"error": exc.as_dict()}, sort_keys=True) + "\n", encoding="utf-8")
        return 3
    except Exception as exc:
        ready.write_text(
            json.dumps({"error": {"code": "OPERATION_FAILED", "message": str(exc)}}, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return 3


# ---------------------------------------------------------------------------
# CLI entry point used by app.py and sh_40_ops.sh
# ---------------------------------------------------------------------------


def _cli_parser(prog="deploy-local.sh manifest"):
    import argparse

    parser = argparse.ArgumentParser(prog=prog, description="Authority manifest operations.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("version", help="print the manifest schema version")
    inspect_p = sub.add_parser("inspect", help="read-only authority inspection")
    inspect_p.add_argument("--authority-root", required=True)
    inspect_p.add_argument("--project", required=True)
    inspect_p.add_argument("--op", required=True, choices=sorted(OP_MATRIX))
    reconcile_p = sub.add_parser("reconcile", help="finish a pending durable manifest write")
    reconcile_p.add_argument("--authority-root")
    reconcile_p.add_argument("--project")
    hold_p = sub.add_parser("hold-session", help="hold write authority until the release fifo closes")
    hold_p.add_argument("--op", required=True, choices=sorted(OP_MATRIX))
    hold_p.add_argument("--project", required=True)
    hold_p.add_argument("--authority-root", required=True)
    hold_p.add_argument("--deploy-dir")
    hold_p.add_argument("--ready", required=True)
    hold_p.add_argument("--release-fifo", required=True)
    pre_p = sub.add_parser("precheck-write", help="read-only pending and frozen write-entry check")
    pre_p.add_argument("--authority-root", required=True)
    pre_p.add_argument("--project", required=True)
    pre_p.add_argument("--op", required=True, choices=sorted(OP_MATRIX))
    override_p = sub.add_parser("compose-override", help="print the authority compose override path")
    override_p.add_argument("--authority-root", required=True)
    override_p.add_argument("--project", required=True)
    return parser


def cli(argv):
    parser = _cli_parser()
    if not argv or argv[0] in ("-h", "--help"):
        parser.print_help()
        return 0
    args = parser.parse_args(argv)
    if args.command == "version":
        print(json.dumps({"schema_version": SCHEMA_VERSION}, sort_keys=True))
        return 0
    if args.command == "inspect":
        try:
            manifest = load_manifest(manifest_path(args.authority_root))
            info = inspect_local_write_authority(
                manifest,
                args.op,
                read_only=True,
                docker=DockerClient(),
                authority_root=args.authority_root,
                project=args.project,
            )
        except AuthorityError as exc:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
            return 3
        print(json.dumps(info, sort_keys=True, default=str))
        return 0 if info.get("allowed") else 3
    if args.command == "reconcile":
        root = args.authority_root
        project = args.project or "mega2"
        if not root:
            root = str(authority_root_for(project))
        root_path = Path(root)
        if not root_path.is_dir() or root_path.is_symlink():
            print(json.dumps({
                "error": {
                    "code": "AUTHORITY_CONFLICT",
                    "message": "reconcile refuses to create state for a project that does not exist",
                }
            }, sort_keys=True))
            return 3
        lock_fd = None
        try:
            lock_path = root_path / PROJECT_LOCK_NAME
            if not lock_path.exists():
                if not manifest_path(root_path).exists() and not manifest_sync_pending(manifest_path(root_path)):
                    raise AuthorityError(
                        "AUTHORITY_CONFLICT",
                        "reconcile refuses to create state for a project that does not exist",
                    )
            lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            data = sync_manifest_durable(manifest_path(root_path))
        except AuthorityError as exc:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
            return 3
        finally:
            if lock_fd is not None:
                _release_project_flock(lock_fd)
        print(json.dumps({"reconciled": True, "manifest": data}, sort_keys=True, default=str))
        return 0
    if args.command == "precheck-write":
        try:
            precheck_write_entry(args.authority_root, args.project, args.op)
        except AuthorityError as exc:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
            return 3
        print(json.dumps({"allowed": True, "op": args.op, "project": args.project}, sort_keys=True))
        return 0
    if args.command == "compose-override":
        path = authority_compose_override_path(args.authority_root)
        if manifest_path(args.authority_root).is_file():
            write_authority_compose_override(args.authority_root, args.project)
        print(str(path))
        return 0 if path.is_file() else 3
    if args.command == "hold-session":
        return hold_write_session(
            args.op,
            args.project,
            args.authority_root,
            deploy_dir=args.deploy_dir,
            ready_path=args.ready,
            release_fifo=args.release_fifo,
        )
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
