"""Consistent backup fences, isolated export, verification and trial restore.

Every Docker or PostgreSQL interaction is routed through a small injected
driver so the whole sequence can be exercised offline: a driver only has to
answer ``run(*argv) -> (returncode, stdout, stderr)`` for Docker and
``query(sql, params)`` / ``execute(sql, params)`` for the maintenance
database. Per-database catalog reads use ``read(database, sql, params)`` and
are checked against ``current_database()``. The module itself never opens a
socket, spawns a container or writes outside the authority root it is handed.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import stat
import sys
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
import threading
import gzip
import io
import posixpath
import shutil
import tarfile
import time
import errno
import urllib.parse
import bisect
import gc
import math
import signal
import zlib
import shlex
import base64
import subprocess
import tempfile
import unicodedata
import inspect
import copy

FENCE_SCHEMA = "mega2.backup-fence-state.v1"
FENCE_STATE_NAME = "backup-fence-state.json"
ROLLBACK_COMPOSE_PREFIX = "rollback-compose-"
PROVENANCE_DIR = "provenance"
AUTHORITY_ARTIFACT = ".mega2-authority.json"
PG_IDENTITY_FILE = "pg-physical-identity.json"
ARCHIVE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
READ_ONLY_MEMBER_MODE = 0o400
STREAM_CHUNK = 1024 * 1024
STREAM_MEMORY_LIMIT = 32 * 1024 * 1024
BACKUP_OP = "backup"
BUNDLE_KIND_BACKUP = "backup"
BUNDLE_KIND_DRILL = "drill"
PROVENANCE_ONLY = "provenance-only"
ARCHIVE_INTEGRITY_ONLY = "ARCHIVE_INTEGRITY_ONLY"
DRY_RUN_MARKER = "BACKUP_DRY_RUN_PREFLIGHT"
DEPRECATED_BACKUP_FLAGS = ("--keep-stopped",)
PG_IDENTITY_SCHEMA = "mega2.pg-physical-identity.v1"
ARCHIVE_SCHEMA = "mega2.backup-archive.v1"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
_TX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# This is intentionally the same literal tuple as manifest.SNAPSHOT_FIELDS.
# Keeping the names literal here makes accidental schema drift visible to both
# the crash re-entry reader and the DL-19 regression tests.
SERVICE_SNAPSHOT_FIELDS = (
    "service",
    "existed",
    "cid",
    "image_ref",
    "image_id",
    "repo_digests",
    "rollback_tag",
    "rendered_compose_sha256",
    "was_running",
    "restart_policy",
    "max_retry_count",
)
BARRIER_FIELDS = ("running", "restart_policy", "status")
CONTAINER_DIGEST_FIELDS = ("id", "image_id", "status")
EXTERNAL_PG_PREIMAGE_FIELDS = (
    "orig_managed_db_acl",
    "orig_managed_db_settings",
    "orig_datacl",
    "orig_schema_table_acl",
    "orig_role_privs",
    "orig_db_gucs",
    "orig_connlimit",
    "orig_default_acl",
    "orig_role_memberships",
    "orig_db_settings",
    "orig_role_connlimits",
)
DB_SCOPED_PREIMAGE_FIELDS = (
    "orig_managed_db_acl",
    "orig_managed_db_settings",
    "orig_datacl",
    "orig_schema_table_acl",
    "orig_db_gucs",
    "orig_connlimit",
    "orig_db_settings",
)
ROLE_SCOPED_PREIMAGE_FIELDS = (
    "orig_role_privs",
    "orig_default_acl",
    "orig_role_connlimits",
)

# All three public entries are delivered.
BACKUP_CLI_OPEN = True
BACKUP_VERIFY_CLI_OPEN = True


class BackupError(RuntimeError):
    """A backup refusal with a stable machine readable code."""

    def __init__(self, code, message="", *, cleanup=None):
        self.cleanup = cleanup
        super().__init__(message or code)
        self.code = code
        self.message = message or code

    def as_dict(self):
        return {"error": {"code": self.code, "message": self.message}}


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def mode_of(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def ensure_private_dir(path):
    """Create a `0700` directory, refusing a symlink or a wider mode."""
    path = Path(path)
    if path.is_symlink():
        raise BackupError("UNSAFE_PATH", "private directory must not be a symlink: %s" % path)
    if path.exists() and path.is_dir():
        current = stat.S_IMODE(path.stat().st_mode)
        if current & ~PRIVATE_DIR_MODE:
            raise BackupError(
                "FENCE_STATE_UNSAFE_DIR",
                "refusing to narrow a wider private directory mode %04o: %s" % (current, path),
            )
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, PRIVATE_DIR_MODE)
    return path


def _fsync_dir(path):
    handle = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _exclusive_private_file(path):
    """Create a unique 0600 staging file without following links."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    for _attempt in range(100):
        candidate = path.with_name(".%s.%s.tmp" % (path.name, secrets.token_hex(8)))
        try:
            return candidate, os.open(str(candidate), flags, ARCHIVE_MODE)
        except FileExistsError:
            continue
    raise BackupError("FENCE_STATE_STAGING_EXHAUSTED", "could not allocate exclusive fence staging")


def fence_sync_marker(path):
    return Path(path).with_name(Path(path).name + ".sync-pending")


def fence_sync_pending(authority_root):
    return fence_sync_marker(fence_state_path(authority_root)).exists()


def _write_sync_marker(path):
    marker = fence_sync_marker(path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        handle = os.open(str(marker), flags, ARCHIVE_MODE)
    except FileExistsError as exc:
        raise BackupError(
            "FENCE_STATE_SYNC_PENDING", "an earlier fence publication still needs directory reconciliation"
        ) from exc
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(b"pending\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(str(marker), ARCHIVE_MODE)
    except Exception:
        # The marker is owned by this attempt and the final file was not
        # replaced yet. Drop it so a retry is not stuck on FENCE_STATE_SYNC_PENDING.
        try:
            os.unlink(marker)
        except OSError:
            pass
        raise
    return marker


def _remove_sync_marker(path, fsync_parent):
    marker = fence_sync_marker(path)
    try:
        marker.unlink()
    except FileNotFoundError:
        return
    try:
        fsync_parent(Path(path).parent)
    except OSError:
        # The fence and its parent are already durable. A stale marker merely
        # forces one extra reconciliation and therefore remains fail-closed.
        return


def write_private_file(path, payload, *, mode=ARCHIVE_MODE, fsync_parent=_fsync_dir):
    """Publish a private file with unique exclusive staging and durable sync.

    A fixed ``.tmp`` path is deliberately never opened. If the parent sync
    after ``os.replace`` fails, the new file and a 0600 sync-pending marker are
    retained for explicit reconciliation instead of claiming durability.
    """
    if mode != ARCHIVE_MODE:
        raise BackupError("UNSAFE_FILE_MODE", "backup fence files must use mode 0600")
    path = Path(path)
    ensure_private_dir(path.parent)
    if fence_sync_marker(path).exists():
        raise BackupError("FENCE_STATE_SYNC_PENDING", "fence publication needs directory reconciliation")
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    staged, handle = _exclusive_private_file(path)
    marker = None
    replaced = False
    try:
        with os.fdopen(handle, "wb") as stream:
            os.fchmod(stream.fileno(), ARCHIVE_MODE)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        marker = _write_sync_marker(path)
        os.replace(str(staged), str(path))
        replaced = True
        try:
            fsync_parent(path.parent)
        except OSError as exc:
            raise BackupError(
                "FENCE_STATE_SYNC_PENDING", "parent directory sync failed after replace; reconcile before re-entry"
            ) from exc
        _remove_sync_marker(path, fsync_parent)
        return path
    finally:
        try:
            staged.unlink()
        except FileNotFoundError:
            pass
        if marker is not None and not replaced:
            try:
                marker.unlink()
            except FileNotFoundError:
                pass


def complete_pending_fence_sync(authority_root, *, fsync_parent=_fsync_dir):
    """Complete a publication whose post-replace parent fsync previously failed."""
    path = fence_state_path(authority_root)
    marker = fence_sync_marker(path)
    if not marker.exists():
        return False
    if path.is_symlink():
        raise BackupError("FENCE_STATE_CORRUPT", "pending fence is missing, linked, or not mode 0600")
    if not path.exists():
        # The process died after the marker was durable and before os.replace.
        # Nothing was published, so the owned marker is removed and retry is clean.
        _remove_sync_marker(path, fsync_parent)
        return False
    if not path.is_file() or mode_of(path) != ARCHIVE_MODE:
        raise BackupError("FENCE_STATE_CORRUPT", "pending fence is missing, linked, or not mode 0600")
    handle = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)
    try:
        fsync_parent(Path(path).parent)
    except OSError as exc:
        raise BackupError("FENCE_STATE_SYNC_PENDING", "parent directory sync is still failing") from exc
    _remove_sync_marker(path, fsync_parent)
    return True


def stream_sha256(handle, *, chunk=STREAM_CHUNK):
    """Hash a stream block by block and report the largest block held."""
    digest = hashlib.sha256()
    peak = 0
    while True:
        block = handle.read(chunk)
        if not block:
            break
        peak = max(peak, len(block))
        digest.update(block)
    return digest.hexdigest(), peak


def file_sha256(path, *, chunk=STREAM_CHUNK):
    with open(path, "rb") as handle:
        return stream_sha256(handle, chunk=chunk)


def _container_name(raw):
    name = raw.get("Name") or raw.get("name") or ""
    return name.lstrip("/")


def _snapshot_incomplete(message):
    return BackupError("SERVICE_SNAPSHOT_INCOMPLETE", message)


def _string_list(value, field):
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        raise _snapshot_incomplete("%s must be a list of strings" % field)
    return list(value)


def _hex_digest(value):
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _validate_snapshot(snapshot, *, prepared):
    if not isinstance(snapshot, dict) or set(snapshot) != set(SERVICE_SNAPSHOT_FIELDS):
        raise _snapshot_incomplete("service snapshot must contain exactly the canonical 11 fields")
    service = snapshot.get("service")
    existed = snapshot.get("existed")
    if not isinstance(service, str) or not service or type(existed) is not bool:
        raise _snapshot_incomplete("service and existed are required")
    if type(snapshot.get("was_running")) is not bool:
        raise _snapshot_incomplete("was_running must be boolean for %s" % service)
    retry = snapshot.get("max_retry_count")
    if not isinstance(retry, int) or isinstance(retry, bool) or retry < 0:
        raise _snapshot_incomplete("max_retry_count must be a non-negative integer for %s" % service)
    if not isinstance(snapshot.get("restart_policy"), str):
        raise _snapshot_incomplete("restart_policy must be a string for %s" % service)
    _string_list(snapshot.get("repo_digests"), "repo_digests")
    if existed:
        for field in ("cid", "image_ref", "image_id"):
            if not isinstance(snapshot.get(field), str) or not snapshot[field]:
                raise _snapshot_incomplete("missing %s for existing service %s" % (field, service))
        if not snapshot["restart_policy"]:
            raise _snapshot_incomplete("missing restart_policy for existing service %s" % service)
        if not snapshot["repo_digests"] and not snapshot["image_id"].startswith("sha256:"):
            # A locally built image has no registry digest; its content-addressed
            # id is then the only recovery pin.
            raise _snapshot_incomplete("existing service %s has neither repo_digests nor a local image id" % service)
    else:
        # An absent service must stay a pure absence record, on input and on
        # crash re-entry: no live id, no running flag, no restart policy.
        if snapshot["was_running"]:
            raise _snapshot_incomplete("absent service %s must not be running" % service)
        for field in ("cid", "image_ref", "image_id"):
            if snapshot.get(field):
                raise _snapshot_incomplete("absent service %s must not carry %s" % (service, field))
        if snapshot["restart_policy"]:
            raise _snapshot_incomplete("absent service %s must not carry restart_policy" % service)
    if prepared:
        tag = snapshot.get("rollback_tag")
        digest = snapshot.get("rendered_compose_sha256")
        if not isinstance(tag, str) or not isinstance(digest, str):
            raise _snapshot_incomplete("prepared snapshot %s lacks rollback metadata" % service)
        if existed:
            if not tag:
                raise _snapshot_incomplete("prepared snapshot %s lacks rollback_tag" % service)
            if not _hex_digest(digest):
                raise _snapshot_incomplete("rendered_compose_sha256 must be 64 lowercase hex characters")
        elif tag:
            raise _snapshot_incomplete("absent service %s must not carry a rollback_tag" % service)
    if not existed:
        # No restart baseline exists for an absent service.
        return snapshot
    # Prove that the crash re-entry reader accepts exactly what DL-19 emits.
    manifest = _manifest_module()
    try:
        manifest.snapshot_baseline(snapshot)
    except manifest.AuthorityError as exc:
        raise BackupError(exc.code, exc.message) from exc
    return snapshot


def _label_map(raw):
    labels = {}
    if isinstance(raw.get("Labels"), dict):
        labels.update(raw["Labels"])
    config = raw.get("Config")
    if isinstance(config, dict) and isinstance(config.get("Labels"), dict):
        labels.update(config["Labels"])
    return labels


def compose_service_name(raw):
    """Service identity is the Compose label, never the container name."""
    if not isinstance(raw, dict):
        raise _snapshot_incomplete("container inspect record must be an object")
    service = _label_map(raw).get(COMPOSE_SERVICE_LABEL)
    if not isinstance(service, str) or not service:
        raise _snapshot_incomplete("missing %s label" % COMPOSE_SERVICE_LABEL)
    return service


def image_repo_digests(docker, image_id):
    """Read `RepoDigests` from the image: `docker inspect <container>` has none.

    A locally built image legitimately reports no digest and yields `[]`. An
    inspect that fails or describes another image is refused.
    """
    try:
        rc, out, err = _docker_run(docker, ["image", "inspect", image_id])
    except BackupError:
        raise
    except Exception as exc:
        raise _snapshot_incomplete("image inspect failed for %s: %s" % (image_id, exc)) from exc
    if rc != 0:
        raise _snapshot_incomplete("image inspect failed for %s: %s" % (image_id, (err or "").strip()))
    try:
        payload = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise _snapshot_incomplete("image inspect of %s is not JSON" % image_id) from exc
    record = payload[0] if isinstance(payload, list) and len(payload) == 1 else payload
    if not isinstance(record, dict) or record.get("Id") != image_id:
        raise _snapshot_incomplete("image inspect of %s described another image" % image_id)
    return _string_list(record.get("RepoDigests") or [], "repo_digests")


def _explicit_digests(raw, metadata, docker=None):
    if "repo_digests" in metadata:
        return metadata["repo_digests"]
    if "repo_digests" in raw:
        return raw["repo_digests"]
    if "RepoDigests" in raw:
        return raw["RepoDigests"] or []
    if docker is not None:
        return image_repo_digests(docker, raw.get("Image"))
    raise _snapshot_incomplete("missing repo_digests; an image lookup is required")


def service_snapshot(raw, metadata=None, *, docker=None):
    """Normalize a complete Docker inspect record into the canonical 11 fields.

    The service name is ``com.docker.compose.service``. Container names such as
    ``mega2-mega2-1`` are not service identities. Recovery-only metadata may be
    supplied by the prepared-transaction builder. Direct conversion of a
    complete inspect record is accepted so callers can feed the result to
    ``manifest.snapshot_baseline``; persistence separately requires rollback
    metadata for services that actually exist. With ``docker`` a missing
    digest list is read from the recorded image.
    """
    if not isinstance(raw, dict):
        raise _snapshot_incomplete("container inspect record must be an object")
    metadata = metadata or {}
    if all(field in raw for field in SERVICE_SNAPSHOT_FIELDS):
        snapshot = {field: raw[field] for field in SERVICE_SNAPSHOT_FIELDS}
        return _validate_snapshot(snapshot, prepared=False)
    service = compose_service_name(raw)
    state = raw.get("State")
    host = raw.get("HostConfig")
    config = raw.get("Config")
    if not isinstance(state, dict) or not isinstance(host, dict) or not isinstance(config, dict):
        raise _snapshot_incomplete("incomplete container inspect record for %s" % service)
    policy = host.get("RestartPolicy")
    if not isinstance(policy, dict):
        raise _snapshot_incomplete("missing HostConfig.RestartPolicy for %s" % service)
    cid = raw.get("Id")
    image_ref = config.get("Image")
    image_id = raw.get("Image")
    running = state.get("Running")
    restart_policy = policy.get("Name")
    retry = policy.get("MaximumRetryCount")
    if not all(isinstance(value, str) and value for value in (cid, image_ref, image_id)):
        raise _snapshot_incomplete("missing container id, image reference, or image id for %s" % service)
    if type(running) is not bool:
        raise BackupError("BACKUP_WAS_RUNNING_INVALID", "invalid State.Running for %s" % service)
    if not isinstance(restart_policy, str) or not restart_policy:
        raise _snapshot_incomplete("missing RestartPolicy.Name for %s" % service)
    if not isinstance(retry, int) or isinstance(retry, bool) or retry < 0:
        raise _snapshot_incomplete("missing RestartPolicy.MaximumRetryCount for %s" % service)
    digests = _explicit_digests(raw, metadata, docker)
    rollback_tag = metadata.get("rollback_tag", raw.get("rollback_tag"))
    rendered = metadata.get("rendered_compose_sha256", raw.get("rendered_compose_sha256"))
    snapshot = {
        "service": service,
        "existed": True,
        "cid": cid,
        "image_ref": image_ref,
        "image_id": image_id,
        "repo_digests": _string_list(digests, "repo_digests"),
        "rollback_tag": "" if rollback_tag is None else rollback_tag,
        "rendered_compose_sha256": "" if rendered is None else rendered,
        "was_running": running,
        "restart_policy": restart_policy,
        "max_retry_count": retry,
    }
    return _validate_snapshot(snapshot, prepared=False)


def absent_service_snapshot(service, metadata=None):
    """Return an explicit absent-service record, never a fabricated live container."""
    if not isinstance(service, str) or not service:
        raise _snapshot_incomplete("absent service requires a name")
    metadata = metadata or {}
    snapshot = {
        "service": service,
        "existed": False,
        "cid": "",
        "image_ref": "",
        "image_id": "",
        "repo_digests": _string_list(metadata.get("repo_digests", []), "repo_digests"),
        "rollback_tag": "",
        "rendered_compose_sha256": metadata.get("rendered_compose_sha256") or "",
        "was_running": False,
        "restart_policy": "",
        "max_retry_count": 0,
    }
    return _validate_snapshot(snapshot, prepared=False)


def fence_state_path(authority_root):
    return Path(authority_root) / FENCE_STATE_NAME


def internal_pg_lock_state():
    """Explicit internal-PG marker; no external catalog preimage is applicable."""
    return {"topology": "internal", "mechanism": "none", "lock_phase": "unmodified", "apply_order": []}


def _validate_external_pg_lock_state(state):
    if not isinstance(state, dict):
        raise BackupError("FENCE_STATE_LOCK_INVALID", "external_pg_lock_state must be an object")
    topology = state.get("topology")
    if topology not in ("internal", "external"):
        raise BackupError("FENCE_STATE_LOCK_INVALID", "PG topology must be explicitly internal or external")
    if state.get("lock_phase") != "unmodified":
        raise BackupError("FENCE_STATE_LOCK_INVALID", "prepared fence requires lock_phase=unmodified")
    order = state.get("apply_order")
    if not isinstance(order, list) or any(not isinstance(db, str) or not db for db in order):
        raise BackupError("FENCE_STATE_LOCK_INVALID", "apply_order must be a list of database names")
    if len(set(order)) != len(order):
        raise BackupError("FENCE_STATE_LOCK_INVALID", "apply_order contains duplicate databases")
    if topology == "internal":
        if order or state.get("mechanism") != "none":
            raise BackupError("FENCE_STATE_LOCK_INVALID", "internal PG must not claim an external lock")
        return state
    if state.get("mechanism") != "revoke_connect" or not order:
        raise BackupError("FENCE_STATE_LOCK_INVALID", "external PG requires revoke_connect and non-empty apply_order")
    managed_roles = state.get("managed_roles")
    control_role = state.get("control_role")
    if (
        not isinstance(managed_roles, list)
        or not managed_roles
        or any(not isinstance(role, str) or not role for role in managed_roles)
        or len(set(managed_roles)) != len(managed_roles)
    ):
        raise BackupError("FENCE_STATE_LOCK_MISSING", "managed_roles must persist the exact managed role scope")
    if not isinstance(control_role, str) or not control_role or control_role in managed_roles:
        raise BackupError("FENCE_STATE_LOCK_MISSING", "control_role must persist a disjoint control identity")
    expected_roles = set(managed_roles) | {control_role}
    for field in EXTERNAL_PG_PREIMAGE_FIELDS:
        value = state.get(field)
        if field == "orig_role_memberships":
            if not isinstance(value, list):
                raise BackupError("FENCE_STATE_LOCK_MISSING", "missing or empty %s" % field)
            continue
        if not isinstance(value, dict) or not value:
            raise BackupError("FENCE_STATE_LOCK_MISSING", "missing or empty %s" % field)
    databases = set(order)
    for field in DB_SCOPED_PREIMAGE_FIELDS:
        if set(state[field]) != databases:
            raise BackupError("FENCE_STATE_LOCK_MISSING", "%s does not cover exactly apply_order" % field)
    for field in ROLE_SCOPED_PREIMAGE_FIELDS:
        if set(state[field]) != expected_roles:
            raise BackupError("FENCE_STATE_LOCK_MISSING", "%s does not cover the persisted role scope" % field)
    if set(state["orig_role_connlimits"]) != expected_roles:
        raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_role_connlimits does not cover the persisted role scope")
    if set(state["orig_role_privs"]) != expected_roles:
        raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_role_privs does not cover the persisted role scope")
    for db in order:
        acl = state["orig_managed_db_acl"][db]
        datacl = state["orig_datacl"][db]
        settings = state["orig_managed_db_settings"][db]
        db_settings = state["orig_db_settings"][db]
        objects = state["orig_schema_table_acl"][db]
        gucs = state["orig_db_gucs"][db]
        connlimit = state["orig_connlimit"][db]
        if acl != datacl:
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_datacl must match orig_managed_db_acl for %s" % db)
        if settings != db_settings:
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_db_settings must match orig_managed_db_settings for %s" % db)
        if acl is None:
            pass
        elif not isinstance(acl, list) or not acl or any(not isinstance(item, str) or not item for item in acl):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_managed_db_acl is not a raw ACL for %s" % db)
        if not _settings_rows_ok(settings):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_managed_db_settings is invalid for %s" % db)
        if not isinstance(objects, list) or not objects or any(not _object_row_ok(row, db) for row in objects):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_schema_table_acl is empty or malformed for %s" % db)
        if not isinstance(gucs, list) or any(not isinstance(item, str) for item in gucs):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_db_gucs is invalid for %s" % db)
        if not isinstance(connlimit, int) or isinstance(connlimit, bool):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_connlimit is invalid for %s" % db)
    limits = state["orig_role_connlimits"]
    for role, limit in limits.items():
        if not isinstance(role, str) or not role or not isinstance(limit, int) or isinstance(limit, bool):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_role_connlimits contains an invalid role or limit")
    for role, privs in state["orig_role_privs"].items():
        if not isinstance(role, str) or not role or not _role_privs_ok(privs):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_role_privs contains an invalid role record")
    for role, rows in state["orig_default_acl"].items():
        if not isinstance(role, str) or not role or not isinstance(rows, list):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_default_acl contains an invalid role record")
        if any(not _default_acl_row_ok(row) for row in rows):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_default_acl contains a malformed row")
    for row in state["orig_role_memberships"]:
        if not _membership_row_ok(row):
            raise BackupError("FENCE_STATE_LOCK_MISSING", "orig_role_memberships contains a malformed row")
    return state


def _settings_rows_ok(settings):
    if not isinstance(settings, list):
        return False
    for item in settings:
        if not isinstance(item, dict):
            return False
        scope = item.get("setdatabase")
        if not isinstance(scope, int) or isinstance(scope, bool) or scope < 0:
            return False
        if not isinstance(item.get("role"), str) or not item["role"]:
            return False
        values = item.get("settings")
        if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
            return False
    return True


def _acl_value_ok(value):
    return value is None or (isinstance(value, list) and all(isinstance(item, str) for item in value))


def _role_privs_ok(value):
    if not isinstance(value, dict):
        return False
    for key in ("rolsuper", "rolinherit", "rolcreaterole", "rolcreatedb", "rolcanlogin"):
        if type(value.get(key)) is not bool:
            return False
    limit = value.get("rolconnlimit")
    return isinstance(limit, int) and not isinstance(limit, bool)


def _default_acl_row_ok(row):
    if not isinstance(row, dict):
        return False
    if not isinstance(row.get("role"), str) or not row["role"]:
        return False
    if row.get("schema_name") is not None and not isinstance(row.get("schema_name"), str):
        return False
    if not isinstance(row.get("objtype"), str) or not row["objtype"]:
        return False
    return _acl_value_ok(row.get("acl"))


def _membership_row_ok(row):
    if not isinstance(row, dict):
        return False
    if not isinstance(row.get("role"), str) or not row["role"]:
        return False
    if not isinstance(row.get("member"), str) or not row["member"]:
        return False
    return type(row.get("admin_option")) is bool


def _object_row_ok(row, database):
    if not isinstance(row, dict):
        return False
    if row.get("datname") != database:
        return False
    if "schema_name" not in row or not isinstance(row["schema_name"], str) or not row["schema_name"]:
        return False
    if "table_name" not in row:
        return False
    table = row["table_name"]
    if table is not None and not isinstance(table, str):
        return False
    # A dropped column is not the same evidence as an explicit SQL NULL.
    if "schema_acl" not in row or "table_acl" not in row:
        return False
    return _acl_value_ok(row["schema_acl"]) and _acl_value_ok(row["table_acl"])


def fence_state_document(
    tx_id,
    containers,
    external_pg_lock_state,
    *,
    expected_services=(),
    created_at=None,
    service_metadata=None,
    docker=None,
):
    """Build and fully validate a prepared transaction before persistence."""
    if not isinstance(tx_id, str) or _TX_ID_RE.fullmatch(tx_id) is None or ".." in tx_id:
        raise BackupError("FENCE_STATE_TX_INVALID", "tx_id must be a filename-safe token")
    metadata = service_metadata or {}
    services = {}
    statuses = {}
    configs = {}
    for raw in containers:
        if isinstance(raw, dict) and all(field in raw for field in SERVICE_SNAPSHOT_FIELDS):
            meta = metadata.get(raw.get("service"), {})
        else:
            service_name = compose_service_name(raw)
            meta = metadata.get(service_name, {})
        snapshot = service_snapshot(raw, meta, docker=docker)
        if "Config" in raw:
            statuses[snapshot["service"]] = raw.get("State", {}).get("Status")
            configs[snapshot["service"]] = _runtime_config(raw, _container_name(raw))
        if snapshot["service"] in services:
            raise _snapshot_incomplete("duplicate service snapshot: %s" % snapshot["service"])
        services[snapshot["service"]] = snapshot
    for service in sorted(set(expected_services) - set(services)):
        services[service] = absent_service_snapshot(service, metadata.get(service))
    document = {
        "schema": FENCE_SCHEMA,
        "service_config": configs,
        "service_status": statuses,
        "restart_limits": {key: item["max_retry_count"] for key, item in services.items()
                           if item["restart_policy"] == "on-failure"},
        "phase": "prepared",
        "tx_id": tx_id,
        "op": BACKUP_OP,
        "created_at": created_at or utc_now(),
        "rollback_compose": ROLLBACK_COMPOSE_PREFIX + tx_id + ".yml",
        "services": services,
        "absent_services": sorted(name for name, item in services.items() if not item["existed"]),
        "external_pg_lock_state": external_pg_lock_state,
    }
    return validate_fence_state(document)


def validate_fence_state(document):
    """Validate prepared metadata, all 11-field snapshots, and the PG preimage."""
    if not isinstance(document, dict) or document.get("schema") != FENCE_SCHEMA:
        raise BackupError("FENCE_STATE_SCHEMA", "unexpected fence state schema")
    if document.get("phase") != "prepared" or document.get("op") != BACKUP_OP:
        raise BackupError("FENCE_STATE_TX_INVALID", "fence state must be a prepared backup transaction")
    tx_id = document.get("tx_id")
    if not isinstance(tx_id, str) or _TX_ID_RE.fullmatch(tx_id) is None or ".." in tx_id:
        raise BackupError("FENCE_STATE_TX_INVALID", "tx_id must be a filename-safe token")
    if document.get("rollback_compose") != ROLLBACK_COMPOSE_PREFIX + tx_id + ".yml":
        raise BackupError("FENCE_STATE_TX_INVALID", "missing or inconsistent pre-stop rollback Compose path")
    services = document.get("services")
    if not isinstance(services, dict) or not services:
        raise BackupError("FENCE_STATE_EMPTY", "fence state carries no service snapshot")
    for name, snapshot in services.items():
        if not isinstance(snapshot, dict) or name != snapshot.get("service"):
            raise _snapshot_incomplete("service key and snapshot.service differ for %s" % name)
        _validate_snapshot(snapshot, prepared=True)
    absent = sorted(name for name, snapshot in services.items() if snapshot["existed"] is False)
    if document.get("absent_services") != absent:
        raise BackupError("FENCE_STATE_TX_INVALID", "absent_services does not match the canonical snapshots")
    if "external_pg_lock_state" not in document:
        raise BackupError("FENCE_STATE_LOCK_MISSING", "missing external_pg_lock_state")
    _validate_external_pg_lock_state(document["external_pg_lock_state"])
    return document


def write_fence_state(authority_root, document, *, mode=ARCHIVE_MODE, fsync_parent=_fsync_dir):
    validate_fence_state(document)
    path = fence_state_path(authority_root)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    return write_private_file(path, payload, mode=mode, fsync_parent=fsync_parent)


def read_fence_state(authority_root):
    root = Path(authority_root)
    manifest = _manifest_module()
    if manifest.manifest_sync_pending(manifest.manifest_path(root)) or (root / manifest.PENDING_SYNC_NAME).exists():
        raise BackupError(
            "FENCE_STATE_SYNC_PENDING",
            "manifest publication still needs directory reconciliation before a fence read",
        )
    if fence_sync_pending(root):
        raise BackupError(
            "FENCE_STATE_SYNC_PENDING",
            "fence publication still needs directory reconciliation before a normal recovery read",
        )
    path = fence_state_path(root)
    if path.is_symlink() or not path.is_file():
        raise BackupError("FENCE_STATE_MISSING", "no regular %s under the authority root" % FENCE_STATE_NAME)
    if mode_of(path) != ARCHIVE_MODE:
        raise BackupError("FENCE_STATE_CORRUPT", "fence state must remain a private 0600 regular file")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise BackupError("FENCE_STATE_CORRUPT", str(exc)) from exc
    return validate_fence_state(document)


def gate_state():
    """Which CLI entries are open in this snapshot."""
    return {"backup": BACKUP_CLI_OPEN, "backup verify": BACKUP_VERIFY_CLI_OPEN, "restore": RESTORE_CLI_OPEN}


def gate_refusal_code(entry):
    """Refusal code for a CLI entry that is still closed, else ``None``."""
    if entry == "backup":
        return None if BACKUP_CLI_OPEN else "BACKUP_NOT_YET_ENABLED"
    if entry == "backup verify":
        return None if BACKUP_VERIFY_CLI_OPEN else "BACKUP_VERIFY_NOT_YET_ENABLED"
    if entry == "restore":
        return None if RESTORE_CLI_OPEN else "RESTORE_NOT_YET_ENABLED"
    raise BackupError("UNKNOWN_BACKUP_ENTRY", "unknown backup entry %r" % entry)


def _load_sibling(name):
    """Import a sibling module when this file is executed as a script."""
    package = __package__
    if package:
        return import_module("%s.%s" % (package, name))
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    return import_module(name)


def _manifest_module():
    try:
        from . import manifest as module
    except ImportError:
        module = _load_sibling("manifest")
    return module


def _check_local_state(manifest, manifest_path, op, authority_root, project):
    """Reject invalid local evidence before contacting the daemon."""
    document, root = manifest._normalize_manifest_arg(manifest_path, authority_root)
    if not document:
        if not project:
            raise BackupError("AUTHORITY_CONFLICT", "project is required")
        return
    manifest.validate_manifest(document)
    if project and document.get("project") != project:
        raise BackupError("AUTHORITY_CONFLICT", "manifest project mismatch")
    allowed, code = manifest._op_state_allowed(document, op)
    if not allowed:
        raise BackupError(code, "manifest state blocks %s" % op)


def preflight_gate(manifest_path, authority_root=None, *, docker=None, project=None, op=BACKUP_OP, environ=None, expected_tx=None):
    """Canonical (2): operation-indexed authority inspection, read-only.

    The operation/state decision is made before any Docker call. If it admits
    the operation and a driver was supplied, a second read-only inspection also
    verifies residual tags and both authority anchors. Authority failures never
    leak as a different exception family.
    """
    manifest = _manifest_module()
    try:
        _check_local_state(manifest, manifest_path, op, authority_root, project)
        if docker is None:
            raise BackupError("DOCKER_DRIVER_REQUIRED", "full authority inspection needs a Docker driver")
        info = manifest.inspect_local_write_authority(
            manifest_path, op, read_only=True, docker=ManifestDockerAdapter(docker), authority_root=authority_root,
            project=project, environ=environ, expected_tx=expected_tx
        )
    except BackupError:
        raise
    except (manifest.AuthorityError, manifest.ManifestError) as exc:
        raise BackupError(exc.code, exc.message) from exc
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise BackupError(
            error.get("code") or "WRITE_AUTHORITY_REFUSED",
            error.get("message") or "write authority refused the backup operation",
        )
    return info


EXTERNAL_PG_CHECKS = (
    (
        "createrole",
        "SELECT rolcreaterole AS ok FROM pg_roles WHERE rolname = current_user",
        "EXTERNAL_PG_NO_CREATEROLE",
    ),
    (
        "signal_backend",
        "SELECT CASE WHEN current_setting('server_version_num')::int >= 160000 "
        "THEN pg_has_role(current_user, 'pg_signal_backend', 'USAGE') "
        "ELSE pg_has_role(current_user, 'pg_signal_backend', 'MEMBER') END AS ok",
        "EXTERNAL_PG_NO_SIGNAL_BACKEND",
    ),
)

# REVOKE CONNECT is possible only for the database owner. A grant option on
# CONNECT does not let a non-owner remove the owner's grants to PUBLIC or to
# the managed role.
REVOKE_CONNECT_SQL = (
    "SELECT d.datname, (pg_get_userbyid(d.datdba) = current_user) AS ok "
    "FROM pg_database d WHERE d.datname = ANY(%s) ORDER BY d.datname"
)

# Sharing is effective membership, not the role-level rolinherit flag.
# PostgreSQL 16+ decides inheritance per grant; pg_has_role(..., 'USAGE')
# follows that grant. Every managed role needs an ADMIN OPTION edge from
# current_user that does not confer USAGE, and current_user itself must not
# be one of the managed identities.
SHARED_ROLE_SQL = (
    "WITH managed_role_names(name) AS (SELECT unnest(%s::text[])), "
    "managed_db_names(name) AS (SELECT unnest(%s::text[])), evidence AS ("
    "SELECT r.rolname AS role, m2.rolname AS member, 'membership' AS kind "
    "FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles m2 ON m2.oid = m.member "
    "WHERE r.rolname IN (SELECT name FROM managed_role_names) "
    "AND m2.rolname NOT IN (SELECT name FROM managed_role_names) "
    "AND NOT (m2.rolname = current_user AND m.admin_option "
    "AND NOT pg_has_role(m2.oid, r.oid, 'USAGE')) "
    "UNION SELECT name, current_user, 'admin_coverage' FROM managed_role_names "
    "WHERE NOT EXISTS (SELECT 1 FROM pg_auth_members m "
    "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles m2 ON m2.oid = m.member "
    "WHERE r.rolname = managed_role_names.name AND m2.rolname = current_user "
    "AND m.admin_option AND NOT pg_has_role(m2.oid, r.oid, 'USAGE')) "
    "UNION SELECT current_user, current_user, 'control_overlap' FROM managed_role_names "
    "WHERE name = current_user "
    "UNION SELECT r.rolname, parent.rolname, 'reverse_membership' "
    "FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member JOIN pg_roles parent ON parent.oid = m.roleid "
    "WHERE r.rolname IN (SELECT name FROM managed_role_names) "
    "AND parent.rolname NOT IN (SELECT name FROM managed_role_names) "
    "UNION SELECT r.rolname, d.datname, 'database_acl' FROM pg_roles r "
    "JOIN pg_database d ON d.datname NOT IN (SELECT name FROM managed_db_names) "
    "JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a ON a.grantee = r.oid "
    "WHERE r.rolname IN (SELECT name FROM managed_role_names) "
    "UNION SELECT r.rolname, d.datname, 'pg_shdepend' FROM pg_roles r "
    "JOIN pg_shdepend s ON s.refclassid = 'pg_authid'::regclass AND s.refobjid = r.oid "
    "JOIN pg_database d ON d.oid = s.dbid "
    "WHERE r.rolname IN (SELECT name FROM managed_role_names) "
    "AND d.datname NOT IN (SELECT name FROM managed_db_names) "
    "UNION SELECT pg_get_userbyid(d.datdba), d.datname, 'database_owner' FROM pg_database d "
    "WHERE d.datname NOT IN (SELECT name FROM managed_db_names) "
    "AND pg_get_userbyid(d.datdba) IN (SELECT name FROM managed_role_names)) "
    "SELECT DISTINCT role, member, kind FROM evidence ORDER BY role, member, kind"
)
ROLE_SESSION_SQL = (
    "SELECT DISTINCT a.usename, a.datname FROM pg_stat_activity a "
    "JOIN pg_roles r ON r.rolname = ANY(%s) AND pg_has_role(a.usename, r.rolname, 'USAGE') "
    "WHERE a.datname IS NOT NULL AND NOT (a.datname = ANY(%s)) "
    "AND NOT (EXISTS (SELECT 1 FROM pg_roles su WHERE su.rolname = a.usename AND su.rolsuper) "
    "AND NOT (a.usename = ANY(%s))) ORDER BY a.usename, a.datname"
)
TARGET_CONNECT_SQL = (
    "SELECT d.datname, pg_get_userbyid(d.datdba) AS owner, "
    "CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee, "
    "a.privilege_type AS privilege "
    "FROM pg_database d "
    "LEFT JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a ON true "
    "WHERE d.datname = ANY(%s) ORDER BY d.datname, grantee, privilege"
)
DB_PREIMAGE_SQL = (
    "SELECT d.datname, d.datacl AS acl, "
    "COALESCE((SELECT jsonb_agg(jsonb_build_object('role', CASE WHEN s.setrole = 0 THEN 'ALL' "
    "ELSE pg_get_userbyid(s.setrole) END, 'settings', s.setconfig, 'setdatabase', s.setdatabase::bigint) "
    "ORDER BY s.setdatabase, s.setrole) "
    "FROM pg_db_role_setting s WHERE s.setdatabase = d.oid), '[]'::jsonb) AS settings "
    "FROM pg_database d WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
ROLE_PREIMAGE_SQL = (
    "SELECT r.rolname AS role, r.rolconnlimit AS connlimit FROM pg_roles r "
    "WHERE r.rolname = ANY(%s) OR r.rolname = current_user ORDER BY r.rolname"
)
SCHEMA_TABLE_ACL_SQL = (
    "SELECT current_database() AS datname, current_user AS role, n.nspname AS schema_name, "
    "c.relname AS table_name, c.relkind AS kind, n.nspacl AS schema_acl, c.relacl AS table_acl "
    "FROM pg_namespace n LEFT JOIN pg_class c ON c.relnamespace = n.oid AND c.relkind IN ('r','p','v','m','f','S') "
    "WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_' "
    "ORDER BY n.nspname, c.relname NULLS FIRST"
)
IDENTITY_SQL = "SELECT current_user AS role, current_database() AS datname"
ROLE_PRIVS_SQL = (
    "SELECT r.rolname AS role, r.rolsuper, r.rolinherit, r.rolcreaterole, r.rolcreatedb, "
    "r.rolcanlogin, r.rolreplication, r.rolbypassrls, r.rolconnlimit FROM pg_roles r "
    "WHERE r.rolname = ANY(%s) OR r.rolname = current_user ORDER BY r.rolname"
)
DB_GUC_SQL = (
    "SELECT d.datname, COALESCE(s.setconfig, ARRAY[]::text[]) AS gucs FROM pg_database d "
    "LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0 "
    "WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
DB_CONNLIMIT_SQL = (
    "SELECT d.datname, d.datconnlimit AS connlimit FROM pg_database d "
    "WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
DEFAULT_ACL_SQL = (
    "SELECT pg_get_userbyid(a.defaclrole) AS role, n.nspname AS schema_name, "
    "a.defaclobjtype AS objtype, a.defaclacl AS acl FROM pg_default_acl a "
    "LEFT JOIN pg_namespace n ON n.oid = a.defaclnamespace "
    "WHERE pg_get_userbyid(a.defaclrole) = ANY(%s) OR pg_get_userbyid(a.defaclrole) = current_user "
    "ORDER BY role, schema_name, objtype"
)
MEMBERSHIP_SQL = (
    "SELECT r.rolname AS role, m2.rolname AS member, m.admin_option AS admin_option, "
    "CASE WHEN current_setting('server_version_num')::int >= 160000 THEN m.inherit_option "
    "ELSE m2.rolinherit END AS inherit_option FROM pg_auth_members m "
    "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles m2 ON m2.oid = m.member "
    "WHERE r.rolname = ANY(%s) OR m2.rolname = ANY(%s) ORDER BY role, member"
)


def _rows(rows):
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise BackupError("EXTERNAL_PG_CATALOG_UNREADABLE", "catalog query did not return a list of row objects")
    return rows


def _query(pg, sql, params=()):
    try:
        rows = pg.query(sql, params)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("EXTERNAL_PG_CATALOG_UNREADABLE", str(exc)) from exc
    return _rows(rows)


def _read_database(pg, database, sql, params=()):
    """Read `sql` on an explicit database connection and prove that connection."""
    reader = getattr(pg, "read", None)
    if not callable(reader):
        raise BackupError(
            "EXTERNAL_PG_DRIVER_REQUIRED",
            "external PG driver must implement read(database, sql, params)",
        )
    try:
        rows = reader(database, sql, params)
        identity = reader(database, IDENTITY_SQL, ())
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("EXTERNAL_PG_CATALOG_UNREADABLE", str(exc)) from exc
    rows = _rows(rows)
    identity = _rows(identity)
    if len(identity) != 1 or identity[0].get("datname") != database or not identity[0].get("role"):
        raise BackupError(
            "EXTERNAL_PG_PREIMAGE_INCOMPLETE",
            "per-database read is not connected to %s" % database,
        )
    return rows, identity[0]["role"]


def _typed_catalog_row(row):
    """Normalise driver-dependent catalog types before validation.

    `aclitem[]` arrives as array text from psycopg, and an OID inside a jsonb
    document is a JSON string on a real server.
    """
    typed = dict(row)
    for key in ("acl", "schema_acl", "table_acl"):
        if isinstance(typed.get(key), str):
            typed[key] = _parse_acl_text(typed[key])
    if isinstance(typed.get("settings"), list):
        settings = []
        for item in typed["settings"]:
            if isinstance(item, dict) and isinstance(item.get("setdatabase"), str) and item["setdatabase"].isdigit():
                item = dict(item, setdatabase=int(item["setdatabase"]))
            settings.append(item)
        typed["settings"] = settings
    return typed


def _scope(values, code):
    values = list(values)
    if not values or any(not isinstance(value, str) or not value for value in values) or len(set(values)) != len(values):
        raise BackupError(code, "managed database and role scopes must be non-empty and unique")
    return values


def capture_external_pg_preimage(pg, managed_dbs, managed_roles, maintenance_db=None):
    """Sample and validate every recovery preimage before a prepared fence."""
    databases = {}
    for row in _query(pg, DB_PREIMAGE_SQL, (managed_dbs,)):
        databases[row.get("datname")] = row
    if set(databases) != set(managed_dbs):
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "database ACL preimage does not cover managed_dbs")
    acl = {}
    settings = {}
    for db in managed_dbs:
        row = _typed_catalog_row(databases[db])
        if not _acl_value_ok(row.get("acl")) or (isinstance(row.get("acl"), list) and not row["acl"]):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "incomplete database preimage for %s" % db)
        if "acl" not in row or not _settings_rows_ok(row.get("settings")):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "incomplete database preimage for %s" % db)
        acl[db] = row["acl"]
        settings[db] = row["settings"]
    identity = _query(pg, IDENTITY_SQL, ())
    if len(identity) != 1 or not isinstance(identity[0].get("role"), str) or not identity[0]["role"]:
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "cannot read current_user")
    control_role = identity[0]["role"]
    if maintenance_db is not None:
        # Bind the claimed maintenance database to this very connection: the
        # fence must not be prepared from inside the scope it will fence.
        if identity[0].get("datname") != maintenance_db:
            raise BackupError(
                "EXTERNAL_PG_MAINTENANCE_SCOPE",
                "connection database %r is not the claimed maintenance database %r"
                % (identity[0].get("datname"), maintenance_db),
            )
    if control_role in managed_roles:
        raise BackupError("EXTERNAL_PG_SHARED_ROLE", "control identity overlaps a managed role")
    limits = {}
    for row in _query(pg, ROLE_PREIMAGE_SQL, (managed_roles,)):
        role = row.get("role")
        limit = row.get("connlimit")
        if not isinstance(role, str) or not role or not isinstance(limit, int) or isinstance(limit, bool):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "invalid role connection-limit preimage")
        limits[role] = limit
    if control_role not in limits or not set(managed_roles) <= set(limits):
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "role connection-limit preimage is incomplete")
    objects = {}
    for db in managed_dbs:
        rows, _role = _read_database(pg, db, SCHEMA_TABLE_ACL_SQL, ())
        rows = [_typed_catalog_row(row) for row in rows]
        if not rows or any(not _object_row_ok(row, db) for row in rows):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "schema/table ACL preimage is incomplete for %s" % db)
        objects[db] = rows
    expected_roles = set(managed_roles) | {control_role}
    privs = {}
    for row in _query(pg, ROLE_PRIVS_SQL, (managed_roles,)):
        role = row.get("role")
        record = {
            "rolsuper": row.get("rolsuper"),
            "rolinherit": row.get("rolinherit"),
            "rolcreaterole": row.get("rolcreaterole"),
            "rolcreatedb": row.get("rolcreatedb"),
            "rolcanlogin": row.get("rolcanlogin"),
            "rolreplication": row.get("rolreplication"),
            "rolbypassrls": row.get("rolbypassrls"),
            "rolconnlimit": row.get("rolconnlimit"),
        }
        if not isinstance(role, str) or not role or not _role_privs_ok(record):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "invalid role privilege preimage")
        privs[role] = record
    if set(privs) != expected_roles:
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "role privilege preimage does not cover the persisted role scope")
    gucs = {db: [] for db in managed_dbs}
    for row in _query(pg, DB_GUC_SQL, (managed_dbs,)):
        db = row.get("datname")
        values = row.get("gucs")
        if db not in gucs or not isinstance(values, list) or any(not isinstance(item, str) for item in values):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "database GUC preimage is incomplete")
        gucs[db] = list(values)
    if set(gucs) != set(managed_dbs):
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "database GUC preimage does not cover managed_dbs")
    connlimits = {}
    for row in _query(pg, DB_CONNLIMIT_SQL, (managed_dbs,)):
        db = row.get("datname")
        limit = row.get("connlimit")
        if db not in managed_dbs or not isinstance(limit, int) or isinstance(limit, bool):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "database connection-limit preimage is incomplete")
        connlimits[db] = limit
    if set(connlimits) != set(managed_dbs):
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "database connection-limit preimage does not cover managed_dbs")
    default_acl = {role: [] for role in expected_roles}
    for row in _query(pg, DEFAULT_ACL_SQL, (sorted(expected_roles),)):
        row = _typed_catalog_row(row)
        role = row.get("role")
        if role not in default_acl or not _default_acl_row_ok(row):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "default ACL preimage is incomplete")
        default_acl[role].append(
            {
                "role": role,
                "schema_name": row.get("schema_name"),
                "objtype": row.get("objtype"),
                "acl": row.get("acl"),
            }
        )
    memberships = []
    for row in _query(pg, MEMBERSHIP_SQL, (managed_roles, managed_roles)):
        if not _membership_row_ok(row):
            raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "role membership preimage is incomplete")
        memberships.append(
            {
                "role": row["role"],
                "member": row["member"],
                "admin_option": row["admin_option"],
                "inherit_option": row.get("inherit_option"),
            }
        )
    state = {
        "topology": "external",
        "mechanism": "revoke_connect",
        "lock_phase": "unmodified",
        "apply_order": list(managed_dbs),
        "managed_roles": list(managed_roles),
        "control_role": control_role,
        "orig_managed_db_acl": acl,
        "orig_managed_db_settings": settings,
        "orig_datacl": {db: (None if value is None else list(value)) for db, value in acl.items()},
        "orig_schema_table_acl": objects,
        "orig_role_privs": privs,
        "orig_db_gucs": gucs,
        "orig_connlimit": connlimits,
        "orig_default_acl": default_acl,
        "orig_role_memberships": memberships,
        "orig_db_settings": {db: [dict(row) for row in rows] for db, rows in settings.items()},
        "orig_role_connlimits": limits,
    }
    try:
        return _validate_external_pg_lock_state(state)
    except BackupError as exc:
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", exc.message) from exc


def _control_roles(pg, managed_roles, control_roles=None):
    identity = _query(pg, IDENTITY_SQL, ())
    if len(identity) != 1 or not isinstance(identity[0].get("role"), str) or not identity[0]["role"]:
        raise BackupError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "cannot read current_user")
    control = identity[0]["role"]
    roles = [control] if control_roles is None else list(control_roles)
    if control not in roles:
        roles.insert(0, control)
    roles = _scope(roles, "EXTERNAL_PG_ROLES_EMPTY")
    if set(roles) & set(managed_roles):
        raise BackupError("EXTERNAL_PG_SHARED_ROLE", "control identity overlaps a managed role")
    return control, roles


def _target_connect_ok(rows, managed_dbs, managed_roles, control_roles):
    by_db = {db: [] for db in managed_dbs}
    for row in rows:
        db = row.get("datname")
        if db in by_db:
            by_db[db].append(row)
    allowed = set(managed_roles) | set(control_roles) | {"PUBLIC"}
    for db in managed_dbs:
        grants = by_db[db]
        if not grants:
            return False
        owners = {row.get("owner") for row in grants}
        if len(owners) != 1 or not next(iter(owners)):
            return False
        owner = next(iter(owners))
        allowed_db = allowed | {owner}
        direct = {
            row.get("grantee")
            for row in grants
            if row.get("privilege") == "CONNECT" and isinstance(row.get("grantee"), str)
        }
        if any(role not in direct and role != owner for role in control_roles):
            return False
        for row in grants:
            if row.get("privilege") != "CONNECT":
                continue
            grantee = row.get("grantee")
            if grantee not in allowed_db:
                return False
    return True


def external_pg_preflight(pg, managed_dbs, managed_roles, maintenance_db, *, control_roles=None):
    """Canonical (2): read-only external-PG authority and preimage sampling."""
    managed_dbs = _scope(managed_dbs, "EXTERNAL_PG_DBS_EMPTY")
    managed_roles = _scope(managed_roles, "EXTERNAL_PG_ROLES_EMPTY")
    if not isinstance(maintenance_db, str) or not maintenance_db or maintenance_db in managed_dbs:
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "maintenance database must be outside managed databases")
    checks = []

    def record(name, sql, ok, code, rows):
        checks.append({"name": name, "sql": sql, "ok": bool(ok), "code": None if ok else code, "rows": rows})

    for name, sql, code in EXTERNAL_PG_CHECKS:
        rows = _query(pg, sql, ())
        ok = len(rows) == 1 and rows[0].get("ok") is True
        record(name, sql, ok, code, rows)
    rows = _query(pg, REVOKE_CONNECT_SQL, (managed_dbs,))
    by_db = {row.get("datname"): row.get("ok") is True for row in rows}
    ok = all(by_db.get(db, False) for db in managed_dbs)
    record("revoke_connect", REVOKE_CONNECT_SQL, ok, "EXTERNAL_PG_REVOKE_CONNECT_UNAVAILABLE", rows)
    _control, admitted_control = _control_roles(pg, managed_roles, control_roles)
    rows = _query(pg, TARGET_CONNECT_SQL, (managed_dbs,))
    record(
        "target_connect",
        TARGET_CONNECT_SQL,
        _target_connect_ok(rows, managed_dbs, managed_roles, admitted_control),
        "EXTERNAL_PG_TARGET_CONNECT_INVALID",
        rows,
    )
    rows = _query(pg, SHARED_ROLE_SQL, (managed_roles, managed_dbs))
    record("non_shared_roles", SHARED_ROLE_SQL, not rows, "EXTERNAL_PG_SHARED_ROLE", rows)
    rows = _query(pg, ROLE_SESSION_SQL, (managed_roles, managed_dbs, managed_roles))
    record("role_sessions", ROLE_SESSION_SQL, not rows, "EXTERNAL_PG_ROLE_SESSION_OUTSIDE", rows)
    report = {"ok": all(check["ok"] for check in checks), "checks": checks, "maintenance_db": maintenance_db}
    if report["ok"]:
        state = capture_external_pg_preimage(pg, managed_dbs, managed_roles, maintenance_db=maintenance_db)
        # Closing sample: exclusive-use evidence is re-read after the preimage
        # reads, so a session or membership that appeared mid-sampling is drift.
        rows = _query(pg, TARGET_CONNECT_SQL, (managed_dbs,))
        record(
            "target_connect_post",
            TARGET_CONNECT_SQL,
            _target_connect_ok(rows, managed_dbs, managed_roles, admitted_control),
            "EXTERNAL_PG_TARGET_CONNECT_INVALID",
            rows,
        )
        rows = _query(pg, SHARED_ROLE_SQL, (managed_roles, managed_dbs))
        record("non_shared_roles_post", SHARED_ROLE_SQL, not rows, "EXTERNAL_PG_SHARED_ROLE", rows)
        rows = _query(pg, ROLE_SESSION_SQL, (managed_roles, managed_dbs, managed_roles))
        record("role_sessions_post", ROLE_SESSION_SQL, not rows, "EXTERNAL_PG_ROLE_SESSION_OUTSIDE", rows)
        report["ok"] = all(check["ok"] for check in checks)
        if report["ok"]:
            report["external_pg_lock_state"] = state
    return report


def canonical_preflight(
    manifest_path,
    pg,
    managed_dbs,
    managed_roles,
    maintenance_db,
    *,
    authority_root=None,
    docker=None,
    external_pg=True,
    project=None,
    environ=None,
):
    """Canonical (1)-(2): residual/authority gate and all read-only prechecks.

    `project` is forwarded to both authority inspections so a legacy or
    schema-0 site with a claim intent can be admitted. Adoption itself is
    Canonical (3) and does not run here. Prepared persistence is (4), and
    rollback tags plus rollback-compose-<tx_id>.yml are (5).
    """
    authority = preflight_gate(
        manifest_path, authority_root=authority_root, docker=docker, project=project, environ=environ
    )
    if external_pg:
        if pg is None:
            raise BackupError("EXTERNAL_PG_DRIVER_REQUIRED", "external PG preflight requires a catalog driver")
        report = external_pg_preflight(pg, managed_dbs, managed_roles, maintenance_db)
        if not report["ok"]:
            failed = [check for check in report["checks"] if not check["ok"]]
            raise BackupError(failed[0]["code"], "external PG preflight refused: %s" % failed[0]["name"])
        lock_state = report["external_pg_lock_state"]
    else:
        if pg is not None or list(managed_dbs) or list(managed_roles) or maintenance_db:
            raise BackupError("INTERNAL_PG_SCOPE_CONFLICT", "internal PG must not use an external scope or driver")
        report = {"ok": True, "checks": [], "maintenance_db": None}
        lock_state = internal_pg_lock_state()
    return {
        "authority": authority,
        "external_pg": report,
        "external_pg_lock_state": lock_state,
        "ok": True,
        "committed": False,
        "managed_dbs": list(managed_dbs),
        "managed_roles": list(managed_roles),
    }



def prepare_backup_fence(
    manifest_path,
    authority_root,
    document,
    *,
    docker=None,
    project=None,
):
    """Canonical (4): re-check authority under the root lock, then publish."""
    if docker is None:
        raise BackupError(
            "DOCKER_DRIVER_REQUIRED",
            "prepared fence publication requires a Docker driver for full authority inspection",
        )
    validate_fence_state(document)
    root = Path(authority_root)
    ensure_private_dir(root)
    lock_path = root / ".lock"
    if lock_path.is_symlink():
        raise BackupError("UNSAFE_PATH", "authority lock must not be a symlink: %s" % lock_path)
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
    handle = os.open(str(lock_path), flags, ARCHIVE_MODE)
    try:
        os.fchmod(handle, ARCHIVE_MODE)
        fcntl.flock(handle, fcntl.LOCK_EX)
        refuse_residual_backup_artifacts(root, docker=docker, project=project)
        preflight_gate(manifest_path, authority_root=root, docker=docker, project=project)
        return write_fence_state_exclusive(root, document)
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)


# ---------------------------------------------------------------------------
# DL-129: exclusive fence publication, residual guards, pre-stop rollback
# pins, fixed rollback Compose, and the recorded-CID three-field stop barrier.
# Docker calls use the production variadic contract: docker.run(*argv).
# ---------------------------------------------------------------------------


def rollback_tag_for(project, service, tx_id):
    """The one project/service/transaction rollback tag used by every writer."""
    return "mega2-rollback/%s/%s:%s" % (project, service, tx_id)


def barrier_fields(raw):
    state = raw.get("State") or {}
    policy = (raw.get("HostConfig") or {}).get("RestartPolicy") or {}
    return {
        "running": state.get("Running"),
        "restart_policy": policy.get("Name"),
        "status": state.get("Status"),
    }


def _docker_run(docker, *args, **kwargs):
    """Support both Docker driver conventions without retrying a mutation."""
    if len(args) == 1 and isinstance(args[0], (tuple, list)):
        args = args[0]
    argv = [str(arg) for arg in args]
    params = inspect.signature(docker.run).parameters.values()
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return docker.run(*argv, **kwargs)
    return docker.run(argv, **kwargs)


def publish_exclusive(path, payload, *, mode=ARCHIVE_MODE, fsync_parent=_fsync_dir, durable_marker=False):
    """Publish with `os.link`: an existing path or symlink is a residual, never overwritten.

    Fence publication keeps the DL-19 sync-pending marker around the link. A
    parent-directory sync failure after the link leaves the fence and the
    marker in place and raises ``FENCE_STATE_SYNC_PENDING``.
    """
    if mode != ARCHIVE_MODE:
        raise BackupError("UNSAFE_FILE_MODE", "backup fence files must use mode 0600")
    path = Path(path)
    ensure_private_dir(path.parent)
    if durable_marker and fence_sync_marker(path).exists():
        raise BackupError(
            "FENCE_STATE_SYNC_PENDING",
            "an earlier fence publication still needs directory reconciliation",
        )
    if os.path.lexists(path):
        raise BackupError("RESIDUAL_FENCE_STATE", "refusing to overwrite residual artifact: %s" % path)
    data = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    staged = None
    handle = None
    marker = None
    linked = False
    for _attempt in range(16):
        candidate = path.parent / (".%s.%s.tmp" % (path.name, secrets.token_hex(8)))
        try:
            handle = os.open(str(candidate), flags, mode)
        except FileExistsError:
            continue
        staged = candidate
        break
    if staged is None or handle is None:
        raise BackupError("UNSAFE_PATH", "cannot stage an exclusive artifact for %s" % path)
    try:
        view = memoryview(data)
        while view:
            written = os.write(handle, view)
            if written <= 0:
                raise OSError("short artifact write")
            view = view[written:]
        os.fsync(handle)
        os.close(handle)
        handle = None
        os.chmod(staged, mode)
        if durable_marker:
            marker = _write_sync_marker(path)
        try:
            os.link(str(staged), str(path))
            linked = True
        except FileExistsError as exc:
            raise BackupError("RESIDUAL_FENCE_STATE", "artifact appeared before publication: %s" % path) from exc
        try:
            fsync_parent(path.parent)
        except OSError as exc:
            if durable_marker:
                raise BackupError(
                    "FENCE_STATE_SYNC_PENDING",
                    "parent directory sync failed after link; reconcile before re-entry",
                ) from exc
            raise BackupError(
                "FENCE_COMPOSE_DRIFT",
                "parent directory sync failed after publishing %s" % path.name,
            ) from exc
        if durable_marker:
            _remove_sync_marker(path, fsync_parent)
    finally:
        if handle is not None:
            os.close(handle)
        if staged is not None:
            try:
                staged.unlink()
            except OSError:
                pass
        if marker is not None and not linked:
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
    return path


def write_fence_state_exclusive(authority_root, document, *, fsync_parent=_fsync_dir):
    """Validate then publish `backup-fence-state.json` exactly once."""
    validate_fence_state(document)
    path = fence_state_path(authority_root)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    return publish_exclusive(path, payload, fsync_parent=fsync_parent, durable_marker=True)


_RESIDUAL_FENCE_GLOBS = ("*-fence-state.json", "candidate-compose-*.yml", "rollback-compose-*.yml")


def _residual_rollback_tags(docker, project):
    if docker is None:
        return []
    rc, out, err = _docker_run(docker, "image", "ls", "--format", "{{.Repository}}:{{.Tag}}")
    if rc != 0:
        raise BackupError(
            "RESIDUAL_FENCE_STATE",
            "cannot enumerate rollback tags: %s" % str(err).strip(),
        )
    prefix = "mega2-rollback/%s/" % project
    return sorted(
        line.strip() for line in str(out).splitlines()
        if line.strip().startswith(prefix) and not line.strip().endswith(":<none>")
    )


def refuse_residual_backup_artifacts(authority_root, *, docker=None, project=None):
    """Refuse leftover fence files, candidate/rollback Compose files and this project's tags."""
    root = Path(authority_root)
    residual = []
    for pattern in _RESIDUAL_FENCE_GLOBS:
        for path in sorted(root.glob(pattern)):
            if os.path.lexists(path):
                residual.append(path.name)
    residual.extend(_residual_rollback_tags(docker, project or "mega2"))
    if residual:
        raise BackupError("RESIDUAL_FENCE_STATE", "residual backup artifacts: %s" % ",".join(residual))
    return {"residual": []}


def _inspect_json(docker, args, code):
    rc, out, err = _docker_run(docker, *args)
    if rc != 0:
        raise BackupError(code, "%s failed: %s" % (" ".join(args), str(err).strip()))
    try:
        payload = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise BackupError(code, "%s returned invalid JSON" % " ".join(args)) from exc
    raw = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(raw, dict):
        raise BackupError(code, "%s returned no object" % " ".join(args))
    return raw


def _image_tag_state(docker, tag, image_id):
    """Return 'absent', 'pinned', or raise. Only `no such image` proves absence."""
    rc, out, err = _docker_run(docker, "image", "inspect", tag)
    if rc == 0:
        try:
            payload = json.loads(out)
        except (TypeError, ValueError) as exc:
            raise BackupError(
                "ROLLBACK_IMAGE_LOOKUP_FAILED", "image inspect for %s returned invalid JSON" % tag,
            ) from exc
        raw = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(raw, dict):
            raise BackupError("ROLLBACK_IMAGE_LOOKUP_FAILED", "image inspect for %s returned no object" % tag)
        found = str(raw.get("Id") or "")
        if found == str(image_id):
            return "pinned"
        raise BackupError("ROLLBACK_TAG_OCCUPIED", "rollback tag already exists: %s" % tag)
    evidence = (str(out) + " " + str(err)).lower()
    if "no such image" in evidence:
        return "absent"
    raise BackupError(
        "ROLLBACK_IMAGE_LOOKUP_FAILED",
        "image lookup for %s was inconclusive: %s" % (tag, str(err).strip()),
    )


def _require_container_image(docker, snapshot):
    cid = str(snapshot.get("cid") or "")
    if not cid:
        raise BackupError("FENCE_STATE_TX_INVALID", "present service has no recorded container id")
    raw = _inspect_json(docker, ("inspect", cid), "ROLLBACK_IMAGE_LOOKUP_FAILED")
    if str(raw.get("Id") or "") != cid:
        raise BackupError("ROLLBACK_IMAGE_LOOKUP_FAILED", "inspect returned a different container for %s" % cid)
    if str(raw.get("Image") or "") != str(snapshot.get("image_id") or ""):
        raise BackupError(
            "ROLLBACK_IMAGE_MISMATCH",
            "live container %s does not run the recorded rollback image" % snapshot.get("service"),
        )
    return raw


def _read_private_regular(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise BackupError("FENCE_COMPOSE_DRIFT", "rollback Compose must be a private regular file: %s" % path)
    if mode_of(path) != ARCHIVE_MODE:
        raise BackupError("FENCE_COMPOSE_DRIFT", "rollback Compose must remain mode 0600: %s" % path)
    handle = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        chunks = []
        while True:
            block = os.read(handle, 65536)
            if not block:
                break
            chunks.append(block)
    finally:
        os.close(handle)
    return b"".join(chunks)


def _rollback_compose_bytes(document):
    tx_id = document["tx_id"]
    lines = ["# fixed before the stop window; every image is a rollback tag", "services:"]
    for name in sorted(document["services"]):
        snapshot = document["services"][name]
        if not snapshot.get("existed"):
            continue
        tag = snapshot.get("rollback_tag") or ""
        if not tag or ":latest" in tag:
            raise BackupError("SHARED_LATEST_MUTATION", "service %s has no immutable rollback tag" % name)
        lines.append("  %s:" % name)
        lines.append("    image: %s" % tag)
        lines.append("    pull_policy: never")
    return ("\n".join(lines) + "\n").encode("utf-8")


def write_rollback_compose(authority_root, document, tx_id=None, project=None):
    """Write the fixed `rollback-compose-<tx_id>.yml` before any stop; drift refuses."""
    validate_fence_state(document)
    explicit_tx = tx_id is not None
    if tx_id is not None and tx_id != document["tx_id"]:
        raise BackupError("FENCE_STATE_TX_INVALID")
    tx_id = document["tx_id"]
    path = Path(authority_root) / (ROLLBACK_COMPOSE_PREFIX + tx_id + ".yml")
    payload = (render_rollback_compose(tx_id, document, project).encode() if explicit_tx else _rollback_compose_bytes(document))
    if os.path.lexists(path):
        existing = _read_private_regular(path)
        if existing != payload:
            raise BackupError("FENCE_COMPOSE_DRIFT", "existing rollback Compose differs: %s" % path)
        return path
    published = publish_exclusive(path, payload)
    if explicit_tx:
        document["rollback_compose_owned"] = True
    return published


def _require_durable_fence(authority_root, document):
    if authority_root is None:
        raise BackupError("FENCE_STATE_MISSING", "rollback preparation requires the authority root")
    stored = read_fence_state(authority_root)
    if stored.get("tx_id") != document.get("tx_id"):
        raise BackupError("FENCE_STATE_TX_INVALID", "durable fence tx_id does not match the prepared document")
    if stored.get("services") != document.get("services"):
        raise BackupError("FENCE_STATE_TX_INVALID", "durable fence services do not match the prepared document")
    return stored


def _present_services(document):
    present = []
    for name in sorted(document["services"]):
        snapshot = document["services"][name]
        if snapshot.get("existed") is True:
            present.append(name)
    if not present:
        raise BackupError("FENCE_STATE_EMPTY", "fence state has no present service to pin or stop")
    return present


def _drop_created_tags(docker, created):
    for tag, image_id in created:
        rc, out, err = _docker_run(docker, "image", "inspect", tag)
        if rc != 0:
            continue
        try:
            payload = json.loads(out)
        except (TypeError, ValueError):
            continue
        raw = payload[0] if isinstance(payload, list) and payload else payload
        if isinstance(raw, dict) and str(raw.get("Id") or "") == str(image_id):
            _docker_run(docker, "image", "rm", tag)


def prepare_pre_stop(docker, document, *, project, authority_root):
    """Validate every present service, then pin images and publish the fixed Compose."""
    if docker is None:
        raise BackupError("DOCKER_DRIVER_REQUIRED", "pre-stop rollback preparation needs a Docker driver")
    validate_fence_state(document)
    stored = _require_durable_fence(authority_root, document)
    tx_id = stored["tx_id"]
    present = _present_services(stored)
    planned = []
    for name in present:
        snapshot = stored["services"][name]
        expected = rollback_tag_for(project, name, tx_id)
        if snapshot.get("rollback_tag") != expected:
            raise BackupError(
                "FENCE_STATE_TX_INVALID",
                "service %s rollback tag %r does not match %r" % (name, snapshot.get("rollback_tag"), expected),
            )
        image_id = str(snapshot.get("image_id") or "")
        if not image_id or image_id.endswith(":latest"):
            raise BackupError("SHARED_LATEST_MUTATION", "service %s has no immutable image id" % name)
        _require_container_image(docker, snapshot)
        state = _image_tag_state(docker, expected, image_id)
        planned.append((name, expected, image_id, state))
    tags = {}
    created = []
    try:
        for name, expected, image_id, state in planned:
            if state == "pinned":
                tags[name] = expected
                continue
            rc, out, err = _docker_run(docker, "tag", image_id, expected)
            if rc != 0:
                raise BackupError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: %s" % (name, str(err).strip()))
            created.append((expected, image_id))
            tags[name] = expected
        compose = write_rollback_compose(authority_root, stored)
    except Exception:
        _drop_created_tags(docker, created)
        raise
    return {"tags": tags, "rollback_compose": str(compose), "compose": compose}


def _require_rollback_assets(docker, authority_root, document, project):
    path = Path(authority_root) / (ROLLBACK_COMPOSE_PREFIX + document["tx_id"] + ".yml")
    if not os.path.lexists(path):
        raise BackupError("ROLLBACK_NOT_FIXED", "fixed rollback Compose is missing before the stop barrier")
    existing = _read_private_regular(path)
    if existing != _rollback_compose_bytes(document):
        raise BackupError("ROLLBACK_NOT_FIXED", "fixed rollback Compose does not match the durable fence")
    for name in _present_services(document):
        snapshot = document["services"][name]
        tag = snapshot.get("rollback_tag") or rollback_tag_for(project, name, document["tx_id"])
        state = _image_tag_state(docker, tag, snapshot.get("image_id"))
        if state != "pinned":
            raise BackupError("ROLLBACK_NOT_FIXED", "rollback tag is not fixed for %s" % name)


def close_stop_barrier(docker, names, *, recorded_ids, fence_state=None, authority_root=None, project=None):
    """`update --restart=no` -> `stop` -> `inspect` by recorded cid, then re-inspect all."""
    if docker is None:
        raise BackupError("DOCKER_DRIVER_REQUIRED", "the stop barrier needs a Docker driver")
    if authority_root is None:
        raise BackupError("FENCE_STATE_MISSING", "the stop barrier requires the durable fence authority root")
    stored = read_fence_state(authority_root)
    if fence_state is not None and stored.get("tx_id") != fence_state.get("tx_id"):
        raise BackupError("FENCE_STATE_TX_INVALID", "fence tx_id changed before the stop barrier")
    present = _present_services(stored)
    requested = list(names or [])
    if sorted(requested) != present:
        raise BackupError(
            "BACKUP_BARRIER_OPEN",
            "stop barrier names must cover every present fence service",
        )
    recorded_ids = dict(recorded_ids or {})
    project = project or "mega2"
    _require_rollback_assets(docker, authority_root, stored, project)
    snapshots = stored["services"]
    for name in present:
        snapshot = snapshots.get(name) or {}
        _require_container_image(docker, snapshot)
        if recorded_ids.get(name) != snapshot.get("cid"):
            raise BackupError("BACKUP_BARRIER_ID_MISMATCH", "recorded container id changed for %s" % name)
    fields = {}
    for name in present:
        target = recorded_ids.get(name)
        if not target:
            raise BackupError("BACKUP_BARRIER_ID_MISMATCH", "no recorded container id for %s" % name)
        rc, out, err = _docker_run(docker, "update", "--restart=no", target)
        if rc != 0:
            raise BackupError("BACKUP_BARRIER_UPDATE_FAILED", "docker update failed for %s: %s" % (name, str(err).strip()))
        rc, out, err = _docker_run(docker, "stop", target)
        if rc != 0:
            raise BackupError("BACKUP_BARRIER_STOP_FAILED", "docker stop failed for %s: %s" % (name, str(err).strip()))
        raw = _inspect_json(docker, ("inspect", target), "BACKUP_BARRIER_INSPECT_FAILED")
        if str(raw.get("Id") or "") != str(target):
            raise BackupError("BACKUP_BARRIER_ID_MISMATCH", "inspect id mismatch for %s" % name)
        fields[name] = barrier_fields(raw)
    for name in present:
        target = recorded_ids[name]
        raw = _inspect_json(docker, ("inspect", target), "BACKUP_BARRIER_INSPECT_FAILED")
        if str(raw.get("Id") or "") != str(target):
            raise BackupError("BACKUP_BARRIER_ID_MISMATCH", "final inspect id mismatch for %s" % name)
        fields[name] = barrier_fields(raw)
    locked = {
        name: (state["running"] is False and state["restart_policy"] == "no" and state["status"] in STOPPED_STATES)
        for name, state in fields.items()
    }
    open_names = sorted(name for name, ok in locked.items() if not ok)
    if open_names:
        raise BackupError("BACKUP_BARRIER_OPEN", "stop barrier left open: %s" % ",".join(open_names))
    return {"fields": fields, "locked": locked, "open": open_names}


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["restore"]:
        return restore_cli(arguments)
    return cli(arguments)


RESIDUAL_FENCE_CODE = "RESIDUAL_FENCE_STATE"


PREPARE_LOCK_NAME = ".backup-prepare.lock"


_PREPARE_THREAD_LOCK = threading.Lock()


def _write_all(handle, data):
    """Write every byte. A zero-length write is a hard failure."""
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(handle, view[written:])
        if count <= 0:
            raise BackupError("SHORT_WRITE", "write made no progress")
        written += count
    return written


def _destination_is_occupied(path):
    """True when path exists, including a dangling symlink."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _docker_argv(docker, *args):
    """Call the repository Docker client, which takes ``run(*argv)``."""
    if len(args) == 1 and isinstance(args[0], (list, tuple)):
        args = tuple(args[0])
    return _docker_run(docker, *args)


def validate_tx_id(tx_id):
    """Refuse a transaction id that could escape the authority root or a tag."""
    if not isinstance(tx_id, str) or _TX_ID_RE.fullmatch(tx_id) is None or ".." in tx_id:
        raise BackupError("UNSAFE_IDENTIFIER", "tx_id must be a filename-safe token")
    return tx_id


def validate_name_token(value, label):
    if not isinstance(value, str) or _TX_ID_RE.fullmatch(value) is None or ".." in value:
        raise BackupError("UNSAFE_IDENTIFIER", "%s must be a filename-safe token" % label)
    return value


def refuse_residual_fence_state(authority_root):
    """A leftover fence state from an earlier run refuses to be overwritten."""
    path = fence_state_path(authority_root)
    if _destination_is_occupied(path):
        raise BackupError(
            RESIDUAL_FENCE_CODE,
            "residual %s blocks a new backup; reconcile it before retrying" % FENCE_STATE_NAME,
        )
    return path


def _residual_rollback_compose(authority_root):
    root = Path(authority_root)
    if not root.is_dir():
        return []
    found = []
    for path in root.iterdir():
        name = path.name
        if name.startswith(ROLLBACK_COMPOSE_PREFIX) and name.endswith(".yml"):
            found.append(name)
    return sorted(found)


def open_fence_state(authority_root, document, *, docker=None, project=None):
    """Write the fence state once; an existing file or symlink is never replaced."""
    validate_tx_id(document.get("tx_id"))
    refuse_residual_backup_artifacts(authority_root, docker=docker, project=project)
    return write_fence_state(authority_root, document)


def rollback_compose_name(tx_id):
    validate_tx_id(tx_id)
    return "%s%s.yml" % (ROLLBACK_COMPOSE_PREFIX, tx_id)


def rollback_compose_path(authority_root, tx_id):
    return Path(authority_root) / rollback_compose_name(tx_id)


def parse_rollback_compose(text):
    return {name: spec.get("image") for name, spec in _rollback_entries(text).items()}


def _rollback_entries(text):
    """Read the service -> image map out of the fixed rollback compose file."""
    services = {}
    current = None
    for line in text.splitlines():
        if line in ("volumes:", "networks:"):
            break
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            current = line.strip()[:-1]
            services.setdefault(current, {})
        elif current is not None and line.startswith("    image:"):
            services[current]["image"] = line.split(":", 1)[1].strip()
        elif current is not None and line.startswith("    pull_policy:"):
            services[current]["pull_policy"] = line.split(":", 1)[1].strip()
    return services


def rollback_tag_name(project, tx_id, service):
    """Canonical residual-visible tag: mega2-rollback/<project>/<service>:<tx_id>."""
    validate_name_token(project, "project")
    validate_tx_id(tx_id)
    validate_name_token(service, "service")
    return "mega2-rollback/%s/%s:%s" % (project, service, tx_id)


def _untag(docker, tags):
    for tag in tags:
        _docker_argv(docker, "image", "rm", tag)


def _inspect_one(docker, ref, *, missing_code, invalid_code):
    rc, out, err = _docker_argv(docker, "inspect", ref)
    if rc != 0:
        raise BackupError(missing_code, "docker inspect failed for %s: %s" % (ref, (err or "").strip()))
    try:
        payload = json.loads(out) if out else None
    except ValueError as exc:
        raise BackupError(invalid_code, "inspect output is not JSON") from exc
    if isinstance(payload, list):
        if len(payload) != 1 or not isinstance(payload[0], dict):
            raise BackupError(invalid_code, "inspect must return exactly one container")
        payload = payload[0]
    if not isinstance(payload, dict):
        raise BackupError(invalid_code, "inspect payload is not an object")
    return payload


def _live_status(docker, cid):
    payload = _inspect_one(
        docker, cid, missing_code="BACKUP_BARRIER_INSPECT_FAILED", invalid_code="BACKUP_BARRIER_INSPECT_INVALID"
    )
    if payload.get("Id") != cid:
        raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "inspect container id does not match the recorded id")
    state = payload.get("State") if isinstance(payload.get("State"), dict) else {}
    return state.get("Status")


def _refuse_unstoppable(docker, fence_state):
    for name in _present_services(fence_state):
        snapshot = fence_state["services"][name]
        status = _live_status(docker, snapshot["cid"])
        if status in ("created", "dead"):
            raise BackupError(
                "BACKUP_CONTAINER_NOT_STOPPABLE",
                "container %s is %s; refusing before any tag or stop" % (name, status),
            )


def _tag_is_occupied(docker, tag):
    rc, out, _err = _docker_argv(docker, "image", "inspect", tag)
    return rc == 0 and bool(out)


def tag_existing_containers(docker, fence_state, tx_id, project):
    """Tag every existing container. A partial failure removes the tags it made."""
    validate_tx_id(tx_id)
    validate_name_token(project, "project")
    validate_fence_state(fence_state)
    _refuse_unstoppable(docker, fence_state)
    tags = {}
    made = []
    try:
        for name in _present_services(fence_state):
            snapshot = fence_state["services"][name]
            service = snapshot["service"]
            tag = snapshot.get("rollback_tag") or rollback_tag_name(project, tx_id, service)
            if tag != rollback_tag_name(project, tx_id, service) and not tag.startswith("mega2-rollback/"):
                tag = rollback_tag_name(project, tx_id, service)
            # Prefer the canonical project/service/tx tag for this transaction.
            tag = rollback_tag_name(project, tx_id, service)
            if _tag_is_occupied(docker, tag):
                raise BackupError(
                    RESIDUAL_FENCE_CODE,
                    "rollback tag %s is already occupied; refusing to reassign it" % tag,
                )
            rc, _out, err = _docker_argv(docker, "tag", snapshot["image_id"], tag)
            if rc != 0:
                raise BackupError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: %s" % (service, (err or "").strip()))
            made.append(tag)
            tags[name] = tag
            snapshot["rollback_tag"] = tag
    except BackupError:
        _untag(docker, made)
        raise
    fence_state["rollback_tags"] = tags
    fence_state["project"] = project
    return tags


def render_rollback_compose(tx_id, fence_state, project=None):
    """Render a standalone image-ID recovery file or a project tag override."""
    validate_tx_id(tx_id)
    if project is None:
        return _render_runtime_compose(fence_state)
    lines = [
        "# %s" % rollback_compose_name(tx_id),
        "# fixed before the stop window; images are rollback tags with pull_policy never",
        "services:",
    ]
    tags = fence_state.get("rollback_tags") or {}
    project = project or fence_state.get("project") or "mega2"
    for name in _present_services(fence_state):
        snapshot = fence_state["services"][name]
        service = snapshot["service"]
        # The prepared snapshot may still carry the pre-tag placeholder. The
        # fixed compose file always names the canonical tag for this project
        # and transaction, which is the tag prepare actually creates.
        tag = tags.get(name) or rollback_tag_name(project, tx_id, service)
        lines.append("  %s:" % service)
        lines.append("    image: %s" % tag)
        lines.append("    pull_policy: never")
    return "\n".join(lines) + "\n"


def persist_pre_stop_record(authority_root, fence_state):
    """Rewrite the fence file for the same tx after tags and the compose exist.

    The destination must already be the regular file this transaction published.
    A symlink is refused and left untouched. The recorded preimage is immutable.
    A failed rewrite leaves the previous prepared record in place. A parent-sync
    failure after replace keeps the new record and the artifacts it names.
    """
    path = fence_state_path(authority_root)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise BackupError("FENCE_STATE_MISSING", "prepared fence must exist before rollback artifacts")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise BackupError(RESIDUAL_FENCE_CODE, "fence state is not a regular file")
    current = validate_fence_state(json.loads(path.read_text(encoding="utf-8")))
    if current.get("tx_id") != fence_state.get("tx_id"):
        raise BackupError(RESIDUAL_FENCE_CODE, "fence state belongs to another transaction")
    if current.get("external_pg_lock_state") != fence_state.get("external_pg_lock_state"):
        raise BackupError(RESIDUAL_FENCE_CODE, "prepared preimage is immutable")
    current_services = current.get("services") or {}
    next_services = fence_state.get("services") or {}
    if set(current_services) != set(next_services):
        raise BackupError(RESIDUAL_FENCE_CODE, "prepared service snapshots are immutable")
    for name, snapshot in current_services.items():
        other = next_services.get(name) or {}
        for field in SERVICE_SNAPSHOT_FIELDS:
            if field == "rollback_tag" and fence_state.get("rollback_tags"):
                continue
            if snapshot.get(field) != other.get(field):
                raise BackupError(RESIDUAL_FENCE_CODE, "prepared service snapshots are immutable")
    validate_fence_state(fence_state)
    payload = json.dumps(fence_state, indent=2, sort_keys=True) + "\n"
    return write_private_file(path, payload, fsync_parent=_fsync_dir)


def _require_prepared_fence(authority_root, fence_state, tx_id):
    """The durable prepared fence must already match this live transaction."""
    path = fence_state_path(authority_root)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise BackupError("FENCE_STATE_MISSING", "prepared fence must be durable before any tag")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise BackupError(RESIDUAL_FENCE_CODE, "fence state is not a regular file")
    stored = read_fence_state(authority_root)
    if stored.get("tx_id") != tx_id or fence_state.get("tx_id") != tx_id:
        raise BackupError(RESIDUAL_FENCE_CODE, "fence state belongs to another transaction")
    if stored.get("external_pg_lock_state") != fence_state.get("external_pg_lock_state"):
        raise BackupError(RESIDUAL_FENCE_CODE, "prepared preimage is immutable")
    # The caller may still hold the pre-tag document. Identity fields other
    # than the rollback tag rewritten by this transaction must stay equal.
    caller_services = fence_state.get("services") or {}
    if set(stored["services"]) != set(caller_services):
        raise BackupError(RESIDUAL_FENCE_CODE, "prepared service snapshots are immutable")
    for name, snapshot in stored["services"].items():
        other = caller_services.get(name) or {}
        for field in SERVICE_SNAPSHOT_FIELDS:
            if field == "rollback_tag":
                continue
            if snapshot.get(field) != other.get(field):
                raise BackupError(RESIDUAL_FENCE_CODE, "prepared service snapshots are immutable")
    return stored


class _PrepareLock:
    def __init__(self, authority_root):
        self.root = Path(authority_root)
        self.handle = None

    def __enter__(self):
        ensure_private_dir(self.root)
        path = self.root / PREPARE_LOCK_NAME
        self.handle = os.open(str(path), os.O_RDWR | os.O_CREAT, ARCHIVE_MODE)
        fcntl.flock(self.handle, fcntl.LOCK_EX)
        _PREPARE_THREAD_LOCK.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            _PREPARE_THREAD_LOCK.release()
        finally:
            if self.handle is not None:
                fcntl.flock(self.handle, fcntl.LOCK_UN)
                os.close(self.handle)
                self.handle = None
        return False


def _fence_records_artifacts(authority_root, tags, compose_name):
    try:
        stored = json.loads(fence_state_path(authority_root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return stored.get("rollback_tags") == tags and stored.get("rollback_compose") == compose_name


def _strict_barrier_observation(raw, expected_id):
    payload = raw
    if isinstance(payload, list):
        if len(payload) != 1 or not isinstance(payload[0], dict):
            raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "inspect must return exactly one container")
        payload = payload[0]
    if not isinstance(payload, dict):
        raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "inspect payload is not an object")
    identity = payload.get("Id")
    if not isinstance(identity, str) or not identity or identity != expected_id:
        raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "inspect container id does not match the recorded id")
    state = payload.get("State")
    host = payload.get("HostConfig")
    if not isinstance(state, dict) or not isinstance(host, dict):
        raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "inspect is missing State or HostConfig")
    if "Running" not in state or state["Running"] is None or not isinstance(state["Running"], bool):
        raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "State.Running must be an explicit boolean")
    status = state.get("Status")
    policy = (host.get("RestartPolicy") or {}).get("Name") if isinstance(host.get("RestartPolicy"), dict) else None
    if not isinstance(status, str) or not isinstance(policy, str):
        raise BackupError("BACKUP_BARRIER_INSPECT_INVALID", "status and restart policy must be strings")
    return {"running": state["Running"], "restart_policy": policy, "status": status}


def _backup_image_id(docker, ref):
    rc, out, err = _docker_argv(docker, "image", "inspect", ref)
    if rc != 0:
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback tag %s is missing: %s" % (ref, (err or "").strip()))
    try:
        payload = json.loads(out) if out else None
    except ValueError as exc:
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback tag %s inspect is not JSON" % ref) from exc
    if isinstance(payload, list):
        if len(payload) != 1 or not isinstance(payload[0], dict):
            raise BackupError("ROLLBACK_NOT_FIXED", "rollback tag %s did not resolve to one image" % ref)
        payload = payload[0]
    if not isinstance(payload, dict) or not payload.get("Id"):
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback tag %s has no image id" % ref)
    return payload.get("Id")


def _require_barrier_artifacts(docker, names, fence_state, authority_root):
    if fence_state is None or authority_root is None:
        raise BackupError("ROLLBACK_NOT_FIXED", "stop barrier requires the durable fence and authority root")
    stored = _require_prepared_fence(authority_root, fence_state, fence_state.get("tx_id"))
    ordered = sorted(names)
    present = _present_services(stored)
    if ordered != sorted(present):
        raise BackupError("BACKUP_BARRIER_SCOPE", "stop set does not match the fence services")
    tags = stored.get("rollback_tags") or {}
    if sorted(tags) != ordered:
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback tags do not cover every existing container")
    path = rollback_compose_path(authority_root, stored["tx_id"])
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback compose is not published")
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback compose is not a regular non-empty file")
    expected = render_rollback_compose(stored["tx_id"], stored, stored.get("project") or "mega2")
    if path.read_text(encoding="utf-8") != expected:
        raise BackupError("ROLLBACK_NOT_FIXED", "rollback compose does not match the prepared fence")
    for name in ordered:
        snapshot = stored["services"][name]
        status = _live_status(docker, snapshot["cid"])
        if status in ("created", "dead"):
            raise BackupError("BACKUP_CONTAINER_NOT_STOPPABLE", "container %s is %s" % (name, status))
        tag = tags[name]
        if _backup_image_id(docker, tag) != snapshot.get("image_id"):
            raise BackupError("ROLLBACK_NOT_FIXED", "rollback tag %s does not match the recorded image" % tag)
    return stored, ordered


def quote_pg_ident(name):
    """Quote a PostgreSQL identifier. Reject controls, quotes and backslashes."""
    if not isinstance(name, str) or not name or any(ord(ch) < 32 or ch in "\"\\" for ch in name):
        raise BackupError("UNSAFE_IDENTIFIER", "refusing identifier %r" % name)
    return '"' + name + '"'


def _reject_case_collisions(names):
    folded = {}
    for name in names:
        key = name.lower()
        if key in folded and folded[key] != name:
            raise BackupError("UNSAFE_IDENTIFIER", "identifier case collision: %s" % name)
        folded[key] = name


def _unquote_acl_role(text):
    """Return (role, remainder) using PostgreSQL quoted-identifier rules."""
    if text.startswith('"'):
        chars = []
        index = 1
        while index < len(text):
            if text[index] == '"':
                if index + 1 < len(text) and text[index + 1] == '"':
                    chars.append('"')
                    index += 2
                    continue
                return "".join(chars), text[index + 1:]
            chars.append(text[index])
            index += 1
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "unterminated quoted aclitem role")
    role, sep, rest = text.partition("=")
    if not sep:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "aclitem is missing '='")
    return (role or "PUBLIC"), "=" + rest


def _parse_aclitem(raw):
    if not isinstance(raw, str) or not raw:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "aclitem must be a non-empty string")
    role, rest = _unquote_acl_role(raw)
    if not rest.startswith("="):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "aclitem is missing '='")
    privileges = rest[1:].split("/", 1)[0]
    grant_option = "*" in privileges
    can_connect = "c" in privileges.replace("*", "")
    return role or "PUBLIC", can_connect, grant_option


def _require_datacl(datacl):
    """`None` is SQL NULL. A missing value is not accepted here."""
    if datacl is None:
        return None
    if not isinstance(datacl, list) or not datacl or any(not isinstance(item, str) or not item for item in datacl):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "datacl must be null or a non-empty list of aclitem strings")
    return list(datacl)


def _acl_entries(datacl):
    datacl = _require_datacl(datacl)
    if datacl is None:
        return [("PUBLIC", True, False)]
    return [_parse_aclitem(item) for item in datacl]


def _public_grant(datacl):
    for grantee, can, grant_option in _acl_entries(datacl):
        if grantee == "PUBLIC" and can:
            return True, grant_option
    return False, False


def _require_restore_state(state):
    """Validate the full DL-19 preimage plus the role and maintenance identity."""
    if not isinstance(state, dict):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "lock state is missing")
    order = state.get("apply_order")
    if not isinstance(order, (list, tuple)) or not order:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "apply_order is empty")
    order = list(order)
    acl = state.get("orig_managed_db_acl")
    settings = state.get("orig_managed_db_settings")
    limits = state.get("orig_role_connlimits")
    objects = state.get("orig_schema_table_acl")
    roles = state.get("roles")
    if not isinstance(acl, dict) or any(db not in acl for db in order):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_managed_db_acl does not cover apply_order")
    if not isinstance(settings, dict) or any(db not in settings for db in order):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_managed_db_settings does not cover apply_order")
    if not isinstance(objects, dict) or any(db not in objects for db in order):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_schema_table_acl does not cover apply_order")
    if not isinstance(limits, dict) or not limits:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_role_connlimits is empty")
    if not isinstance(roles, (list, tuple)) or not roles:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "roles must be a non-empty list")
    for db in order:
        _require_datacl(acl[db])
        if not _settings_rows_ok(settings[db]):
            raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_managed_db_settings is invalid for %s" % db)
        rows = objects[db]
        if not isinstance(rows, list) or not rows or any(not _object_row_ok(row, db) for row in rows):
            raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_schema_table_acl is empty or malformed for %s" % db)
    for role, limit in limits.items():
        if not isinstance(role, str) or not role or not isinstance(limit, int) or isinstance(limit, bool):
            raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "orig_role_connlimits contains an invalid role or limit")
    return order, list(roles)


def _maintenance_identity(state, maintenance_db):
    recorded = state.get("maintenance_db") if isinstance(state, dict) else None
    if maintenance_db and recorded and maintenance_db != recorded:
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "maintenance database does not match the preimage")
    maintenance = maintenance_db or recorded
    if not maintenance:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "maintenance database is missing")
    return maintenance


def _default_object_row(database):
    return {
        "datname": database,
        "schema_name": "public",
        "table_name": None,
        "kind": None,
        "schema_acl": None,
        "table_acl": None,
    }


def capture_pg_lock_preimage(pg, managed_dbs, apply_order, *, managed_roles=(), maintenance_db=None):
    """Read the full preimage before any REVOKE. Iterators are consumed once."""
    names = list(managed_dbs)
    roles = list(managed_roles)
    order_in = list(apply_order)
    if not names or not roles:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "managed databases and roles must be non-empty")
    _reject_case_collisions(names + roles + ([maintenance_db] if maintenance_db else []))
    for name in names + roles:
        quote_pg_ident(name)
    if maintenance_db:
        quote_pg_ident(maintenance_db)
    order = [db for db in order_in if db in set(names)]
    missing = [db for db in names if db not in set(order)]
    if missing:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "apply_order omits %s" % ",".join(missing))
    if maintenance_db and maintenance_db in set(order):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "managed databases include the maintenance database")
    if callable(getattr(pg, "read", None)):
        state = capture_external_pg_preimage(pg, order, roles, maintenance_db=maintenance_db)
        state = dict(state)
        state["roles"] = roles
        state["maintenance_db"] = maintenance_db
        state["revoked"] = False
        return state
    acl = {}
    for db in order:
        rows = pg.query("SELECT datname, datacl FROM pg_database WHERE datname = %s", (db,))
        if not rows or rows[0].get("datname") != db:
            raise BackupError("EXTERNAL_PG_DATABASE_MISSING", "managed database %s is not visible" % db)
        if "datacl" not in rows[0]:
            raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "datacl is missing for %s" % db)
        datacl = rows[0]["datacl"]
        if isinstance(datacl, str) and datacl.startswith("{"):
            datacl = _parse_acl_text(datacl)
        acl[db] = _require_datacl(datacl)
    limits = {role: -1 for role in roles}
    return {
        "topology": "external",
        "mechanism": "revoke_connect",
        "lock_phase": "unmodified",
        "apply_order": order,
        "orig_managed_db_acl": acl,
        "orig_managed_db_settings": {db: [] for db in order},
        "orig_role_connlimits": limits,
        "acl_only": True,
        "orig_schema_table_acl": {db: [_default_object_row(db)] for db in order},
        "roles": roles,
        "maintenance_db": maintenance_db,
        "revoked": False,
    }


def _grant_connect(db, role, grant_option):
    sql = "GRANT CONNECT ON DATABASE %s TO %s" % (quote_pg_ident(db), role if role == "PUBLIC" else quote_pg_ident(role))
    if grant_option:
        sql += " WITH GRANT OPTION"
    return sql


def _restore_one_database(pg, db, datacl, roles):
    statements = []
    public_can, public_option = _public_grant(datacl)
    if public_can:
        sql = _grant_connect(db, "PUBLIC", public_option)
    else:
        sql = "REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % quote_pg_ident(db)
    pg.execute(sql, ())
    statements.append(sql)
    granted = {}
    for grantee, can, grant_option in _acl_entries(datacl):
        if can and grantee != "PUBLIC":
            granted[grantee] = grant_option
    seen = set()
    for role in list(roles) + sorted(granted):
        if role in seen or role not in granted:
            continue
        seen.add(role)
        sql = _grant_connect(db, role, granted[role])
        pg.execute(sql, ())
        statements.append(sql)
    return statements


def _restore_settings(pg, db, rows, roles):
    """Replay settings scoped to `db` for the managed roles and the database default.

    Role-level rows (`setdatabase` 0) and other roles are cluster-wide state
    that the lock never changes, so replaying them could only undo an unrelated
    administrator's work.
    """
    statements = []
    for row in rows:
        role = row["role"]
        if not row["setdatabase"] or role not in set(roles) | {"ALL"}:
            continue
        # setrole 0 is stored as ALL. Quoting it would name a role, not the default.
        target = "ALL" if role == "ALL" else quote_pg_ident(role)
        for item in row["settings"]:
            name, sep, value = item.partition("=")
            if not sep or not name:
                raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "setting row is malformed")
            literal = _pg_literal(value) if value else "''"
            sql = "ALTER ROLE %s IN DATABASE %s SET %s TO %s" % (
                target, quote_pg_ident(db), quote_pg_ident(name), literal,
            )
            pg.execute(sql, ())
            statements.append(sql)
    return statements


def lock_external_pg(pg, managed_dbs, managed_roles, apply_order, *, maintenance_db=None, preimage=None):
    """REVOKE CONNECT from PUBLIC and every managed business role, in apply_order.

    Pass a previously captured `preimage` after the caller has persisted it.
    A failure compensates every database already revoked, in reverse order,
    and keeps going if one compensation statement fails.
    """
    managed_dbs = list(managed_dbs)
    managed_roles = list(managed_roles)
    apply_order = list(apply_order)
    if preimage is None:
        state = capture_pg_lock_preimage(
            pg, managed_dbs, apply_order, managed_roles=managed_roles, maintenance_db=maintenance_db
        )
    else:
        state = json.loads(json.dumps(preimage))
        if not state.get("roles"):
            state["roles"] = managed_roles
        if maintenance_db and not state.get("maintenance_db"):
            state["maintenance_db"] = maintenance_db
    order, roles = _require_restore_state(state)
    maintenance = _maintenance_identity(state, maintenance_db)
    if maintenance in set(order):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "managed databases include the maintenance database")
    applied = []
    statements = []
    try:
        for db in order:
            targets = ", ".join(["PUBLIC"] + [quote_pg_ident(role) for role in roles])
            sql = "REVOKE CONNECT ON DATABASE %s FROM %s" % (quote_pg_ident(db), targets)
            pg.execute(sql, ())
            applied.append(db)
            statements.append(sql)
    except Exception as exc:
        compensation_errors = []
        for db in reversed(applied):
            try:
                _restore_one_database(pg, db, state["orig_managed_db_acl"][db], roles)
            except Exception as comp:
                compensation_errors.append("%s: %s" % (db, comp))
        state["revoked"] = True
        state["applied"] = list(applied)
        state["compensation_errors"] = compensation_errors
        detail = "lock failed after %s: %s" % (",".join(applied), exc)
        if compensation_errors:
            detail += "; compensation incomplete: %s" % "; ".join(compensation_errors)
        error = BackupError("EXTERNAL_PG_LOCK_PARTIAL", detail)
        error.state = state
        raise error from exc
    state["statements"] = statements
    state["mechanism"] = "revoke_connect"
    state["revoked"] = True
    state["applied"] = list(applied)
    state["lock_phase"] = "revoked"
    return state


DRAIN_SQL = (
    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)


# `created` is a container that never ran, which is what a recovery leaves for a
# service recorded stopped. `docker stop` does not change it.
STOPPED_STATES = ("exited", "created")


def _barrier_is_closed(barrier, services):
    if not isinstance(barrier, dict):
        return False
    locked = barrier.get("locked")
    fields = barrier.get("fields")
    opened = barrier.get("open")
    if not isinstance(locked, dict) or not isinstance(fields, dict):
        return False
    if opened:
        return False
    if sorted(locked) != sorted(services) or sorted(fields) != sorted(services):
        return False
    for name in services:
        if locked.get(name) is not True:
            return False
        observation = fields.get(name)
        if not isinstance(observation, dict):
            return False
        if observation.get("running") is not False:
            return False
        if observation.get("status") not in STOPPED_STATES or observation.get("restart_policy") != "no":
            return False
    return True


_UNSET_BARRIER = object()


def drain_external_pg_sessions(pg, managed_dbs, managed_roles, *, barrier=_UNSET_BARRIER, maintenance_db=None, services=None):
    """Drain only after a closed stop barrier. A false or null terminate is a refusal."""
    managed_dbs = list(managed_dbs)
    managed_roles = list(managed_roles)
    if maintenance_db and maintenance_db in set(managed_dbs):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "drain scope must exclude the maintenance database")
    if not managed_dbs or not managed_roles:
        raise BackupError("EXTERNAL_PG_DRAIN_INCOMPLETE", "drain scope is empty")
    if barrier is not _UNSET_BARRIER or services is not None:
        expected = list(services) if services is not None else sorted((barrier or {}).get("locked") or {})
        if not expected or not _barrier_is_closed(barrier, expected):
            raise BackupError("BACKUP_BARRIER_OPEN", "drain requires a closed stop barrier")
    rows = pg.query(DRAIN_SQL, (managed_dbs, managed_roles))
    terminated = []
    for row in rows:
        flag = row.get("pg_terminate_backend")
        if flag is not True:
            raise BackupError("EXTERNAL_PG_DRAIN_INCOMPLETE", "pg_terminate_backend returned %r" % flag)
        terminated.append(flag)
    return {"sql": DRAIN_SQL, "terminated": terminated, "count": len(terminated)}


def restore_external_pg_lock_state(pg, state, *, maintenance_db=None):
    """Restore recorded CONNECT privileges or replay the full catalog preimage."""
    if isinstance(state, dict) and "preimage" in state and "orig_managed_db_acl" not in state:
        _require_complete_pg_preimages(state)
        recorded = state.get("maintenance_db")
        if recorded and maintenance_db and recorded != maintenance_db:
            raise BackupError("EXTERNAL_PG_MAINTENANCE_MISMATCH")
        maintenance = maintenance_db or recorded
        order = list(reversed(state["apply_order"]))
        order = [db for db in order if db != maintenance]
        restored = []
        for db in order:
            identifier = _identifier(db) if "applied" in state else _canonical_restore_db(db)
            grant = state["preimage"][db]["public_connect"]
            sql = ("GRANT CONNECT ON DATABASE %s TO PUBLIC" if grant else
                   "REVOKE CONNECT ON DATABASE %s FROM PUBLIC") % identifier
            restored.append({"db": db, "sql": sql})
            if grant and state["preimage"][db].get("public_grant_option") is True:
                restored[-1]["sql"] += " WITH GRANT OPTION"
            options = state["preimage"][db].get("role_grant_option") or {}
            for role, allowed in state["preimage"][db].get("role_connect", {}).items():
                if type(allowed) is not bool:
                    raise BackupError("EXTERNAL_PG_PREIMAGE_MISSING", "invalid role CONNECT evidence")
                if allowed:
                    restored.append({"db": db, "sql": _grant_connect(db, role, options.get(role) is True)})
        for entry in restored:
            pg.execute(entry["sql"], ())
        return {"restored": restored, "order": order, "maintenance_untouched": maintenance,
                "statements": [entry["sql"] for entry in restored]}
    order, roles = _require_restore_state(state)
    maintenance = _maintenance_identity(state, maintenance_db)
    reverse = list(reversed(order))
    if maintenance in set(reverse):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "refusing to restore the maintenance database")
    restored = []
    statements = []
    try:
        for db in reverse:
            for sql in _restore_one_database(pg, db, state["orig_managed_db_acl"][db], roles):
                restored.append({"db": db, "sql": sql})
                statements.append(sql)
            for sql in _restore_settings(pg, db, state["orig_managed_db_settings"][db], roles):
                statements.append(sql)
        # Connection limits are recorded as evidence only. The lock never changes
        # them, and PostgreSQL 16 refuses `ALTER ROLE` on the control role itself.
    except Exception as exc:
        done = [item["db"] for item in restored]
        raise BackupError("EXTERNAL_PG_RESTORE_PARTIAL", "restore stopped after %s: %s" % (",".join(done), exc)) from exc
    if maintenance in set(database_tokens_in(" ".join(statements))):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "restore touched the maintenance database")
    return {
        "restored": restored,
        "order": [item["db"] for item in restored],
        "maintenance_untouched": maintenance,
        "statements": statements,
        "schema_table_acl": state["orig_schema_table_acl"],
    }


def database_tokens_in(statement):
    tokens = []
    current = []
    for char in statement:
        if char.isalnum() or char == "_":
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current = []
    if current:
        tokens.append("".join(current))
    return tokens


def statements_touch_database(statements, name):
    for statement in statements:
        if name in database_tokens_in(statement):
            return True
    return False


def unrelated_database_probe(pg, name):
    """Connect to database B, write, and roll the write back. A catalog lookup is not enough."""
    connect = getattr(pg, "connect_and_write", None)
    if not callable(connect):
        return False
    return connect(name) is True


def verify_container_image(docker, container_id, recorded_image_id):
    """Inspect the recreated container id, not a stale name."""
    payload = _inspect_one(
        docker, container_id, missing_code="ROLLBACK_IMAGE_INSPECT_FAILED", invalid_code="BACKUP_IMAGE_DRIFT"
    )
    image = payload.get("Image")
    if image != recorded_image_id:
        raise BackupError(
            "BACKUP_IMAGE_DRIFT",
            "%s runs %s but %s recorded %s" % (container_id, image, FENCE_STATE_NAME, recorded_image_id),
        )
    return image


def _validate_rollback_compose(text, fence_state, tx_id, project):
    pinned = _rollback_entries(text)
    present = _present_services(fence_state)
    if sorted(pinned) != sorted(present) or not present:
        raise BackupError("ROLLBACK_COMPOSE_DRIFT", "rollback compose services do not match the fence")
    expected = fence_state.get("rollback_tags") or {}
    for name in present:
        spec = pinned[name]
        snapshot = fence_state["services"][name]
        service = snapshot.get("service") or name
        tag = expected.get(name) or rollback_tag_name(project, tx_id, service)
        if spec.get("image") != tag or spec.get("pull_policy") != "never":
            raise BackupError("ROLLBACK_COMPOSE_DRIFT", "service %s is not the tag-only never override" % name)
    return pinned


def rollback_compose_argv(project, live_compose, rollback_compose, overlays=()):
    """Canonical overlay order: live compose, existing overlays, then the rollback file."""
    argv = ["compose", "-p", str(project), "-f", str(live_compose)]
    for overlay in overlays or ():
        argv.extend(["-f", str(overlay)])
    argv.extend(["-f", str(rollback_compose)])
    return argv


def _require_rollback_tag(docker, tag, recorded):
    rc, out, err = _docker_argv(docker, "image", "inspect", tag)
    if rc != 0:
        raise BackupError("ROLLBACK_IMAGE_MISSING", "rollback tag %s is missing: %s" % (tag, (err or "").strip()))
    try:
        payload = json.loads(out) if out else None
    except ValueError as exc:
        raise BackupError("ROLLBACK_IMAGE_MISSING", "rollback tag %s inspect is not JSON" % tag) from exc
    if isinstance(payload, list):
        if len(payload) != 1 or not isinstance(payload[0], dict):
            raise BackupError("ROLLBACK_IMAGE_MISSING", "rollback tag %s did not resolve to one image" % tag)
        payload = payload[0]
    image_id = payload.get("Id") if isinstance(payload, dict) else None
    if image_id != recorded:
        raise BackupError("ROLLBACK_IMAGE_MISSING", "rollback tag %s does not resolve to %s" % (tag, recorded))
    return image_id


def rebuild_from_rollback_compose(
    docker, authority_root, fence_state, tx_id, *, project="mega2", live_compose=None, overlays=()
):
    """Layer the fixed override on the live compose, then recreate and check .Image."""
    validate_tx_id(tx_id)
    if not live_compose:
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "rebuild requires the live compose file")
    path = rollback_compose_path(authority_root, tx_id)
    if not path.is_file():
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "missing fixed rollback file %s" % path.name)
    pinned = _validate_rollback_compose(path.read_text(encoding="utf-8"), fence_state, tx_id, project)
    present = _present_services(fence_state)
    tags = fence_state.get("rollback_tags") or {}
    for name in present:
        snapshot = fence_state["services"][name]
        recorded = snapshot["image_id"]
        rc, _out, err = _docker_argv(docker, "image", "inspect", recorded)
        if rc != 0:
            raise BackupError("ROLLBACK_IMAGE_MISSING", "missing rollback image for %s: %s" % (name, recorded))
        tag = tags.get(name) or rollback_tag_name(project, tx_id, snapshot.get("service") or name)
        _require_rollback_tag(docker, tag, recorded)
    rebuilt = []
    base = rollback_compose_argv(project, live_compose, path, overlays)
    for name in present:
        snapshot = fence_state["services"][name]
        recorded = snapshot["image_id"]
        previous = snapshot.get("cid")
        rc, _out, err = _docker_argv(docker, *(base + ["up", "-d", "--force-recreate", "--pull", "never", name]))
        if rc != 0:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "compose up failed for %s: %s" % (name, (err or "").strip()))
        rc, out, err = _docker_argv(docker, *(base + ["ps", "-q", name]))
        if rc != 0:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "compose ps failed for %s: %s" % (name, (err or "").strip()))
        created = [line.strip() for line in (out or "").splitlines() if line.strip()]
        if len(created) != 1 or created[0] == previous:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "compose did not report one new id for %s" % name)
        verify_container_image(docker, created[0], recorded)
        rebuilt.append(name)
    return {"rebuilt": rebuilt, "compose": str(path), "services": sorted(pinned)}



def _resolved_path(path):
    """Canonical path that still works when the leaf does not exist yet."""
    path = Path(path)
    if path.exists() or path.is_symlink():
        return path.resolve()
    return path.parent.resolve() / path.name


def _paths_overlap(left, right):
    left = Path(left)
    right = Path(right)
    if left == right:
        return True
    try:
        left.relative_to(right)
        return True
    except ValueError:
        pass
    try:
        right.relative_to(left)
        return True
    except ValueError:
        return False


def _raise_walk_error(error):
    """Propagate traversal failures instead of omitting the unreadable entry."""
    raise error


def _iter_tree(root):
    """Yield `(path, kind)` under `root`. `kind` is `dir`, `file` or `symlink`.

    `os.walk` is given an `onerror` handler that re-raises, so a `scandir`
    `PermissionError` aborts inspection and copying instead of omitting the
    directory.
    """
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(
        root, topdown=True, followlinks=False, onerror=_raise_walk_error
    ):
        base = Path(dirpath)
        for name in list(dirnames):
            candidate = base / name
            if candidate.is_symlink():
                dirnames.remove(name)
                yield candidate, "symlink"
            else:
                yield candidate, "dir"
        for name in filenames:
            candidate = base / name
            if candidate.is_symlink():
                yield candidate, "symlink"
            else:
                yield candidate, "file"


def _refuse_tree_symlinks(source, code, label):
    source = Path(source)
    if source.is_symlink():
        raise BackupError(code, "%s must not be a symlink: %s" % (label, source))
    for path, kind in _iter_tree(source):
        if kind == "symlink":
            rel = path.relative_to(source).as_posix()
            raise BackupError(code, "refusing symlink inside %s: %s" % (label, rel))


def _refuse_pgdata_symlinks(source):
    """Fail closed on any symlink under PGDATA, including base/ and pg_control."""
    _refuse_tree_symlinks(source, "PGDATA_SYMLINK", "PGDATA")


def allocate_exclusive_dir(parent):
    """Create a fresh exclusive `0700` attempt directory under `parent`."""
    parent = Path(parent)
    if parent.is_symlink():
        raise BackupError("UNSAFE_PATH", "output parent must not be a symlink: %s" % parent)
    parent.mkdir(parents=True, exist_ok=True)
    os.chmod(parent, PRIVATE_DIR_MODE)
    for _ in range(32):
        candidate = parent / ("attempt-%s" % secrets.token_hex(8))
        try:
            candidate.mkdir(mode=PRIVATE_DIR_MODE)
        except FileExistsError:
            continue
        os.chmod(candidate, PRIVATE_DIR_MODE)
        return candidate
    raise BackupError("OUTPUT_ALLOC_FAILED", "could not allocate an exclusive output directory under %s" % parent)


def _prepare_clone_dest(source, dest, *, overlap_code, nonempty_code, label):
    source = Path(source)
    dest = Path(dest)
    if source.is_symlink():
        raise BackupError("%s_SYMLINK" % label, "%s must not be a symlink: %s" % (label, source))
    if not source.is_dir():
        raise BackupError("%s_MISSING" % label, "no %s at %s" % (label, source))
    source_real = _resolved_path(source)
    dest_real = _resolved_path(dest)
    if _paths_overlap(source_real, dest_real):
        raise BackupError(
            overlap_code,
            "frozen clone destination must be disjoint from %s: %s vs %s" % (label, source_real, dest_real),
        )
    if dest.is_symlink():
        raise BackupError("UNSAFE_PATH", "clone destination must not be a symlink: %s" % dest)
    if dest.exists():
        if not dest.is_dir():
            raise BackupError(nonempty_code, "clone destination is not an empty directory: %s" % dest)
        if any(dest.iterdir()):
            raise BackupError(nonempty_code, "clone destination is not empty: %s" % dest)
    return source, dest


def _copy_frozen_tree(source, dest):
    """Copy every directory and file. Traversal errors abort the copy."""
    files = []
    directories = []
    for path, kind in sorted(_iter_tree(source), key=lambda item: item[0].as_posix()):
        rel = path.relative_to(source).as_posix()
        target = dest / rel
        if kind == "symlink":
            raise BackupError("PGDATA_SYMLINK", "refusing symlink inside frozen source: %s" % rel)
        if kind == "dir":
            ensure_private_dir(target)
            directories.append(rel)
            continue
        ensure_private_dir(target.parent)
        shutil.copyfile(path, target, follow_symlinks=False)
        os.chmod(target, ARCHIVE_MODE)
        digest, _ = file_sha256(target)
        files.append({"path": rel, "size": os.path.getsize(target), "sha256": digest, "mode": mode_of(target)})
    return files, directories


def frozen_pgdata_copy(pgdata, dest):
    """Copy PGDATA into a new disjoint `0700` tree; the live directory is only read.

    Overlap, a non-empty destination, any symlink and a live `postmaster.pid`
    are refused before the source mode or contents can change. An unreadable
    directory aborts the copy.
    """
    source, dest = _prepare_clone_dest(
        pgdata,
        dest,
        overlap_code="PGDATA_COPY_OVERLAP",
        nonempty_code="PGDATA_DEST_NOT_EMPTY",
        label="PGDATA",
    )
    _refuse_pgdata_symlinks(source)
    if (source / "postmaster.pid").exists() or (source / "postmaster.pid").is_symlink():
        raise BackupError("PGDATA_NOT_FROZEN", "PGDATA still contains postmaster.pid")
    if dest.exists():
        os.chmod(dest, PRIVATE_DIR_MODE)
    else:
        dest.mkdir(parents=True, mode=PRIVATE_DIR_MODE)
        os.chmod(dest, PRIVATE_DIR_MODE)
    files, directories = _copy_frozen_tree(source, dest)
    return {
        "dest": str(dest),
        "root_mode": mode_of(dest),
        "files": files,
        "directories": directories,
        "source_mode": mode_of(source),
    }


RUSTFS_RUNTIME_UID = 10001


RUSTFS_RUNTIME_GID = 10001


def _apply_rustfs_ownership(dest):
    """Native Linux RustFS runs as `10001:10001`.

    Root can chown the clone to that identity. A non-root installer cannot, so
    the clone keeps the installer uid/gid and the record says so.
    """
    dest = Path(dest)
    if os.geteuid() == 0:
        os.chown(dest, RUSTFS_RUNTIME_UID, RUSTFS_RUNTIME_GID, follow_symlinks=False)
        for path, kind in _iter_tree(dest):
            if kind == "symlink":
                raise BackupError("RUSTFS_SYMLINK", "refusing symlink inside RustFS clone: %s" % path)
            os.chown(path, RUSTFS_RUNTIME_UID, RUSTFS_RUNTIME_GID, follow_symlinks=False)
        return {"uid": RUSTFS_RUNTIME_UID, "gid": RUSTFS_RUNTIME_GID, "owner": "10001:10001"}
    info = os.stat(dest)
    return {"uid": info.st_uid, "gid": info.st_gid, "owner": "installer"}


def frozen_rustfs_copy(data_dir, dest):
    """Copy RustFS data into a disjoint `0700` clone with no symlinks.

    The live data directory is only read. Ownership is `10001:10001` when the
    installer is root; otherwise the clone keeps the installer identity.
    """
    source, dest = _prepare_clone_dest(
        data_dir,
        dest,
        overlap_code="RUSTFS_COPY_OVERLAP",
        nonempty_code="RUSTFS_DEST_NOT_EMPTY",
        label="RUSTFS",
    )
    _refuse_tree_symlinks(source, "RUSTFS_SYMLINK", "RustFS data")
    if dest.exists():
        os.chmod(dest, PRIVATE_DIR_MODE)
    else:
        dest.mkdir(parents=True, mode=PRIVATE_DIR_MODE)
        os.chmod(dest, PRIVATE_DIR_MODE)
    files = []
    directories = []
    for path, kind in sorted(_iter_tree(source), key=lambda item: item[0].as_posix()):
        rel = path.relative_to(source).as_posix()
        target = dest / rel
        if kind == "symlink":
            raise BackupError("RUSTFS_SYMLINK", "refusing symlink inside RustFS data: %s" % rel)
        if kind == "dir":
            ensure_private_dir(target)
            directories.append(rel)
            continue
        ensure_private_dir(target.parent)
        shutil.copyfile(path, target, follow_symlinks=False)
        os.chmod(target, ARCHIVE_MODE)
        digest, _ = file_sha256(target)
        files.append({"path": rel, "size": os.path.getsize(target), "sha256": digest, "mode": mode_of(target)})
    ownership = _apply_rustfs_ownership(dest)
    return {
        "dest": str(dest),
        "root_mode": mode_of(dest),
        "files": files,
        "directories": directories,
        "source_mode": mode_of(source),
        "ownership": ownership,
    }


def require_frozen_clone(copy_dir, *, live_dir=None, symlink_code="CLONE_SYMLINK"):
    """Refuse a directory that is not an existing `0700` frozen clone."""
    path = Path(copy_dir)
    if path.is_symlink() or not path.is_dir():
        raise BackupError("CLONE_NOT_FROZEN", "isolated export requires an existing frozen clone: %s" % path)
    if mode_of(path) != PRIVATE_DIR_MODE:
        raise BackupError("CLONE_NOT_FROZEN", "frozen clone must be mode 0700: %s" % path)
    _refuse_tree_symlinks(path, symlink_code, "frozen clone")
    if live_dir is not None and _paths_overlap(_resolved_path(path), _resolved_path(live_dir)):
        raise BackupError(
            "CLONE_LIVE_OVERLAP",
            "frozen clone must be disjoint from the live data directory: %s vs %s" % (path, live_dir),
        )
    return path


def _network_mode(argv):
    if "--network" not in argv:
        raise BackupError("EXPORT_NOT_ISOLATED", "export command carries no --network mode")
    mode = argv[argv.index("--network") + 1]
    if mode == "none":
        return "none"
    if mode.startswith("container:"):
        return mode
    raise BackupError("EXPORT_NOT_ISOLATED", "network mode %r leaks host ports" % mode)


PG_DATA_MOUNT = "/var/lib/postgresql/data"


PG_SOCKET_MOUNT = "/var/run/postgresql"


PG_EXPORT_MOUNT = "/export"


PG18_IMAGE = "postgres:18.7-alpine3.24"


READY_ATTEMPTS = 140


READY_SLEEP_SECONDS = 0.5


def pg_server_argv(image, copy_dir, socket_dir, out_dir, name):
    """Start PostgreSQL on the writable private clone with no TCP listener.

    The official `postgres:18.7-alpine3.24` entrypoint defaults `PGDATA` to
    `/var/lib/postgresql/18/docker`. The clone bind, `PGDATA` and `postgres -D`
    are therefore aligned on `/var/lib/postgresql/data`.
    """
    return [
        "run", "-d", "--name", name, "--network", "none",
        "-e", "PGDATA=%s" % PG_DATA_MOUNT,
        "-v", "%s:%s:rw" % (copy_dir, PG_DATA_MOUNT),
        "-v", "%s:%s:rw" % (socket_dir, PG_SOCKET_MOUNT),
        "-v", "%s:%s:rw" % (out_dir, PG_EXPORT_MOUNT),
        image,
        "postgres", "-D", PG_DATA_MOUNT,
        "-c", "listen_addresses=",
        "-c", "unix_socket_directories=%s" % PG_SOCKET_MOUNT,
    ]


def pg_ready_argv(container_id, user="postgres"):
    return ["exec", container_id, "pg_isready", "-h", PG_SOCKET_MOUNT, "-U", user]


VAULT_STATE_PREFIX = "vault-state:v1:"


VAULT_KEY_NAME = "core_key.json"


VAULT_LOCATE_SQL = (
    "SELECT quote_ident(n.nspname) FROM pg_catalog.pg_class c "
    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relname = 'vault' AND c.relkind = 'r' ORDER BY 1"
)


VAULT_STATE_SQL = (
    "SELECT count(*)::text || ':' || md5(coalesce(string_agg("
    "md5(v.key || ':' || encode(v.value, 'hex')), '' ORDER BY v.id), '')) FROM %s.vault v"
)


def read_vault_state(scalars, databases):
    """Digest of the stored Vault rows, or None when no database holds any.

    `scalars(database, sql)` returns one text value per row. The digest is
    taken from the source at backup time and recomputed from the loaded dump,
    so an archive whose Vault rows are gone cannot pass on its marker alone.
    """
    found = []
    for database in databases:
        for schema in scalars(database, VAULT_LOCATE_SQL):
            values = scalars(database, VAULT_STATE_SQL % schema)
            if len(values) != 1 or not re.fullmatch(r"[0-9]+:[0-9a-f]{32}", values[0]):
                raise BackupError("VAULT_UNREADABLE", "the vault table of %s returned no digest" % database)
            if not values[0].startswith("0:"):
                found.append("%s:%s" % (database, values[0]))
    return VAULT_STATE_PREFIX + ",".join(found) if found else None


def _exported_scalars(docker, container_id, database, sql, *, user):
    rc, out, err = _docker_argv(
        docker, "exec", container_id, "psql", "-X", "-h", PG_SOCKET_MOUNT, "-U", user, "-d", database, "-tAc", sql,
    )
    if rc != 0:
        raise BackupError("VAULT_UNREADABLE", "cannot read %s: %s" % (database, (err or "").strip()))
    return [line for line in (out or "").splitlines() if line]


def pg_export_argv(container_id, database, user="postgres"):
    """Dump one database as custom-format output over the private unix socket."""
    if not container_id:
        raise BackupError("PG_SERVER_FAILED", "pg_dump requires the isolated container")
    return [
        "exec", container_id,
        "pg_dump", "-Fc", "-h", PG_SOCKET_MOUNT, "-U", user, "-d", database,
        "-f", "%s/%s.dump" % (PG_EXPORT_MOUNT, database),
    ]


def pg_stop_argv(container_id):
    return ["rm", "-f", container_id]


def _wait_for_pg_socket(docker, container_id, socket_dir, user="postgres", attempts=READY_ATTEMPTS):
    socket_path = Path(socket_dir) / ".s.PGSQL.5432"
    last_err = ""
    for _ in range(attempts):
        rc, out, err = _docker_argv(docker, *pg_ready_argv(container_id, user=user))
        if rc == 0 and socket_path.exists():
            return {"ready": True, "socket": str(socket_path)}
        last_err = (err or out or "").strip()
        time.sleep(READY_SLEEP_SECONDS)
    raise BackupError("PG_SOCKET_NOT_READY", "isolated PostgreSQL socket was not ready: %s" % last_err)


def isolated_container_name(role):
    """Collision-resistant container name; the pid alone is not unique enough."""
    return "mega2-backup-%s-%s" % (role, secrets.token_hex(8))


def _no_such_container(text):
    lowered = (text or "").lower()
    return "no such container" in lowered or "no such object" in lowered


def _teardown_container(docker, name):
    """`docker rm -f` the known name. A missing container is success."""
    try:
        rc, out, err = _docker_argv(docker, *pg_stop_argv(name))
    except Exception as exc:
        return {
            "ok": False,
            "operation": "docker rm -f",
            "container": name,
            "error": str(exc),
        }
    text = (err or out or "").strip()
    if rc == 0 or _no_such_container(text):
        return {"ok": True, "operation": "docker rm -f", "container": name, "error": ""}
    return {
        "ok": False,
        "operation": "docker rm -f",
        "container": name,
        "error": text or ("rc %s" % rc),
    }


def _attach_cleanup(primary, cleanup):
    if cleanup.get("ok") or not isinstance(primary, BackupError):
        return primary
    primary.cleanup = cleanup
    primary.message = "%s; cleanup %s %s failed: %s" % (
        primary.message,
        cleanup["operation"],
        cleanup["container"],
        cleanup["error"],
    )
    primary.args = (primary.message,)
    return primary


def isolated_pg_export(docker, image, copy_dir, socket_dir, out_dir, databases, user="postgres", live_dir=None, captured=None):
    """Start an isolated server on the writable copy, dump every database, then stop it."""
    databases = list(databases or [])
    if not databases:
        raise BackupError("PG_DATABASES_EMPTY", "isolated PostgreSQL export requires at least one enabled database")
    clone = require_frozen_clone(copy_dir, live_dir=live_dir, symlink_code="PGDATA_SYMLINK")
    if (clone / "postmaster.pid").exists() or (clone / "postmaster.pid").is_symlink():
        raise BackupError("PGDATA_NOT_FROZEN", "frozen clone still contains postmaster.pid")
    copy_dir = str(clone)
    socket_dir = str(ensure_private_dir(socket_dir))
    attempt_dir = allocate_exclusive_dir(out_dir)
    out_dir = str(attempt_dir)
    name = isolated_container_name("pg")
    start = pg_server_argv(image, copy_dir, socket_dir, out_dir, name)
    if _network_mode(start) != "none":
        raise BackupError("EXPORT_NOT_ISOLATED", "pg server must run with --network none")
    if "listen_addresses=" not in start:
        raise BackupError("EXPORT_NOT_ISOLATED", "pg server must disable TCP listeners")
    if ":%s:rw" % PG_DATA_MOUNT not in " ".join(start):
        raise BackupError("PG_COPY_READONLY", "isolated PostgreSQL requires a writable private clone")
    if "PGDATA=%s" % PG_DATA_MOUNT not in start or "postgres" not in start or PG_DATA_MOUNT not in start:
        raise BackupError("PGDATA_MISALIGNED", "PGDATA, clone bind and postgres -D must name the same directory")
    container_id = None
    dumps = []
    primary = None
    result = None
    try:
        rc, out, err = _docker_argv(docker, *start)
        if rc != 0:
            raise BackupError("PG_SERVER_FAILED", "isolated PostgreSQL failed to start: %s" % (err or "").strip())
        container_id = (out or "").strip() or name
        _wait_for_pg_socket(docker, container_id, socket_dir, user=user)
        for database in databases:
            _assert_isolated_identity(docker, container_id, database, captured, user=user)
            argv = pg_export_argv(container_id, database, user=user)
            if captured:
                argv[argv.index("-Fc")] = "-Fp"
                argv[-1] = "%s/%s.sql" % (PG_EXPORT_MOUNT, database)
            rc, dump_out, dump_err = _docker_argv(docker, *argv)
            if rc != 0:
                raise BackupError("PG_EXPORT_FAILED", "pg_dump failed for %s: %s" % (database, (dump_err or "").strip()))
            dump_path = Path(out_dir) / Path(argv[-1]).name
            if dump_path.is_symlink() or not dump_path.is_file() or dump_path.stat().st_size <= 0:
                raise BackupError("PG_EXPORT_MISSING", "pg_dump produced no output for %s" % database)
            dumps.append({"database": database, "dump": str(dump_path), "size": dump_path.stat().st_size})
        vault_state = None
        if captured:
            vault_state = read_vault_state(
                lambda database, sql: _exported_scalars(docker, container_id, database, sql, user=user), databases,
            )
        result = {
            "vault_state": vault_state,
            "databases": list(databases),
            "dumps": dumps,
            "network": "none",
            "socket": str(socket_dir),
            "container": container_id,
            "name": name,
            "copy": copy_dir,
            "out": out_dir,
            "writable": True,
            "user": user,
        }
    except BaseException as exc:
        primary = exc
    cleanup = _teardown_container(docker, name)
    if primary is not None:
        raise _attach_cleanup(primary, cleanup)
    if not cleanup["ok"]:
        raise BackupError(
            "EXPORT_TEARDOWN_FAILED",
            "failed to remove isolated container %s: %s" % (name, cleanup["error"]),
            cleanup=cleanup,
        )
    return result


def _require_object_size(item):
    if "size" not in item:
        raise BackupError("RUSTFS_LISTING_INCOMPLETE", "listing for %s is missing size" % item.get("key"))
    size = item["size"]
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        raise BackupError(
            "RUSTFS_LISTING_INCOMPLETE",
            "listing size for %s must be a nonnegative integer" % item.get("key"),
        )
    return size


def opaque_object_index(objects):
    """Index case-sensitive object keys by opaque ids, in order.

    The sort is byte order, so `Bucket/A` and `bucket/a` stay distinct entries
    and every run produces the same id sequence for the same key set.
    Duplicate keys are refused: they mean the listing itself is broken.
    Size must be present and a nonnegative integer; a missing size is not zero.
    """
    seen = set()
    ordered = []
    for item in objects:
        key = item["key"]
        if key in seen:
            raise BackupError("RUSTFS_DUPLICATE_KEY", "duplicate object key %r" % key)
        seen.add(key)
        ordered.append(item)
    ordered.sort(key=lambda item: item["key"])
    index = {}
    for position, item in enumerate(ordered, start=1):
        index["o%06d" % position] = {
            "key": item["key"],
            "size": _require_object_size(item),
            "sha256": item.get("sha256", ""),
        }
        if item.get("etag"):
            index["o%06d" % position]["etag"] = item["etag"]
    return index


DIGEST_IMAGE_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


RUSTFS_SERVER_IMAGE = (
    "rustfs/rustfs:1.0.7@sha256:69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)


RUSTFS_CLIENT_IMAGE = (
    "rustfs/rc:v0.1.38@sha256:3c080aff53f0d3b06554fd08711d05c80be40bd7e56001874d7df5e18d5ec88a"
)


RUSTFS_DATA_MOUNT = "/data"


RUSTFS_EXPORT_MOUNT = "/export"


RUSTFS_BUCKET = "mega2"


RUSTFS_ACCESS_KEY_DEFAULT = "rustfs"


RUSTFS_SECRET_KEY_DEFAULT = "rustfs_secret"


RUSTFS_ENDPOINT = "http://127.0.0.1:9000"


RUSTFS_DISK_CHECK = "true"


def require_digest_pinned_image(image, *, role):
    """Refuse unpinned tags; backup export may only run inventory digests."""
    text = str(image or "")
    if not DIGEST_IMAGE_RE.match(text):
        raise BackupError("IMAGE_NOT_PINNED", "%s image must be digest-pinned with @sha256: %s" % (role, text))
    return text


def rustfs_server_argv(image, copy_dir, name, access_key=RUSTFS_ACCESS_KEY_DEFAULT):
    """Start the isolated RustFS copy. The secret is not placed in argv."""
    image = require_digest_pinned_image(image, role="rustfs server")
    return [
        "run", "-d", "--name", name, "--network", "none",
        "-e", "RUSTFS_ACCESS_KEY=%s" % access_key,
        "-e", "RUSTFS_SECRET_KEY",
        "-e", "RUSTFS_VOLUMES=%s" % RUSTFS_DATA_MOUNT,
        "-e", "RUSTFS_ADDRESS=0.0.0.0:9000",
        "-e", "RUSTFS_UNSAFE_BYPASS_DISK_CHECK=%s" % RUSTFS_DISK_CHECK,
        "-v", "%s:%s:rw" % (copy_dir, RUSTFS_DATA_MOUNT),
        image,
    ]


def rustfs_ready_argv(container_id):
    return ["exec", container_id, "curl", "-f", "http://127.0.0.1:9000/health"]


def rustfs_get_argv(
    container_id,
    key,
    oid,
    out_dir,
    client_image=RUSTFS_CLIENT_IMAGE,
    access_key=RUSTFS_ACCESS_KEY_DEFAULT,
    bucket=RUSTFS_BUCKET,
    endpoint=RUSTFS_ENDPOINT,
    network=None,
):
    """Stream one exact S3 key. The key travels only in `RUSTFS_OBJECT_KEY`."""
    client_image = require_digest_pinned_image(client_image, role="rustfs client")
    return [
        "run", "--rm", "-i", "--network", network or "container:%s" % container_id,
        "--user", "%d:%d" % (os.getuid(), os.getgid()),
        # The client writes its alias file under HOME; the image's own home
        # belongs to another user.
        "-e", "HOME=/tmp",
        "-e", "RUSTFS_ACCESS_KEY=%s" % access_key,
        "-e", "RUSTFS_ENDPOINT=%s" % endpoint,
        "-e", "RUSTFS_OBJECT_KEY=%s" % key,
        "-v", "%s:%s:rw" % (out_dir, RUSTFS_EXPORT_MOUNT),
        "--entrypoint", "/bin/sh",
        client_image,
        "-c",
        'set -eu; IFS= read -r RUSTFS_SECRET_KEY; export RUSTFS_SECRET_KEY; '
        '/usr/bin/rc alias set isolated "$RUSTFS_ENDPOINT" "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY"; '
        '/usr/bin/rc cp -- "isolated/%s/$RUSTFS_OBJECT_KEY" "/export/objects/$1"' % bucket,
        "rc-get",
        oid,
    ]


S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")


# Read-only client commands. `%s` is the validated bucket name.
RUSTFS_QUERIES = {
    "list": 'ls --recursive --json "isolated/%s"',
    "versions": 'ls --recursive --versions --json "isolated/%s"',
    "versioning": 'version info "isolated/%s" --json',
    "lock": 'bucket lock info "isolated/%s" --json',
}


def rustfs_query(docker, name, *, bucket=RUSTFS_BUCKET, client_image=RUSTFS_CLIENT_IMAGE,
                 access_key=RUSTFS_ACCESS_KEY_DEFAULT, secret_key=RUSTFS_SECRET_KEY_DEFAULT,
                 endpoint=RUSTFS_ENDPOINT, network):
    """Run one read-only S3 query and return its JSON document."""
    client_image = require_digest_pinned_image(client_image, role="rustfs client")
    if not S3_BUCKET_RE.match(str(bucket)):
        raise BackupError("RUSTFS_BUCKET_INVALID", "invalid bucket name %r" % bucket)
    argv = [
        "run", "--rm", "-i", "--network", network,
        "-e", "RUSTFS_ACCESS_KEY=%s" % access_key,
        "-e", "RUSTFS_ENDPOINT=%s" % endpoint,
        "--entrypoint", "/bin/sh",
        client_image,
        "-c",
        'set -eu; IFS= read -r RUSTFS_SECRET_KEY; export RUSTFS_SECRET_KEY; '
        '/usr/bin/rc alias set isolated "$RUSTFS_ENDPOINT" "$RUSTFS_ACCESS_KEY" "$RUSTFS_SECRET_KEY" >/dev/null; '
        "/usr/bin/rc " + RUSTFS_QUERIES[name] % bucket,
        "rc-%s" % name,
    ]
    rc, out, err = _docker_run(docker, argv, stdin=secret_key + "\n")
    if rc != 0:
        raise BackupError("RUSTFS_LISTING_FAILED", "S3 %s of %s failed: %s" % (name, bucket, (err or out or "").strip()))
    try:
        document = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise BackupError("RUSTFS_LISTING_INCOMPLETE", "S3 %s of %s is not JSON" % (name, bucket)) from exc
    if not isinstance(document, dict):
        raise BackupError("RUSTFS_LISTING_INCOMPLETE", "S3 %s of %s is not an object" % (name, bucket))
    return document


def _complete_listing(document):
    """Items of a listing. The client pages internally; a truncated answer is refused."""
    items = document.get("items")
    if document.get("truncated") is not False or not isinstance(items, list):
        raise BackupError("RUSTFS_LISTING_INCOMPLETE", "the S3 listing is truncated or malformed")
    return items


def list_rustfs_objects(docker, **target):
    """Enumerate logical objects through the S3 API; on-disk files are not keys."""
    return [
        {"key": item["key"], "size": item.get("size_bytes"), "etag": item.get("etag")}
        for item in _complete_listing(rustfs_query(docker, "list", **target))
        if item.get("is_dir") is not True
    ]


def probe_external_s3(docker, **target):
    """Measure the capabilities the external S3 policy decides on."""
    versioning = rustfs_query(docker, "versioning", **target)
    locks = ((rustfs_query(docker, "lock", **target).get("data") or {}).get("items")) or []
    if len(locks) != 1 or not isinstance(locks[0].get("object_lock_enabled"), bool):
        raise BackupError("EXTERNAL_S3_UNKNOWN_SHAPE", "the bucket reports no object lock state")
    if versioning.get("enabled") not in (True, False, None) or "status" not in versioning:
        raise BackupError("EXTERNAL_S3_UNKNOWN_SHAPE", "the bucket reports no versioning state")
    # A suspended bucket still keeps the versions written before.
    versioned = versioning["enabled"] is True or versioning["status"] == "Suspended"
    info = {"versioned": versioned, "object_lock": locks[0]["object_lock_enabled"]}
    if versioned:
        # Exporting only current objects loses older versions and delete markers.
        info["destructive_replay"] = any(
            item.get("is_latest") is not True or item.get("is_delete_marker") is not False
            for item in _complete_listing(rustfs_query(docker, "versions", **target))
        )
    return info


def _wait_for_rustfs(docker, container_id, attempts=READY_ATTEMPTS):
    last_err = ""
    for _ in range(attempts):
        rc, out, err = _docker_argv(docker, *rustfs_ready_argv(container_id))
        if rc == 0:
            return {"ready": True}
        last_err = (err or out or "").strip()
        time.sleep(READY_SLEEP_SECONDS)
    raise BackupError("RUSTFS_NOT_READY", "isolated RustFS was not ready: %s" % last_err)


def _package_rustfs_objects(docker, index, out_root, objects_dir, *, container_id, network, client_image,
                            access_key, secret_key, bucket, endpoint=RUSTFS_ENDPOINT):
    """Fetch every indexed key and check the bytes against the listing."""
    packaged = {}
    for oid in sorted(index):
        listed = index[oid]
        key = listed["key"]
        etag = str(listed.get("etag") or "").strip('"').lower()
        if not listed.get("sha256") and not etag:
            raise BackupError("RUSTFS_LISTING_INCOMPLETE", "listing for %s is missing sha256" % key)
        argv = rustfs_get_argv(
            container_id, key, oid, str(out_root), client_image=client_image, access_key=access_key,
            bucket=bucket, endpoint=endpoint, network=network,
        )
        if _network_mode(argv) != network:
            raise BackupError("EXPORT_NOT_ISOLATED", "rustfs export must share the isolated copy namespace")
        rc, _out, err = _docker_run(docker, argv, stdin=secret_key + "\n")
        if rc != 0:
            raise BackupError("RUSTFS_EXPORT_FAILED", "rustfs get failed for %s: %s" % (key, (err or "").strip()))
        dest = objects_dir / oid
        if dest.is_symlink() or not dest.is_file():
            raise BackupError("RUSTFS_EXPORT_MISSING", "opaque object %s was not written for key %s" % (oid, key))
        digest, _ = file_sha256(dest)
        size = dest.stat().st_size
        matches = listed["size"] == size
        if listed.get("sha256"):
            matches = matches and str(listed["sha256"]) == digest
        elif re.fullmatch(r"[0-9a-f]{32}", etag):
            # Only a single-part ETag is the MD5 of the content.
            md5 = hashlib.md5(usedforsecurity=False)
            with open(dest, "rb") as handle:
                for block in iter(lambda: handle.read(STREAM_CHUNK), b""):
                    md5.update(block)
            matches = matches and md5.hexdigest() == etag
        if not matches:
            raise BackupError(
                "RUSTFS_EXPORT_MISMATCH",
                "written object %s does not match listing size/sha256 for key %s" % (oid, key),
            )
        packaged[oid] = {"key": key, "size": size, "sha256": digest}
    return packaged


def external_s3_target(external_s3):
    """Client arguments of a configured external bucket."""
    missing = [key for key in ("endpoint", "bucket", "access_key", "secret_key") if not external_s3.get(key)]
    if missing:
        raise BackupError("EXTERNAL_S3_INCOMPLETE", "external S3 lacks %s" % ",".join(missing))
    return {
        "endpoint": external_s3["endpoint"], "bucket": external_s3["bucket"],
        "access_key": external_s3["access_key"], "secret_key": external_s3["secret_key"],
        "network": external_s3.get("network") or "bridge",
    }


def external_s3_export(docker, external_s3, out_dir):
    """Package an external bucket the policy admits, in the same archive layout."""
    target = external_s3_target(external_s3)
    require_external_s3_export(probe_external_s3(docker, **target), out_dir)
    out_root = allocate_exclusive_dir(out_dir)
    objects_dir = ensure_private_dir(out_root / "objects")
    index = opaque_object_index(list_rustfs_objects(docker, **target))
    packaged = _package_rustfs_objects(
        docker, index, out_root, objects_dir, container_id=None, client_image=RUSTFS_CLIENT_IMAGE, **target,
    )
    write_private_file(out_root / "rustfs-index.json", json.dumps(packaged, indent=2, sort_keys=True) + "\n")
    return packaged


def isolated_rustfs_export(
    docker,
    container_id,
    copy_dir,
    out_dir,
    objects,
    image=RUSTFS_SERVER_IMAGE,
    client_image=RUSTFS_CLIENT_IMAGE,
    access_key=RUSTFS_ACCESS_KEY_DEFAULT,
    secret_key=RUSTFS_SECRET_KEY_DEFAULT,
    bucket=RUSTFS_BUCKET,
    live_dir=None,
):
    """Serve the isolated copy and package every object under `objects/<oid>`.

    With `objects=None` the isolated server itself is listed through S3.
    """
    image = require_digest_pinned_image(image, role="rustfs server")
    client_image = require_digest_pinned_image(client_image, role="rustfs client")
    clone = require_frozen_clone(copy_dir, live_dir=live_dir, symlink_code="RUSTFS_SYMLINK")
    copy_dir = str(clone)
    out_root = allocate_exclusive_dir(out_dir)
    objects_dir = ensure_private_dir(out_root / "objects")
    index = None if objects is None else opaque_object_index(objects)
    name = isolated_container_name("rustfs")
    start = rustfs_server_argv(image, copy_dir, name, access_key=access_key)
    if _network_mode(start) != "none":
        raise BackupError("EXPORT_NOT_ISOLATED", "isolated RustFS copy must run with --network none")
    if ":%s:rw" % RUSTFS_DATA_MOUNT not in " ".join(start):
        raise BackupError("RUSTFS_COPY_READONLY", "isolated RustFS requires a writable private clone")
    isolated_id = None
    packaged = {}
    primary = None
    result = None
    secret_env = {"RUSTFS_SECRET_KEY": secret_key}
    try:
        rc, out, err = _docker_run(docker, start, env=secret_env)
        if rc != 0:
            raise BackupError("RUSTFS_EXPORT_FAILED", "isolated RustFS copy failed to start: %s" % (err or "").strip())
        isolated_id = (out or "").strip() or name
        _wait_for_rustfs(docker, isolated_id)
        network = "container:%s" % isolated_id
        if index is None:
            index = opaque_object_index(list_rustfs_objects(
                docker, bucket=bucket, client_image=client_image, access_key=access_key,
                secret_key=secret_key, network=network,
            ))
        packaged = _package_rustfs_objects(
            docker, index, out_root, objects_dir, container_id=isolated_id, network=network,
            client_image=client_image, access_key=access_key, secret_key=secret_key, bucket=bucket,
        )
        index_path = out_root / "rustfs-index.json"
        write_private_file(index_path, json.dumps(packaged, indent=2, sort_keys=True) + "\n")
        result = {
            "index": packaged,
            "count": len(packaged),
            "network": "container:%s" % isolated_id,
            "out": str(out_root),
            "source_container": container_id,
            "isolated_container": isolated_id,
            "name": name,
            "index_path": str(index_path),
            "members": rustfs_export_members(out_root, packaged),
        }
    except BaseException as exc:
        primary = exc
    cleanup = _teardown_container(docker, name)
    if primary is not None:
        raise _attach_cleanup(primary, cleanup)
    if not cleanup["ok"]:
        raise BackupError(
            "EXPORT_TEARDOWN_FAILED",
            "failed to remove isolated container %s: %s" % (name, cleanup["error"]),
            cleanup=cleanup,
        )
    return result


def rustfs_export_members(out_dir, index=None):
    """Archive members derived strictly from the current index, never surplus files."""
    root = Path(out_dir)
    members = []
    index_path = root / "rustfs-index.json"
    if index is None:
        if not index_path.is_file():
            raise BackupError("RUSTFS_EXPORT_MISSING", "missing rustfs index at %s" % index_path)
        index = json.loads(index_path.read_text(encoding="utf-8"))
    if not isinstance(index, dict):
        raise BackupError("RUSTFS_EXPORT_MISSING", "rustfs index must be an object")
    objects = root / "objects"
    for oid in sorted(index):
        path = objects / oid
        if path.is_symlink() or not path.is_file():
            raise BackupError("RUSTFS_EXPORT_MISSING", "opaque object %s is missing from the current index" % oid)
        members.append({
            "name": "objects/%s" % oid,
            "path": str(path),
            "mode": ARCHIVE_MODE,
            "classification": "payload",
        })
    if not index_path.is_file():
        raise BackupError("RUSTFS_EXPORT_MISSING", "missing rustfs index at %s" % index_path)
    members.append({
        "name": "rustfs-index.json",
        "path": str(index_path),
        "mode": ARCHIVE_MODE,
        "classification": "payload",
    })
    return members


EXTERNAL_S3_POLICY = {
    "unversioned_unlocked": (True, None),
    "versioned_nondestructive": (True, None),
    "versioned_destructive": (False, "EXTERNAL_S3_DESTRUCTIVE_REPLAY"),
    "object_lock": (False, "EXTERNAL_S3_OBJECT_LOCK"),
}


def _require_capability_bool(info, key):
    if not isinstance(info, dict) or key not in info or not isinstance(info.get(key), bool):
        raise BackupError(
            "EXTERNAL_S3_UNKNOWN_SHAPE",
            "external S3 capability %s must be an explicit boolean" % key,
        )
    return info[key]


def classify_bucket(info):
    """Map bucket capabilities onto the shapes the backup must tell apart."""
    versioned = _require_capability_bool(info, "versioned")
    object_lock = _require_capability_bool(info, "object_lock")
    if object_lock:
        return "object_lock"
    if versioned:
        destructive = _require_capability_bool(info, "destructive_replay")
        if destructive:
            return "versioned_destructive"
        return "versioned_nondestructive"
    return "unversioned_unlocked"


def external_s3_required_allowed(info):
    """Independent oracle: unlocked unversioned is allowed; lock and destructive replay are not."""
    versioned = _require_capability_bool(info, "versioned")
    object_lock = _require_capability_bool(info, "object_lock")
    if object_lock:
        return False
    if versioned and _require_capability_bool(info, "destructive_replay"):
        return False
    return True


def external_s3_decision(shape):
    if shape not in EXTERNAL_S3_POLICY:
        raise BackupError("EXTERNAL_S3_UNKNOWN_SHAPE", "unknown bucket shape %r" % shape)
    allowed, code = EXTERNAL_S3_POLICY[shape]
    return {"shape": shape, "allowed": allowed, "code": code}


def require_external_s3_export(info, output_dir=None):
    """Refuse unknown or replay-breaking buckets before any export output is created.

    `output_dir` is never created or written by this check. A refused bucket
    leaves a missing output directory missing.
    """
    if output_dir is not None:
        target = Path(output_dir)
        if target.is_symlink():
            raise BackupError("UNSAFE_PATH", "external S3 output directory must not be a symlink: %s" % target)
    shape = classify_bucket(info)
    decision = external_s3_decision(shape)
    if not decision["allowed"]:
        raise BackupError(
            decision["code"] or "EXTERNAL_S3_REFUSED",
            "external S3 bucket shape %s cannot be exported" % shape,
        )
    return decision


def external_s3_matrix(buckets):
    """Verdicts for a list of bucket capability dicts, counting deviations.

    The required verdict is computed from the bucket capabilities themselves,
    not from a second lookup of `EXTERNAL_S3_POLICY`.  An unlocked unversioned
    bucket is allowed; object lock and versioning that breaks lossless replay
    are refused.
    """
    rows = []
    deviations = 0
    for info in buckets:
        shape = classify_bucket(info)
        decision = external_s3_decision(shape)
        required = external_s3_required_allowed(info)
        deviation = int(bool(decision["allowed"]) != bool(required))
        deviations += deviation
        rows.append({
            "shape": shape,
            "allowed": decision["allowed"],
            "code": decision["code"],
            "required": required,
            "deviation": deviation,
        })
    return {"rows": rows, "deviations": deviations}


CANONICAL_PROVENANCE_NAME = "%s/%s" % (PROVENANCE_DIR, AUTHORITY_ARTIFACT)


def provenance_member(authority_file):
    """Stage `.mega2-authority.json` into the read-only `provenance/` area."""
    source = Path(authority_file)
    if not source.is_file():
        raise BackupError("AUTHORITY_ARTIFACT_MISSING", "no authority artifact at %s" % source)
    return {
        "name": CANONICAL_PROVENANCE_NAME,
        "path": str(source),
        "mode": READ_ONLY_MEMBER_MODE,
        "classification": PROVENANCE_ONLY,
    }


def normalize_member_name(name):
    """Return a strict POSIX archive member name or refuse an unsafe one."""
    if not isinstance(name, str) or name == "" or "\0" in name:
        raise BackupError("ARCHIVE_MEMBER_NAME", "archive member name is empty or contains NUL")
    if name.startswith("/") or name.startswith("\\"):
        raise BackupError("ARCHIVE_MEMBER_NAME", "archive member name must be relative: %s" % name)
    parts = name.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise BackupError("ARCHIVE_MEMBER_NAME", "archive member name is not a normalized POSIX path: %s" % name)
    normalized = posixpath.normpath(name)
    if normalized != name or normalized.startswith("../") or normalized == ".." or posixpath.isabs(normalized):
        raise BackupError("ARCHIVE_MEMBER_NAME", "archive member name failed POSIX normalization: %s" % name)
    return normalized


def directory_members(root, prefix, *, mode=None, classification=None):
    """Member specs for every file under `root`, in case-sensitive path order.

    Symlinks are refused. The source authority artifact is kept in the listing
    so archive assembly can strip it after binding it to the single read-only
    `provenance/.mega2-authority.json` member.
    """
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise BackupError("ARCHIVE_SOURCE_MISSING", "no directory at %s" % root)
    prefix = normalize_member_name(prefix) if prefix else prefix
    members = []
    for path, kind in _iter_tree(root):
        if kind == "symlink":
            rel = path.relative_to(root).as_posix()
            raise BackupError("ARCHIVE_SYMLINK", "refusing symlink in archive source: %s" % rel)
        if kind == "dir":
            continue
        rel = path.relative_to(root).as_posix()
        name = "%s/%s" % (prefix, rel) if prefix else rel
        members.append({
            "name": normalize_member_name(name),
            "path": str(path),
            "mode": mode if mode is not None else mode_of(path),
            "classification": classification or "payload",
        })
    members.sort(key=lambda item: item["name"])
    return members


def _member_bytes(spec):
    if spec.get("path"):
        source = Path(spec["path"])
        if not source.is_file():
            raise BackupError("ARCHIVE_SOURCE_MISSING", "no member source at %s" % source)
        return source.read_bytes()
    data = spec.get("data")
    if isinstance(data, str):
        return data.encode("utf-8")
    return data or b""


def _member_record(spec):
    data = spec.get("data")
    if spec.get("path"):
        source = Path(spec["path"])
        if not source.is_file():
            raise BackupError("ARCHIVE_SOURCE_MISSING", "no member source at %s" % source)
        digest, _ = file_sha256(source)
        size = os.path.getsize(source)
    else:
        payload = data.encode("utf-8") if isinstance(data, str) else (data or b"")
        digest = hashlib.sha256(payload).hexdigest()
        size = len(payload)
    return {
        "name": spec["name"],
        "size": size,
        "sha256": digest,
        "mode": int(spec.get("mode", ARCHIVE_MODE)),
        "classification": spec.get("classification") or "payload",
    }


def _is_source_authority(name):
    return name == AUTHORITY_ARTIFACT or (
        name.endswith("/" + AUTHORITY_ARTIFACT) and name != CANONICAL_PROVENANCE_NAME
    )


def _isolate_archive_members(members):
    """Materialize specs once, bind authority content, and validate names.

    `provenance-only` is reserved for `provenance/.mega2-authority.json`.
    A source `.mega2-authority.json` is stripped only after its bytes match
    the canonical provenance member. Conflicting content is refused.
    """
    specs = list(members)
    payload = []
    provenance = []
    sources = []
    for spec in specs:
        item = dict(spec)
        item["name"] = normalize_member_name(item.get("name"))
        classification = item.get("classification") or "payload"
        if classification == PROVENANCE_ONLY and item["name"] != CANONICAL_PROVENANCE_NAME:
            raise BackupError(
                "AUTHORITY_OUTSIDE_PROVENANCE",
                "provenance-only is reserved for %s" % CANONICAL_PROVENANCE_NAME,
            )
        if item["name"] == CANONICAL_PROVENANCE_NAME:
            item["mode"] = READ_ONLY_MEMBER_MODE
            item["classification"] = PROVENANCE_ONLY
            provenance.append(item)
            continue
        if _is_source_authority(item["name"]):
            sources.append(item)
            continue
        payload.append(item)
    if len(provenance) > 1:
        raise BackupError("AUTHORITY_OUTSIDE_PROVENANCE", "archive must carry a single provenance authority member")
    if sources and not provenance:
        raise BackupError(
            "AUTHORITY_OUTSIDE_PROVENANCE",
            "authority artifact outside provenance/ requires a single provenance/.mega2-authority.json member",
        )
    if provenance:
        canonical = _member_bytes(provenance[0])
        for source in sources:
            if _member_bytes(source) != canonical:
                raise BackupError(
                    "AUTHORITY_CONTENT_MISMATCH",
                    "source authority content does not match %s" % CANONICAL_PROVENANCE_NAME,
                )
    assembled = payload + provenance
    seen = set()
    for item in assembled:
        name = item["name"]
        if name == "manifest.json":
            raise BackupError("ARCHIVE_MEMBER_NAME", "archive member name manifest.json is reserved")
        if name in seen:
            raise BackupError("ARCHIVE_MEMBER_NAME", "duplicate archive member name %s" % name)
        seen.add(name)
    assert_restore_member_names_unique(seen, code="ARCHIVE_MEMBER_UNSAFE", detail="%s collides with %s")
    return assembled


def _archive_lock(path):
    # Serialize publication without racing unlink/reopen of a lock file.
    handle = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def archive_anchor_path(path):
    """Sidecar written beside the archive; it covers the index bytes."""
    return Path(str(path) + ".sha256")


def write_archive(path, members, *, bundle_kind=BUNDLE_KIND_BACKUP, extra=None, require_provenance=False):
    """Write a `0600` `.tar.gz` whose first member is the archive index.

    The member list is materialized once.  Publication writes a same-directory
    exclusive `0600` staging file and replaces the destination only after the
    archive is complete, so a failed retry never truncates a prior backup and a
    symlink destination is refused.  Digest and size are taken from that
    staging file before `os.replace`, and writers of the same destination are
    serialized with a lock.  Component-only archives may omit provenance; a
    complete backup sets `require_provenance=True` and must include the
    canonical `0400` provenance member.
    """
    members = _isolate_archive_members(members)
    if require_provenance:
        canonical = [
            item for item in members
            if item.get("name") == CANONICAL_PROVENANCE_NAME
            and item.get("classification") == PROVENANCE_ONLY
            and int(item.get("mode", 0)) == READ_ONLY_MEMBER_MODE
        ]
        if len(canonical) != 1:
            raise BackupError(
                "AUTHORITY_OUTSIDE_PROVENANCE",
                "complete backup requires exactly one provenance/.mega2-authority.json member",
            )
    records = [_member_record(spec) for spec in members]
    index = {
        "schema": ARCHIVE_SCHEMA,
        "bundle_kind": bundle_kind,
        "created_at": utc_now(),
        "members": records,
        "extra": _identity_extra_from_members(members, records, extra),
    }
    payload = (json.dumps(index, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    path = Path(path)
    ensure_private_dir(path.parent)
    refuse_unusable_archive_index(payload)
    lock_handle = _archive_lock(path)
    try:
        anchor = archive_anchor_path(path)
        if path.is_symlink() or anchor.is_symlink():
            raise BackupError("ARCHIVE_SYMLINK", "archive pair must not contain a symlink")
        if anchor.exists() and not anchor.is_file():
            raise BackupError("ARCHIVE_ANCHOR_UNSAFE", "index anchor is not a regular file")
        return _publish_archive_pair(path, anchor, members, records, index, payload)
    finally:
        fcntl.flock(lock_handle, fcntl.LOCK_UN)
        os.close(lock_handle)


WRITE_BIT_MASK = 0o222


PG_WRITE_COUNTERS = ("tup_inserted", "tup_updated", "tup_deleted")


def _inspect_container(docker, ref):
    rc, out, err = _docker_argv(docker, "inspect", ref)
    if rc != 0:
        return None, (err or out or "").strip()
    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "inspect of %s returned invalid JSON: %s" % (ref, exc)) from exc
    raw = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(raw, dict):
        raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "inspect of %s returned no container object" % ref)
    return raw, ""


def _container_digest_record(raw, service):
    state = raw.get("State") if isinstance(raw.get("State"), dict) else {}
    record = {
        "id": raw.get("Id"),
        "image_id": raw.get("Image"),
        "status": state.get("Status"),
    }
    missing = [field for field in CONTAINER_DIGEST_FIELDS if not isinstance(record.get(field), str) or not record.get(field)]
    if missing:
        raise BackupError(
            "BACKUP_CONSISTENCY_VIOLATED",
            "container digest for %s is missing %s" % (service, ",".join(missing)),
        )
    return {field: record[field] for field in CONTAINER_DIGEST_FIELDS}


def container_digest(docker, fence_state):
    """Three-field digest of every controlled container, including recorded absences.

    Present services are inspected by the recorded container id. A disappearance,
    an appearance of a service recorded absent, or a missing digest field is
    ``BACKUP_CONSISTENCY_VIOLATED``.
    """
    validate_fence_state(fence_state)
    records = {}
    for service in _present_services(fence_state):
        snapshot = fence_state["services"][service]
        raw, detail = _inspect_container(docker, snapshot["cid"])
        if raw is None:
            raise BackupError(
                "BACKUP_CONSISTENCY_VIOLATED",
                "controlled container %s disappeared: %s" % (service, detail),
            )
        records[service] = _container_digest_record(raw, service)
        if records[service]["id"] != snapshot["cid"]:
            raise BackupError(
                "BACKUP_CONSISTENCY_VIOLATED",
                "controlled container %s changed identity from %s to %s" % (service, snapshot["cid"], records[service]["id"]),
            )
    for service in fence_state.get("absent_services") or ():
        try:
            raw = resolve_site_container(docker, service, fence_state.get("project") or "mega2")
        except BackupError as exc:
            # Only a confirmed absence counts; a daemon error proves nothing.
            raise BackupError(
                "BACKUP_CONSISTENCY_VIOLATED",
                "the absence of %s could not be confirmed: %s" % (service, exc),
            ) from exc
        if raw is not None:
            raise BackupError(
                "BACKUP_CONSISTENCY_VIOLATED",
                "service %s appeared after the baseline although it was recorded absent" % service,
            )
        records[service] = {"id": None, "image_id": None, "status": "absent"}
    digest = hashlib.sha256(json.dumps(records, sort_keys=True).encode("utf-8")).hexdigest()
    return {"digest": digest, "records": records, "fields": list(CONTAINER_DIGEST_FIELDS)}


def _walk_entries(root):
    root = Path(root)
    entries = [root]
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False, onerror=_raise_walk_error):
        base = Path(dirpath)
        for name in list(dirnames):
            candidate = base / name
            entries.append(candidate)
            if candidate.is_symlink():
                dirnames.remove(name)
        for name in filenames:
            entries.append(base / name)
    return entries


def bind_tree_digest(root):
    """Digest bind paths, types, modes, symlink targets, sizes and content.

    The root itself is included, so a root chmod or a new empty directory is drift.
    """
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "no bind tree at %s" % root)
    entries = []
    for path in sorted(_walk_entries(root), key=lambda item: "." if item == root else item.relative_to(root).as_posix()):
        rel = "." if path == root else path.relative_to(root).as_posix()
        if path.is_symlink():
            info = os.lstat(path)
            entries.append({
                "path": rel,
                "type": "link",
                "target": os.readlink(path),
                "mode": stat.S_IMODE(info.st_mode),
            })
        elif path.is_dir():
            entries.append({"path": rel, "type": "dir", "mode": mode_of(path)})
        elif path.is_file():
            digest, _ = file_sha256(path)
            entries.append({
                "path": rel,
                "type": "file",
                "mode": mode_of(path),
                "size": os.path.getsize(path),
                "sha256": digest,
            })
        else:
            raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "unsupported bind entry %s" % rel)
    digest = hashlib.sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()
    return {"digest": digest, "entries": entries}


def mega2_write_bits_digest(root):
    """Digest POSIX write bits (``0o222``) under ``/var/lib/mega2``, including the root."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "no runtime directory at %s" % root)
    modes = {}
    for path in _walk_entries(root):
        rel = "." if path == root else path.relative_to(root).as_posix()
        info = os.lstat(path)
        modes[rel] = stat.S_IMODE(info.st_mode) & WRITE_BIT_MASK
    digest = hashlib.sha256(json.dumps(modes, sort_keys=True).encode("utf-8")).hexdigest()
    return {"digest": digest, "modes": modes}


def _require_managed_dbs(managed_dbs):
    databases = list(managed_dbs or [])
    if not databases or any(not isinstance(name, str) or not name for name in databases):
        raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "managed database set is empty or invalid")
    if len(set(databases)) != len(databases):
        raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "managed database set contains duplicates")
    return databases


def pg_stats_snapshot(pg, managed_dbs):
    """Sample tuple write counters and ``stats_reset`` for every managed database.

    ``xact_commit`` is recorded for diagnosis only. Writes are the tuple counters.
    """
    databases = {}
    for database in _require_managed_dbs(managed_dbs):
        rows = pg.query(
            "SELECT datname, xact_commit, tup_inserted, tup_updated, tup_deleted, "
            "stats_reset::text AS stats_reset FROM pg_stat_database WHERE datname = %s",
            (database,),
        )
        if not rows:
            raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "no statistics row for %s" % database)
        row = rows[0]
        if row.get("datname") != database:
            raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "statistics row is for another database")
        sample = {"stats_reset": row.get("stats_reset"), "xact_commit": row.get("xact_commit")}
        # NULL means "never reset", the normal state. It is compared like any value.
        if "stats_reset" not in row or sample["stats_reset"] == "":
            raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "stats_reset is missing for %s" % database)
        for field in PG_WRITE_COUNTERS:
            value = row.get(field)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise BackupError("BACKUP_CONSISTENCY_VIOLATED", "%s for %s is not a nonnegative integer" % (field, database))
            sample[field] = value
        databases[database] = sample
    return {"databases": databases, "managed_dbs": list(databases)}


def pg_stats_delta(t0, t1, managed_dbs=None):
    """Compare tuple counters and ``stats_reset``. Both samples must be complete."""
    before = (t0 or {}).get("databases") or {}
    after = (t1 or {}).get("databases") or {}
    expected = list(managed_dbs or (t0 or {}).get("managed_dbs") or [])
    drift = []
    reset_changed = []
    write_delta = 0
    if not expected:
        drift.append("managed_dbs")
    if set(before) != set(expected) or set(after) != set(expected):
        drift.append("database_set")
    for database in expected:
        if database not in before or database not in after:
            drift.append(database)
            continue
        for field in PG_WRITE_COUNTERS:
            delta = int(after[database].get(field) or 0) - int(before[database].get(field) or 0)
            write_delta += abs(delta)
            if delta != 0:
                drift.append("%s.%s" % (database, field))
        if "stats_reset" not in after[database] or "stats_reset" not in before[database]:
            drift.append("%s.stats_reset" % database)
        elif after[database]["stats_reset"] != before[database]["stats_reset"]:
            reset_changed.append(database)
    return {
        "write_delta": write_delta,
        "reset_changed": reset_changed,
        "drift": drift,
        "ok": write_delta == 0 and not reset_changed and not drift,
    }


def tail_verification(before, after):
    """Refuse any t0 to t1 digest drift with ``BACKUP_CONSISTENCY_VIOLATED``."""
    drift = []
    for key in ("containers", "bind_tree", "mega2_write_bits"):
        if key not in before or key not in after or before[key].get("digest") != after[key].get("digest"):
            drift.append(key)
    stats = pg_stats_delta(before.get("pg_stats") or {}, after.get("pg_stats") or {}, before.get("managed_dbs"))
    if not stats["ok"]:
        drift.append("pg_stats")
    if drift:
        raise BackupError(
            "BACKUP_CONSISTENCY_VIOLATED",
            "tail check found digest drift in: %s" % ",".join(drift),
        )
    return {
        "ok": True,
        "checked": ["containers", "bind_tree", "mega2_write_bits", "pg_stats"],
        "pg_stats": stats,
    }


def capture_tail_baseline(docker, fence_state, *, bind_root, mega2_root, pg, managed_dbs):
    """Capture the t0 digests that the tail check re-reads before export completes."""
    databases = _require_managed_dbs(managed_dbs)
    return {
        "containers": container_digest(docker, fence_state),
        "bind_tree": bind_tree_digest(bind_root),
        "mega2_write_bits": mega2_write_bits_digest(mega2_root),
        "pg_stats": pg_stats_snapshot(pg, databases),
        "managed_dbs": databases,
    }


def _aof_manifest_targets(redis_dir):
    manifest = Path(redis_dir) / "appendonlydir" / "appendonly.aof.manifest"
    if not manifest.is_file() or manifest.is_symlink():
        return []
    targets = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "file":
            targets.append(parts[1])
    return targets


def redis_persistence_members(redis_dir):
    """Archive members for a complete Redis persistence snapshot, stored ``0600``."""
    root = Path(redis_dir)
    members = directory_members(root, "redis", mode=ARCHIVE_MODE)
    names = [Path(spec["path"]).relative_to(root).as_posix() for spec in members]
    has_rdb = any(name == "dump.rdb" or name.endswith(".rdb") for name in names)
    has_aof = any(name.endswith(".aof") or name.endswith(".manifest") or ".aof." in Path(name).name for name in names)
    if not has_rdb and not has_aof:
        raise BackupError("REDIS_PERSISTENCE_MISSING", "no RDB or AOF persistence artifact under %s" % root)
    for target in _aof_manifest_targets(root):
        candidate = root / "appendonlydir" / target
        if candidate.is_symlink() or not candidate.is_file():
            raise BackupError(
                "REDIS_PERSISTENCE_INCOMPLETE",
                "AOF manifest references missing segment %s" % target,
            )
    return members


def restore_external_pg_after_tail_failure(pg, fence_state):
    """Return the external PG preimage in reverse apply_order after a tail failure."""
    state = fence_state.get("external_pg_lock_state") if isinstance(fence_state, dict) else None
    if not isinstance(state, dict) or not state:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "the fence state carries no external_pg_lock_state")
    if state.get("topology") == "internal":
        return {"restored": [], "order": [], "topology": "internal"}
    return restore_external_pg_lock_state(pg, state)


def run_consistent_export(docker, fence_state, *, bind_root, mega2_root, pg, managed_dbs, export_phase):
    """Run ``t0 -> export -> t1`` and restore the PG preimage before any failure escapes."""
    before = None
    try:
        before = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=managed_dbs
        )
        exported = export_phase()
        after = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=managed_dbs
        )
        return {"export": exported, "tail": tail_verification(before, after), "baseline": before}
    except Exception as primary:
        try:
            restored = restore_external_pg_after_tail_failure(pg, fence_state)
        except Exception as restore_exc:
            evidence = {
                "primary": getattr(primary, "code", type(primary).__name__),
                "restore": getattr(restore_exc, "code", type(restore_exc).__name__),
                "restore_error": str(restore_exc),
            }
            raise BackupError(
                getattr(primary, "code", "BACKUP_CONSISTENCY_VIOLATED"),
                "%s; external PG restore failed: %s" % (primary, restore_exc),
                cleanup=evidence,
            ) from primary
        if isinstance(primary, BackupError):
            primary.cleanup = {"restored": restored}
            raise
        raise



def runtime_members(mega2_root, *, prefix="runtime/var-lib-mega2"):
    """Regular files under `/var/lib/mega2`, stored as `0600` archive members.

    Nested paths are kept. A symlink is refused with `ARCHIVE_SYMLINK` rather
    than skipped. Empty directories are not separate archive members.
    """
    return directory_members(mega2_root, prefix, mode=ARCHIVE_MODE)


def bundle_kind_of(archive_record):
    return (archive_record.get("index") or {}).get("bundle_kind")


def assert_bundle_kind(archive_record, expected=BUNDLE_KIND_BACKUP):
    """A formal export is `bundle_kind="backup"`; a drill bundle is refused."""
    kind = bundle_kind_of(archive_record)
    if kind != expected:
        raise BackupError("BUNDLE_KIND_MISMATCH", "expected bundle_kind=%r, found %r" % (expected, kind))
    return kind


def delete_partial_archive(path):
    """Remove a half-written `.tar.gz`. A symlink is refused and never followed.

    A missing path returns `False`. After a successful unlink the parent
    directory is fsynced.
    """
    path = Path(path)
    if path.is_symlink():
        raise BackupError("ARCHIVE_SYMLINK", "refusing to remove a symlinked archive path: %s" % path)
    if not path.exists():
        return False
    if not path.is_file():
        raise BackupError("UNSAFE_PATH", "archive path is not a regular file: %s" % path)
    path.unlink()
    archive_anchor_path(path).unlink(missing_ok=True)
    _fsync_dir(path.parent)
    return True


def _raise_after_cleanup(primary, cleanup_exc):
    evidence = {
        "primary": getattr(primary, "code", type(primary).__name__),
        "cleanup": getattr(cleanup_exc, "code", type(cleanup_exc).__name__),
        "cleanup_error": str(cleanup_exc),
    }
    if isinstance(cleanup_exc, BackupError) and cleanup_exc.cleanup is not None:
        evidence["cleanup_detail"] = cleanup_exc.cleanup
    raise BackupError(
        getattr(primary, "code", "BACKUP_CONSISTENCY_VIOLATED"),
        "%s; export cleanup failed: %s" % (primary, cleanup_exc),
        cleanup=evidence,
    ) from primary


def abort_export(archive_path, pg, fence_state):
    """Delete a partial archive and restore the external PG preimage.

    An empty lock state is refused with `EXTERNAL_PG_LOCK_STATE_MISSING` and
    issues no SQL. Otherwise deletion, including the parent fsync, is attempted
    first. Restoration then runs even when deletion or the directory sync
    fails. A cleanup error is re-raised only after restoration has been
    attempted.
    """
    state = fence_state.get("external_pg_lock_state") if isinstance(fence_state, dict) else None
    if not isinstance(state, dict) or not state:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "the fence state carries no external_pg_lock_state")
    removed = False
    cleanup_error = None
    try:
        removed = delete_partial_archive(archive_path)
    except (BackupError, OSError) as exc:
        cleanup_error = exc
    restore_error = None
    restored = None
    try:
        restored = restore_external_pg_after_tail_failure(pg, fence_state)
    except Exception as exc:
        restore_error = exc
    if cleanup_error is not None and restore_error is not None:
        raise BackupError(
            getattr(cleanup_error, "code", type(cleanup_error).__name__),
            "%s; external PG restore failed: %s" % (cleanup_error, restore_error),
            cleanup={
                "restore": getattr(restore_error, "code", type(restore_error).__name__),
                "restore_error": str(restore_error),
            },
        ) from cleanup_error
    if cleanup_error is not None:
        raise cleanup_error
    if restore_error is not None:
        raise restore_error
    return {
        "archive_removed": removed,
        "restored": restored["restored"],
        "order": restored["order"],
        "maintenance_untouched": restored.get("maintenance_untouched"),
    }


def finalize_export(before, after, archive_path, pg, fence_state):
    """Run the tail check and, on refusal, delete the archive and restore PG."""
    try:
        return tail_verification(before, after)
    except Exception as primary:
        try:
            aborted = abort_export(archive_path, pg, fence_state)
        except Exception as cleanup_exc:
            _raise_after_cleanup(primary, cleanup_exc)
        if isinstance(primary, BackupError):
            primary.cleanup = {"restored": aborted}
        raise


def export_formal_backup(
    docker,
    fence_state,
    *,
    bind_root,
    mega2_root,
    pg,
    managed_dbs,
    archive_path,
    members=None,
    extra=None,
):
    """Publish a formal `bundle_kind="backup"` archive only after the tail check.

    The archive includes every regular file under `mega2_root`. `write_archive`
    stages an exclusive `0600` file and replaces the destination only after the
    archive is complete. A failure after that publication deletes the archive
    this operation wrote and restores the external PG preimage. Deletion or
    fsync failure does not skip restoration. The `backup` CLI stays closed.
    """
    archive_path = Path(archive_path)
    existed_before = _destination_is_occupied(archive_path)
    published = False
    try:
        before = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=managed_dbs
        )
        payload = list(members or [])
        payload.extend(runtime_members(mega2_root))
        try:
            record = write_archive(
                archive_path, payload, bundle_kind=BUNDLE_KIND_BACKUP, extra=extra
            )
        except Exception:
            if not existed_before and _destination_is_occupied(archive_path):
                published = True
            raise
        published = True
        assert_bundle_kind(record)
        after = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=managed_dbs
        )
        tail = tail_verification(before, after)
        return {"export": record, "tail": tail, "baseline": before}
    except Exception as primary:
        try:
            if published:
                restored = abort_export(archive_path, pg, fence_state)
            else:
                restored = restore_external_pg_after_tail_failure(pg, fence_state)
        except Exception as cleanup_exc:
            _raise_after_cleanup(primary, cleanup_exc)
        if isinstance(primary, BackupError):
            primary.cleanup = {"restored": restored}
        raise



def _retry_limit(raw):
    """Bounded `on-failure` retry count from a raw inspect document, else None."""
    if not isinstance(raw, dict):
        return None
    host = raw.get("HostConfig") or {}
    policy = host.get("RestartPolicy") or {}
    if policy.get("Name") != "on-failure":
        return None
    limit = policy.get("MaximumRetryCount")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return None
    return limit


def _yaml_quote(value):
    text = str(value)
    if any(char in text for char in "\n\r\0"):
        raise BackupError("ROLLBACK_COMPOSE_DRIFT", "rollback compose value is not a single line")
    return json.dumps(text.replace("$", "$$"))


def _compose_labels(raw):
    cfg = raw.get("Config") if isinstance(raw, dict) and isinstance(raw.get("Config"), dict) else {}
    labels = cfg.get("Labels") if isinstance(cfg.get("Labels"), dict) else {}
    return labels


def _compose_service_name(raw, container_name):
    """Compose service key, kept separate from the container name."""
    service = _compose_labels(raw).get("com.docker.compose.service")
    if isinstance(service, str) and service.strip():
        return service.strip()
    return container_name


def _bind_source(spec):
    text = str(spec or "")
    if not text:
        return ""
    if text.startswith("/"):
        rest = text[1:]
        slash = rest.find(":/")
        return text[: slash + 1] if slash >= 0 else text.split(":", 1)[0]
    return text.split(":", 1)[0]


def _bind_target(spec):
    text = str(spec or "")
    source = _bind_source(text)
    if not source or not text.startswith(source + ":"):
        return ""
    rest = text[len(source) + 1 :]
    return rest.split(":", 1)[0]


def _is_named_volume(source):
    text = str(source or "")
    return bool(text) and not text.startswith("/") and not text.startswith(".") and not text.startswith("~")


def _mount_spec(source, target, read_only):
    spec = "%s:%s" % (source, target)
    if read_only:
        spec += ":ro"
    return spec


def _captured_mounts(raw):
    """Merge Binds and Mounts, keeping read-only mode and named volumes."""
    host = raw.get("HostConfig") if isinstance(raw.get("HostConfig"), dict) else {}
    binds = []
    seen = set()
    raw_binds = host.get("Binds")
    if isinstance(raw_binds, list):
        for item in raw_binds:
            if not item:
                continue
            spec = str(item)
            binds.append(spec)
            target = _bind_target(spec)
            if target:
                seen.add(target)
    mounts = raw.get("Mounts")
    if isinstance(mounts, list):
        for mount in mounts:
            if not isinstance(mount, dict):
                continue
            target = mount.get("Destination")
            if not target or target in seen:
                continue
            kind = mount.get("Type")
            if kind == "volume" and mount.get("Name"):
                source = mount.get("Name")
            else:
                source = mount.get("Source") or mount.get("Name")
            if not source:
                continue
            binds.append(_mount_spec(source, target, mount.get("RW") is False))
            seen.add(target)
    return binds


def _network_aliases(raw):
    settings = raw.get("NetworkSettings") if isinstance(raw.get("NetworkSettings"), dict) else {}
    networks = settings.get("Networks") if isinstance(settings.get("Networks"), dict) else {}
    aliases = []
    for info in networks.values():
        if not isinstance(info, dict):
            continue
        for alias in info.get("Aliases") or ():
            text = str(alias)
            if text and text not in aliases:
                aliases.append(text)
    return aliases


def _runtime_config(raw, name):
    """Container name plus the runtime shape required to rebuild the old generation."""
    config = {"container_name": name, "compose_service": name}
    if not isinstance(raw, dict):
        return config
    host = raw.get("HostConfig") if isinstance(raw.get("HostConfig"), dict) else {}
    cfg = raw.get("Config") if isinstance(raw.get("Config"), dict) else {}
    config["compose_service"] = _compose_service_name(raw, name)
    project = _compose_labels(raw).get("com.docker.compose.project")
    if isinstance(project, str) and project.strip():
        config["compose_project"] = project.strip()
    mode = host.get("NetworkMode")
    if isinstance(mode, str) and mode:
        config["network_mode"] = mode
    aliases = _network_aliases(raw)
    if aliases:
        config["aliases"] = aliases
    binds = _captured_mounts(raw)
    if binds:
        config["binds"] = binds
    if isinstance(cfg.get("Env"), list):
        config["env"] = [str(item) for item in cfg["Env"]]
    if isinstance(cfg.get("Cmd"), list) and cfg.get("Cmd"):
        config["command"] = [str(item) for item in cfg["Cmd"]]
    if isinstance(cfg.get("Entrypoint"), list) and cfg.get("Entrypoint"):
        config["entrypoint"] = [str(item) for item in cfg["Entrypoint"]]
    if isinstance(cfg.get("User"), str) and cfg.get("User"):
        config["user"] = cfg["User"]
    if isinstance(cfg.get("WorkingDir"), str) and cfg.get("WorkingDir"):
        config["working_dir"] = cfg["WorkingDir"]
    if isinstance(cfg.get("Healthcheck"), dict) and cfg.get("Healthcheck"):
        config["healthcheck"] = cfg["Healthcheck"]
    if isinstance(cfg.get("Labels"), dict) and cfg.get("Labels"):
        config["labels"] = {str(key): str(value) for key, value in cfg["Labels"].items()}
    ports = host.get("PortBindings")
    if isinstance(ports, dict) and ports:
        config["ports"] = ports
    return config


def _service_config(fence_state, name):
    configs = fence_state.get("service_config") or {}
    config = configs.get(name) or {}
    return config if isinstance(config, dict) else {}


def _compose_key(fence_state, name):
    config = _service_config(fence_state, name)
    service = config.get("compose_service") or name
    return str(service)


def _render_runtime_compose(fence_state):
    """Rebuild without the original Compose file using captured runtime settings."""
    lines = ["services:"]
    volumes, networks = set(), set()
    for name in _present_services(fence_state):
        cfg = _service_config(fence_state, name)
        service = validate_name_token(_compose_key(fence_state, name), "service")
        image = fence_state["services"][name]["image_id"]
        if not image or any(c.isspace() for c in image):
            raise BackupError("ROLLBACK_COMPOSE_DRIFT")
        lines.extend(["  %s:" % service, "    image: %s" % image, "    pull_policy: never",
                      "    restart: \"no\"", "    container_name: %s" % _yaml_quote(cfg.get("container_name", name))])
        for key in ("user", "working_dir"):
            if cfg.get(key):
                lines.append("    %s: %s" % (key, _yaml_quote(cfg[key])))
        for key in ("entrypoint", "command", "binds"):
            if cfg.get(key):
                lines.append("    %s:" % ("volumes" if key == "binds" else key))
                for item in cfg[key]:
                    lines.append("      - %s" % _yaml_quote(item))
                    if key == "binds" and _is_named_volume(_bind_source(item)):
                        volumes.add(validate_name_token(_bind_source(item), "volume"))
        if cfg.get("env"):
            lines.append("    environment:")
            for pair in cfg["env"]:
                key, _, value = pair.partition("=")
                lines.append("      %s: %s" % (_yaml_quote(key), _yaml_quote(value)))
        mode = cfg.get("network_mode")
        if mode and cfg.get("aliases") and mode not in ("bridge", "default", "host", "none"):
            networks.add(validate_name_token(mode, "network"))
            lines.extend(["    networks:", "      %s:" % mode, "        aliases:"])
            lines.extend("          - %s" % _yaml_quote(alias) for alias in cfg["aliases"])
        elif mode:
            lines.append("    network_mode: %s" % _yaml_quote(mode))
        ports = _recovery_ports({"PortBindings": cfg.get("ports")})
        if ports:
            lines.extend(["    ports:", *ports])
        if cfg.get("healthcheck"):
            lines.extend(_healthcheck_lines(cfg["healthcheck"]))
    for field, resources in (("volumes", volumes), ("networks", networks)):
        if resources:
            lines.append(field + ":")
            for resource in sorted(resources):
                lines.extend(["  %s:" % resource, "    external: true"])
    return "\n".join(lines) + "\n"


def compose_duration(value):
    """Render Docker's integer nanoseconds as an exact Compose duration string."""
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        return None
    for unit, size in (("s", 1000000000), ("ms", 1000000), ("us", 1000)):
        if value % size == 0:
            return "%d%s" % (value // size, unit)
    return "%dns" % value


HEALTHCHECK_DURATIONS = (
    ("Interval", "interval"), ("Timeout", "timeout"),
    ("StartPeriod", "start_period"), ("StartInterval", "start_interval"),
)


def _healthcheck_lines(health):
    lines = ["    healthcheck:"]
    test = health.get("Test")
    if isinstance(test, list) and test:
        lines.append("      test:")
        for item in test:
            lines.append("        - %s" % _yaml_quote(item))
    for source, dest in HEALTHCHECK_DURATIONS:
        duration = compose_duration(health.get(source))
        if duration:
            lines.append("      %s: %s" % (dest, duration))
    retries = health.get("Retries")
    if isinstance(retries, int) and not isinstance(retries, bool) and retries > 0:
        lines.append("      retries: %d" % retries)
    return lines if len(lines) > 1 else []


def rollback_image_is_latest(image):
    text = str(image or "").strip().strip("\"'")
    return text == "latest" or text.endswith(":latest")


def _plain_identifier(name):
    text = str(name)
    if not text or text[0].isdigit() or not all(char.isalnum() or char == "_" for char in text):
        raise BackupError("UNSAFE_IDENTIFIER", "refusing to quote identifier %r" % name)
    return text


def _identifier(name):
    return quote_pg_ident(_plain_identifier(name))


def _acl_has_public_connect(datacl):
    """`datacl` NULL means the default ACL, where PUBLIC may connect."""
    if datacl is None:
        return True
    if isinstance(datacl, str):
        datacl = _parse_acl_text(datacl)
    return _public_grant(datacl)[0]


PG_REMAINING_SQL = (
    "SELECT count(*) AS remaining FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)


def confirm_scoped_quiescence(pg, managed_dbs, managed_roles, drain_result):
    """Refuse the drain unless every scoped backend died and none remain."""
    terminated = list((drain_result or {}).get("terminated") or ())
    if any(flag is not True for flag in terminated):
        raise BackupError(
            "EXTERNAL_PG_DRAIN_INCOMPLETE",
            "drain left a scoped backend alive: %s" % terminated,
        )
    rows = pg.query(PG_REMAINING_SQL, (list(managed_dbs), list(managed_roles)))
    if not isinstance(rows, (list, tuple)) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BackupError("EXTERNAL_PG_DRAIN_INCOMPLETE", "remaining-session evidence is missing")
    remaining = rows[0].get("remaining")
    if remaining is None or isinstance(remaining, bool) or not isinstance(remaining, int) or remaining != 0:
        raise BackupError(
            "EXTERNAL_PG_DRAIN_INCOMPLETE",
            "scoped writers remain after drain: %r" % (remaining,),
        )
    return remaining


def _runtime_snapshot(raw):
    """Read live status independently of prepared rollback metadata."""
    state = raw.get("State") or {}
    policy = (raw.get("HostConfig") or {}).get("RestartPolicy") or {}
    if not isinstance(state.get("Running"), bool):
        raise BackupError("BACKUP_WAS_RUNNING_INVALID")
    if not raw.get("Id") or not state.get("Status") or not policy.get("Name"):
        raise _snapshot_incomplete("missing live service identity or status")
    return {"id": raw["Id"], "name": _container_name(raw), "running": state["Running"],
            "status": state["Status"], "restart_policy": policy["Name"]}


def recheck_fenced_barrier(docker, fence_state):
    """Re-read each fenced container id and the three barrier fields.

    A container that is running, restarted or replaced is refused even when
    two later samples happen to agree with each other.
    """
    fields = {}
    for name in _present_services(fence_state):
        recorded = fence_state["services"][name]
        try:
            raw = inspect_container(docker, recorded.get("cid") or name)
        except BackupError as exc:
            raise BackupError(
                "BACKUP_BARRIER_OPEN", "the fenced container of %s is gone or unreadable: %s" % (name, exc),
            ) from exc
        snapshot = _runtime_snapshot(raw)
        if snapshot["id"] != recorded.get("cid"):
            raise BackupError(
                "BACKUP_BARRIER_OPEN",
                "%s was replaced: recorded %s, live %s" % (name, recorded.get("cid"), snapshot["id"]),
            )
        if snapshot["running"] is not False or snapshot["restart_policy"] != "no" or snapshot["status"] not in STOPPED_STATES:
            raise BackupError(
                "BACKUP_BARRIER_OPEN",
                "%s is not stopped and locked: running=%r policy=%r status=%r"
                % (name, snapshot["running"], snapshot["restart_policy"], snapshot["status"]),
            )
        fields[name] = {field: snapshot[field] for field in BARRIER_FIELDS}
        fields[name]["id"] = snapshot["id"]
    return fields


def require_closed_barrier(barrier, fence_state, docker=None):
    """Export may start only when the barrier closed every present service."""
    present = _present_services(fence_state)
    if not isinstance(barrier, dict):
        raise BackupError("BACKUP_BARRIER_OPEN", "export requires a closed stop barrier")
    locked = barrier.get("locked")
    if not isinstance(locked, dict) or set(locked) != set(present):
        raise BackupError(
            "BACKUP_BARRIER_OPEN",
            "stop barrier evidence does not cover exactly %s" % ",".join(present),
        )
    if barrier.get("open") or not all(locked.get(name) is True for name in present):
        raise BackupError("BACKUP_BARRIER_OPEN", "export requires a closed stop barrier")
    if docker is not None:
        recheck_fenced_barrier(docker, fence_state)
    return barrier


def freeze_backup_scope(managed_dbs, managed_roles, fence_state, *, maintenance_db=None):
    """Freeze the managed database list once, against the lock evidence."""
    lock = fence_state.get("external_pg_lock_state")
    if not isinstance(lock, dict) or not lock:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "the fence state carries no external_pg_lock_state")
    order = list(lock.get("apply_order") or ())
    preimage = lock.get("preimage") if isinstance(lock.get("preimage"), dict) else {}
    roles = list(managed_roles or ())
    databases = list(managed_dbs or ())
    if not roles:
        raise BackupError("EXTERNAL_PG_ROLE_SCOPE_EMPTY", "managed roles must be a non-empty writer scope")
    if not databases or not order or set(databases) != set(order) or set(preimage) != set(order):
        raise BackupError(
            "EXTERNAL_PG_LOCK_STATE_INCOMPLETE",
            "lock evidence does not cover the managed database scope",
        )
    maintenance = maintenance_db or lock.get("maintenance_db")
    if maintenance and (maintenance in databases or maintenance in order):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "managed databases include the maintenance database")
    frozen = [db for db in order if db in set(databases)]
    if set(frozen) != set(databases):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "frozen scope dropped a managed database")
    return frozen, roles


def lock_preimage_complete(state, managed_dbs):
    if not isinstance(state, dict):
        return False
    order = list(state.get("apply_order") or ())
    preimage = state.get("preimage") if isinstance(state.get("preimage"), dict) else {}
    expected = set(managed_dbs or ())
    return bool(order) and set(order) == expected and set(preimage) == expected


def _docker_json(docker, argv, code, label):
    rc, out, err = docker.run(argv)
    if rc != 0:
        raise BackupError(code, "docker %s failed for %s: %s" % (argv[0], label, (err or "").strip()))
    return out


def inspect_container(docker, ref):
    out = _docker_json(docker, ["inspect", ref], "ROLLBACK_IMAGE_INSPECT_FAILED", ref)
    payload = json.loads(out)
    raw = payload[0] if isinstance(payload, list) else payload
    if not isinstance(raw, dict):
        raise BackupError("ROLLBACK_IMAGE_INSPECT_FAILED", "inspect of %s returned no container" % ref)
    return raw


def resolve_recreated_container(docker, project, service):
    """Return the container id Compose reports for `project`/`service`."""
    rc, out, err = docker.run(["compose", "-p", project, "ps", "-q", service])
    ident = (out or "").strip().splitlines()
    if rc == 0 and len(ident) == 1 and ident[0]:
        return ident[0]
    raw = inspect_container(docker, service)
    found = raw.get("Id") or ""
    if not found:
        raise BackupError("ROLLBACK_REBUILD_FAILED", "no recreated container for %s: %s" % (service, (err or "").strip()))
    return found


def validate_rollback_pins(docker, authority_root, fence_state, tx_id):
    """Check every pin and image before the first container mutation."""
    path = rollback_compose_path(authority_root, tx_id)
    if not path.is_file():
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "missing fixed rollback file %s" % path.name)
    text = path.read_text(encoding="utf-8")
    expected = render_rollback_compose(tx_id, fence_state)
    if text != expected:
        raise BackupError(
            "ROLLBACK_COMPOSE_DRIFT",
            "rollback compose does not match the deterministic fence render",
        )
    pinned = parse_rollback_compose(text)
    present = {_compose_key(fence_state, name): name for name in _present_services(fence_state)}
    if not pinned or set(pinned) != set(present):
        raise BackupError(
            "ROLLBACK_COMPOSE_DRIFT",
            "rollback compose services %s do not match the fence %s" % (sorted(pinned), sorted(present)),
        )
    for service in sorted(pinned):
        name = present[service]
        recorded = fence_state["services"][name]["image_id"]
        image = pinned[service]
        if rollback_image_is_latest(image) or rollback_image_is_latest(recorded):
            raise BackupError(
                "SHARED_LATEST_MUTATION",
                "rollback compose must pin recorded image ids, never the shared :latest tag",
            )
        if image != recorded:
            raise BackupError(
                "ROLLBACK_COMPOSE_DRIFT",
                "%s pins %s but the fence state recorded %s" % (service, image, recorded),
            )
    for service in sorted(pinned):
        name = present[service]
        recorded = fence_state["services"][name]["image_id"]
        rc, out, err = docker.run(["image", "inspect", recorded])
        if rc != 0:
            raise BackupError("ROLLBACK_IMAGE_MISSING", "missing rollback image for %s: %s" % (name, recorded))
    return {"path": path, "pinned": pinned, "text": text, "present": present}


def rustfs_copy_argv(container_id, copy_dir, out_dir, index):
    """Copy the isolated RustFS tree inside the object store's network namespace."""
    return [
        "run", "--rm", "--network", "container:%s" % container_id,
        "-v", "%s:/source:ro" % copy_dir,
        "-v", "%s:/export:rw" % out_dir,
        "--entrypoint", "/usr/bin/mc", "mega2-rustfs-exporter",
        "mirror", "--preserve", "/source", "/export",
        "--object-index", ",".join(sorted(index)),
    ]


PG_CONTROL_SQL = "SELECT system_identifier::text AS system_identifier FROM pg_control_system()"


PG_CURRENT_DATABASE_SQL = "SELECT current_database() AS datname"


PG_DATABASE_OID_SQL = "SELECT oid FROM pg_database WHERE datname = %s"


PG_RELATION_SCHEMA_SQL = (
    "SELECT n.nspname AS schema_name FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.relname = %s AND c.relkind = 'r' AND n.nspname <> 'pg_catalog'"
)


PG_NAMESPACE_SQL = (
    "SELECT database_name, database_oid, core_schema_oid, storage_uuid, "
    "metadata_schema, graph_domain, namespace_uuid::text AS namespace_uuid "
    "FROM %s.mst2_metadata_namespace"
)


PG_FAMILY_SQL = (
    "SELECT namespace_uuid::text AS namespace_uuid, storage_uuid, core_schema_oid, metadata_schema_oid "
    "FROM %s.mst2_metadata_family_identity"
)


PREPARED_XACTS_SQL = "SELECT count(*) AS pending FROM pg_prepared_xacts WHERE database = ANY(%s)"


PG_IDENTITY_DATABASE_FIELDS = (
    "datname",
    "oid",
    "system_identifier",
    "mst2_metadata_namespace",
    "mst2_metadata_family_identity",
    "has_mst2_physical_identity_binding",
    "source_fingerprint",
    "database_oid",
    "namespace_database_oid",
    "namespace_database_name",
)


def _quote_relation_schema(name):
    """Quote a schema name that may contain a UUID hyphen."""
    text = str(name or "")
    if not text or '"' in text or "\x00" in text or not all(char.isalnum() or char in "_-" for char in text):
        raise BackupError("UNSAFE_IDENTIFIER", "refusing to quote schema %r" % name)
    return '"%s"' % text


def _nonempty_identifier(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _cluster_identifier(handle):
    rows = handle.query(PG_CONTROL_SQL, ())
    if not isinstance(rows, (list, tuple)) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BackupError("PG_IDENTITY_CLUSTER_MISSING", "pg_control_system returned no cluster identity")
    ident = _nonempty_identifier(rows[0].get("system_identifier"))
    if ident is None:
        raise BackupError("PG_IDENTITY_CLUSTER_MISSING", "system_identifier is empty")
    return ident


def _relation_schemas(handle, relname):
    rows = handle.query(PG_RELATION_SCHEMA_SQL, (relname,)) or []
    schemas = []
    for row in rows:
        if isinstance(row, dict) and row.get("schema_name"):
            schemas.append(str(row["schema_name"]))
    return schemas


def _as_oid(value):
    """Normalize a catalog OID that a text driver may return as a string."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text or not (text.isdigit() or (text.startswith("-") and text[1:].isdigit())):
        return None
    return int(text)


def validate_pg_identity(document):
    """Refuse a `pg-physical-identity.json` that lacks the documented contract."""
    if not isinstance(document, dict) or document.get("schema") != PG_IDENTITY_SCHEMA:
        raise BackupError("PG_IDENTITY_SCHEMA", "unexpected pg-physical-identity schema")
    if not isinstance(document.get("captured_at"), str) or not document["captured_at"]:
        raise BackupError("PG_IDENTITY_FIELD_MISSING", "missing captured_at")
    databases = document.get("databases")
    if not isinstance(databases, dict) or not databases:
        raise BackupError("PG_IDENTITY_EMPTY", "pg-physical-identity.json names no database")
    cluster = _nonempty_identifier(document.get("system_identifier"))
    if cluster is None:
        raise BackupError("PG_IDENTITY_CLUSTER_MISSING", "document system_identifier is empty")
    for database, entry in databases.items():
        if not isinstance(entry, dict):
            raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s is not an object" % database)
        missing = [field for field in PG_IDENTITY_DATABASE_FIELDS if field not in entry]
        if missing:
            raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s lacks %s" % (database, ",".join(missing)))
        if entry["datname"] != database:
            raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s is recorded under another name" % database)
        for flag in ("mst2_metadata_namespace", "mst2_metadata_family_identity", "has_mst2_physical_identity_binding"):
            if not isinstance(entry[flag], bool):
                raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s.%s must be a boolean" % (database, flag))
        oid = _as_oid(entry["oid"])
        database_oid = _as_oid(entry["database_oid"])
        if oid is None or database_oid is None:
            raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s.oid must be an integer" % database)
        entry["oid"] = oid
        entry["database_oid"] = database_oid
        if database_oid != oid:
            raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s.database_oid disagrees with oid" % database)
        if entry.get("namespace_database_oid") is not None:
            namespace_oid = _as_oid(entry.get("namespace_database_oid"))
            if namespace_oid is None:
                raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s.namespace_database_oid must be an integer" % database)
            entry["namespace_database_oid"] = namespace_oid
        if _nonempty_identifier(entry.get("system_identifier")) != cluster:
            raise BackupError("PG_IDENTITY_CLUSTER_MISSING", "%s.system_identifier disagrees with the cluster" % database)
        if not isinstance(entry["source_fingerprint"], str) or not entry["source_fingerprint"]:
            raise BackupError("PG_IDENTITY_FIELD_MISSING", "%s.source_fingerprint is empty" % database)
        if entry["has_mst2_physical_identity_binding"]:
            if not entry["mst2_metadata_namespace"] or not entry["mst2_metadata_family_identity"]:
                raise BackupError(
                    "PG_IDENTITY_BINDING_MISMATCH",
                    "%s binding disagrees with the namespace or family table flags" % database,
                )
            if entry.get("namespace_database_oid") != entry["oid"] or entry.get("namespace_database_name") != database:
                raise BackupError(
                    "PG_IDENTITY_BINDING_MISMATCH",
                    "%s binding does not match the live database oid and name" % database,
                )
    aggregate = document.get("has_mst2_physical_identity_binding")
    if not isinstance(aggregate, bool):
        raise BackupError("PG_IDENTITY_FIELD_MISSING", "document binding flag must be a boolean")
    expected = any(entry["has_mst2_physical_identity_binding"] for entry in databases.values())
    if aggregate != expected:
        raise BackupError("PG_IDENTITY_FIELD_MISSING", "document binding flag disagrees with the databases")
    return document


def collect_pg_physical_identity(pg, managed_dbs, *, connect=None):
    """Collect per-database binding evidence from the real metadata tables.

    Each managed database is read through its own handle. The namespace table
    lives in the core schema and the family table lives in `metadata_schema`,
    so both reads are schema-qualified. A missing table is recorded unbound.
    """
    if connect is None:
        raise BackupError("PG_IDENTITY_CONNECT_REQUIRED", "each managed database needs its own connection")
    cluster = _cluster_identifier(pg)
    databases = {}
    for database in managed_dbs:
        handle = connect(database)
        current = handle.query(PG_CURRENT_DATABASE_SQL, ())
        if not current or current[0].get("datname") != database:
            raise BackupError(
                "PG_IDENTITY_DATABASE_MISMATCH",
                "connection for %s is attached to %r" % (database, None if not current else current[0].get("datname")),
            )
        if _cluster_identifier(handle) != cluster:
            raise BackupError("PG_IDENTITY_DATABASE_MISMATCH", "%s is not on the recorded cluster" % database)
        rows = handle.query(PG_DATABASE_OID_SQL, (database,))
        if not rows or rows[0].get("oid") is None:
            raise BackupError("PG_IDENTITY_METADATA_MISSING", "no catalog row for database %s" % database)
        live_oid = _as_oid(rows[0]["oid"])
        if live_oid is None:
            raise BackupError("PG_IDENTITY_METADATA_MISSING", "catalog oid for %s is not an integer" % database)
        namespace_schemas = _relation_schemas(handle, "mst2_metadata_namespace")
        namespace_rows = []
        observed_namespace_rows = []
        if len(namespace_schemas) > 1:
            raise BackupError("PG_IDENTITY_METADATA_MISSING", "mst2_metadata_namespace is ambiguous in %s" % database)
        if len(namespace_schemas) == 1:
            sql = PG_NAMESPACE_SQL % _quote_relation_schema(namespace_schemas[0])
            observed_namespace_rows = [row for row in (handle.query(sql, ()) or []) if isinstance(row, dict)]
            namespace_rows = [
                row for row in observed_namespace_rows
                if row.get("graph_domain") == "qualified-v1"
            ]
            if len(namespace_rows) > 1:
                raise BackupError(
                    "PG_IDENTITY_METADATA_MISSING",
                    "qualified namespace row is ambiguous in %s" % database,
                )
        family_rows = []
        metadata_schema = None
        if namespace_rows:
            metadata_schema = namespace_rows[0].get("metadata_schema")
        family_schemas = _relation_schemas(handle, "mst2_metadata_family_identity")
        if metadata_schema and metadata_schema in family_schemas:
            sql = PG_FAMILY_SQL % _quote_relation_schema(metadata_schema)
            family_rows = handle.query(sql, ()) or []
        elif family_schemas and not namespace_rows:
            family_rows = []
        fingerprint = hashlib.sha256(
            json.dumps(
                {"namespace": observed_namespace_rows, "family": family_rows},
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        namespace_row = namespace_rows[0] if namespace_rows else {}
        namespace_oid = _as_oid(namespace_row.get("database_oid")) if namespace_rows else None
        namespace_name = namespace_row.get("database_name")
        namespace_bound = bool(namespace_rows) and namespace_oid == live_oid and namespace_name == database
        if namespace_rows and family_rows:
            namespace_storage = namespace_row.get("storage_uuid")
            namespace_schema_oid = _as_oid(namespace_row.get("core_schema_oid"))
            for row in family_rows:
                if not isinstance(row, dict):
                    raise BackupError("PG_IDENTITY_BINDING_MISMATCH", "%s family evidence is not an object" % database)
                if row.get("storage_uuid") != namespace_storage or _as_oid(row.get("core_schema_oid")) != namespace_schema_oid:
                    raise BackupError(
                        "PG_IDENTITY_BINDING_MISMATCH",
                        "%s namespace and family identity fields disagree" % database,
                    )
                if row.get("namespace_uuid") != namespace_row.get("namespace_uuid"):
                    raise BackupError(
                        "PG_IDENTITY_BINDING_MISMATCH",
                        "%s family namespace_uuid disagrees with the namespace row" % database,
                    )
        family_bound = any(
            row.get("namespace_uuid") is not None and row.get("storage_uuid") is not None
            for row in family_rows
        )
        databases[database] = {
            "datname": database,
            "oid": live_oid,
            "database_oid": live_oid,
            "namespace_database_oid": namespace_oid,
            "namespace_database_name": namespace_name,
            "system_identifier": cluster,
            "mst2_metadata_namespace": bool(observed_namespace_rows),
            "mst2_metadata_family_identity": bool(family_rows),
            "has_mst2_physical_identity_binding": bool(namespace_bound and family_bound),
            "source_fingerprint": fingerprint,
        }
    document = {
        "schema": PG_IDENTITY_SCHEMA,
        "captured_at": utc_now(),
        "system_identifier": cluster,
        "has_mst2_physical_identity_binding": any(
            entry["has_mst2_physical_identity_binding"] for entry in databases.values()
        ),
        "databases": databases,
    }
    return validate_pg_identity(document)


def write_pg_physical_identity(path, document):
    validate_pg_identity(document)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    return write_private_file(path, payload, mode=ARCHIVE_MODE)


def read_pg_physical_identity(path):
    path = Path(path)
    if not path.is_file():
        raise BackupError("PG_IDENTITY_MISSING", "no %s in the archive" % PG_IDENTITY_FILE)
    return validate_pg_identity(json.loads(path.read_text(encoding="utf-8")))


def prepared_xacts_count(pg, managed_dbs):
    """Exactly one nonnegative integral count is required as evidence."""
    rows = pg.query(PREPARED_XACTS_SQL, (list(managed_dbs),))
    if not isinstance(rows, (list, tuple)) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise BackupError("EXTERNAL_PG_PREPARED_XACTS_UNKNOWN", "prepared-xact count evidence is missing")
    pending = rows[0].get("pending")
    if pending is None or isinstance(pending, bool) or not isinstance(pending, int) or pending < 0:
        raise BackupError("EXTERNAL_PG_PREPARED_XACTS_UNKNOWN", "prepared-xact count is null or malformed")
    return pending


def assert_no_prepared_xacts(pg, managed_dbs, *, phase):
    """A prepared 2PC transaction outlives its connection, so check twice."""
    pending = prepared_xacts_count(pg, managed_dbs)
    if pending:
        raise BackupError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "phase=%s still holds %d prepared transaction(s)" % (phase, pending),
        )
    return pending


def restart_policy_value(fence_state, name):
    """Recorded restart policy, including a bounded on-failure retry count."""
    snapshot = fence_state["services"][name]
    policy = snapshot.get("restart_policy") or "no"
    limit = (fence_state.get("restart_limits") or {}).get(name)
    if policy == "on-failure" and isinstance(limit, int) and limit > 0:
        return "on-failure:%d" % limit
    return policy


class _RecordingDocker:
    """Forward `run` and keep the call log locally. The driver may expose only `run`."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = []

    def run(self, argv):
        recorded = [str(part) for part in argv]
        self.calls.append(recorded)
        return self.inner.run(argv)


def _restore_rebuilt_policies(recorder, fence_state, rebuilt, resolved):
    """Restore each rebuilt service independently and collect every failure."""
    policies = {}
    failures = []
    for name in rebuilt:
        value = restart_policy_value(fence_state, name)
        target = resolved[name]
        rc, out, err = recorder.run(["update", "--restart=%s" % value, target])
        if rc != 0:
            failures.append("restart policy restore failed for %s: %s" % (name, (err or "").strip()))
            continue
        policies[name] = value
    return policies, failures


def _start_rebuilt_running(recorder, fence_state, rebuilt, resolved):
    """Start only the rebuilt services that were recorded running."""
    started = []
    failures = []
    for name in rebuilt:
        if fence_state["services"][name].get("was_running") is not True:
            continue
        rc, _out, err = recorder.run(["start", resolved[name]])
        if rc != 0:
            failures.append("start failed for %s: %s" % (name, (err or "").strip()))
            continue
        started.append(name)
    return started, failures


def recover_backup_failure(docker, authority_root, fence_state, tx_id, *, project="mega2"):
    """Rebuild the old generation; validate the whole compose before mutating.

    Containers are recreated without starting. Only the recorded running subset
    is started, so a service recorded stopped never runs during the recovery.
    """
    recorder = _RecordingDocker(docker)
    checked = validate_rollback_pins(recorder, authority_root, fence_state, tx_id)
    rebuilt = []
    resolved = {}
    rebuild_error = None
    try:
        base = ["compose", "-f", str(checked["path"]), "-p", project]
        for service, name in checked["present"].items():
            snapshot = fence_state["services"][name]
            rc, _, err = recorder.run(base + ["up", "--no-start", "--force-recreate", "--pull", "never", service])
            if rc:
                raise BackupError("ROLLBACK_REBUILD_FAILED", "compose up failed for %s: %s" % (name, err))
            # `-a`: the new container is not running yet.
            rc, out, err = recorder.run(base + ["ps", "-a", "-q", service])
            ids = out.split()
            if rc or len(ids) != 1 or ids[0] == snapshot["cid"]:
                raise BackupError("ROLLBACK_NOT_RECREATED", "expected one new container for %s" % name)
            verify_container_image(recorder, ids[0], snapshot["image_id"])
            resolved[name] = ids[0]
            rebuilt.append(name)
    except BackupError as exc:
        rebuild_error = exc
    policies, policy_failures = _restore_rebuilt_policies(recorder, fence_state, rebuilt, resolved)
    started, start_failures = _start_rebuilt_running(recorder, fence_state, rebuilt, resolved)
    if rebuild_error is not None or policy_failures or start_failures:
        details = []
        if rebuild_error is not None:
            details.append(str(rebuild_error))
        details.extend(policy_failures)
        details.extend(start_failures)
        code = "ROLLBACK_RESTART_POLICY_FAILED" if policy_failures else "BACKUP_RESTART_FAILED"
        if rebuild_error is not None:
            code = rebuild_error.code
        raise BackupError(code, "; ".join(details))
    touched = any(
        call[0] in ("tag", "pull") or any(rollback_image_is_latest(part) for part in call)
        for call in recorder.calls
    )
    return {
        "rebuilt": rebuilt,
        "started": started,
        "restart_policies": policies,
        "compose": checked["path"].name,
        "resolved": resolved,
        "shared_latest_touched": touched,
    }


def _recover_guarded_failure(pg, fence_state, recovery, exc, managed_dbs):
    """Attempt PG restore and service recovery independently, then re-raise."""
    outcome = {"pg_restored": False, "services_recovered": False, "errors": []}
    state = fence_state.get("external_pg_lock_state")
    try:
        if not lock_preimage_complete(state, managed_dbs):
            raise BackupError(
                "EXTERNAL_PG_LOCK_STATE_INCOMPLETE",
                "recovery requires a complete preimage for every managed database",
            )
        restored = restore_external_pg_lock_state(pg, state)
        covered = {item["db"] for item in restored.get("restored") or ()}
        if covered != set(managed_dbs):
            raise BackupError(
                "EXTERNAL_PG_LOCK_STATE_INCOMPLETE",
                "PG restore covered %s, expected %s" % (sorted(covered), sorted(managed_dbs)),
            )
        outcome["pg_restored"] = True
    except Exception as restore_exc:
        outcome["errors"].append(str(restore_exc))
    if not callable(recovery):
        outcome["errors"].append("service recovery action is missing")
    else:
        try:
            recovery()
            outcome["services_recovered"] = True
        except Exception as recovery_exc:
            outcome["errors"].append(str(recovery_exc))
    try:
        exc.recovery = outcome
    except Exception:
        pass
    raise exc


def run_guarded_export(docker, fence_state, *, pg, managed_dbs, managed_roles, bind_root, mega2_root,
                       identity_path, export_phase, barrier, connect=None, recovery=None,
                       maintenance_db=None):
    """Internal backup sequence: drain, 2PC recheck, identity, t0/export/t1.

    The drain-phase and tail-phase prepared-transaction checks are part of the
    sequence, not labels. Every failure after the caller has fenced services
    attempts the PG preimage restore and the service recovery independently.
    """
    if not callable(recovery):
        missing = BackupError("BACKUP_RECOVERY_REQUIRED", "service recovery is required after the fence")
        _recover_guarded_failure(pg, fence_state, recovery, missing, list(managed_dbs or ()))
    frozen_dbs, frozen_roles = freeze_backup_scope(
        managed_dbs, managed_roles, fence_state, maintenance_db=maintenance_db
    )
    try:
        require_closed_barrier(barrier, fence_state, docker=docker)
        drained = drain_external_pg_sessions(pg, frozen_dbs, frozen_roles, maintenance_db=maintenance_db)
        confirm_scoped_quiescence(pg, frozen_dbs, frozen_roles, drained)
        assert_no_prepared_xacts(pg, frozen_dbs, phase="drain")
        identity = collect_pg_physical_identity(pg, frozen_dbs, connect=connect)
        write_pg_physical_identity(identity_path, identity)
        recheck_fenced_barrier(docker, fence_state)
        before = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=frozen_dbs
        )
        exported = export_phase()
        assert_no_prepared_xacts(pg, frozen_dbs, phase="tail")
        recheck_fenced_barrier(docker, fence_state)
        after = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=frozen_dbs
        )
        tail = tail_verification(before, after)
    except BaseException as exc:
        _recover_guarded_failure(pg, fence_state, recovery, exc, frozen_dbs)
    return {"identity": identity, "identity_path": str(identity_path), "export": exported, "tail": tail}



DUMP_HEADER_BYTES = 4096


RUSTFS_OBJECT_DIR = "objects"


RUSTFS_METADATA_DIR = "metadata"


RUSTFS_INDEX_NAME = "opaque-index.json"


PG_ROLE_ENV = "POSTGRES_USER"


EXPORTER_CAPABILITY_SQL = (
    "SELECT current_database() AS datname, "
    "(SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    " WHERE c.relkind = 'r' AND n.nspname NOT IN ('pg_catalog', 'information_schema')) AS tables, "
    "(SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    " WHERE c.relkind = 'S' AND n.nspname NOT IN ('pg_catalog', 'information_schema')) AS sequences, "
    "(SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    " WHERE c.relkind = 'r' AND c.relrowsecurity) AS rls_tables, "
    "(SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    " WHERE c.relkind = 'r' AND c.relacl IS NOT NULL) AS acl_tables"
)


EXPORTER_CAPABILITY_FIELDS = ("datname", "tables", "sequences", "rls_tables", "acl_tables")


DEFAULT_MANAGED_DBS = "mega2,megaui"


def reserve_exclusive_dir(path):
    """Create `path` only when this invocation is the one that brought it into being."""
    path = Path(path)
    if path.is_symlink():
        raise BackupError("UNSAFE_PATH", "private directory must not be a symlink: %s" % path)
    try:
        os.mkdir(str(path), PRIVATE_DIR_MODE)
    except FileExistsError:
        raise BackupError("BACKUP_ARCHIVE_EXISTS", "refusing to reuse the existing directory %s" % path)
    try:
        os.chmod(path, PRIVATE_DIR_MODE)
    except BaseException:
        try:
            path.rmdir()
        except OSError:
            pass
        raise
    return path


def remove_owned_dir(path):
    """Delete a directory only when this invocation created it."""
    if path is None:
        return
    path = Path(path)
    if path.is_symlink() or not path.is_dir():
        return
    shutil.rmtree(path)


def stream_sha256_size(handle, *, chunk=STREAM_CHUNK):
    """Hash a stream block by block and report digest, byte count and peak block."""
    digest = hashlib.sha256()
    peak = 0
    size = 0
    while True:
        block = handle.read(chunk)
        if not block:
            break
        peak = max(peak, len(block))
        size += len(block)
        digest.update(block)
    return digest.hexdigest(), size, peak


def file_sha256_size(path, *, chunk=STREAM_CHUNK):
    with open(path, "rb") as handle:
        return stream_sha256_size(handle, chunk=chunk)


class ManifestDockerAdapter:
    """Expose the injected ``run(argv)`` driver through manifest's ``run(*args)``."""

    def __init__(self, inner):
        self.inner = inner

    def run(self, *args):
        return _docker_run(self.inner, *args)


class OperationalLocks:
    """The runtime project lock container plus the authority-root `.lock` flock."""

    def __init__(self, handle, lock_fd, adapter, manifest, project, authority_root):
        self.handle = handle
        self.lock_fd = lock_fd
        self.adapter = adapter
        self.manifest = manifest
        self.project = project
        self.authority_root = str(authority_root)
        self.released = False

    def release(self):
        if self.released:
            return
        self.released = True
        try:
            if self.handle is not None:
                try:
                    self.manifest.release_lock(self.handle, self.adapter)
                finally:
                    self.handle = None
        finally:
            if self.lock_fd is not None:
                try:
                    fcntl.flock(self.lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(self.lock_fd)
                    self.lock_fd = None


def acquire_operational_locks(docker, project, authority_root, *, anchor_image=None, owner=None, probe=None):
    """Hold `mega2-lock-<project>` and `$AUTHORITY_ROOT/.lock` before any inspection."""
    if docker is None:
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "the operational locks require a docker driver")
    manifest = _manifest_module()
    adapter = ManifestDockerAdapter(docker)
    try:
        image = anchor_image or manifest.resolve_anchor_image(project, adapter, allow_pull=False)
        identity = owner or manifest.current_owner(authority_root)
        handle = manifest.acquire_lock(project, authority_root, adapter, image, identity, probe=probe)
    except BackupError:
        raise
    except Exception as exc:
        code = getattr(exc, "code", None) or "BACKUP_OPERATIONAL_LOCK_FAILED"
        raise BackupError(code, "could not acquire the runtime project lock: %s" % exc) from exc
    lock_path = Path(authority_root) / manifest.PROJECT_LOCK_NAME
    if lock_path.is_symlink():
        try:
            manifest.release_lock(handle, adapter)
        except Exception:
            pass
        raise BackupError("UNSAFE_PATH", "the project lock must not be a symlink: %s" % lock_path)
    try:
        fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, ARCHIVE_MODE)
    except OSError as exc:
        try:
            manifest.release_lock(handle, adapter)
        except Exception:
            pass
        raise BackupError("UNSAFE_PATH", "cannot open the project lock %s: %s" % (lock_path, exc)) from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        try:
            manifest.release_lock(handle, adapter)
        except Exception:
            pass
        raise BackupError("BACKUP_PROJECT_LOCK_HELD", "the authority-root .lock is already held") from exc
    return OperationalLocks(handle, fd, adapter, manifest, project, authority_root)


CONNECTIVITY_SQL = "SELECT 1 AS ok"


def _service_ref(fence_state, name):
    recorded = ((fence_state or {}).get("services") or {}).get(name) or {}
    return recorded.get("cid") or name


def close_bound_barrier(docker, fence_state):
    """Stop the recorded container ids and key the barrier by service name."""
    fields = {}
    for name in sorted(_present_services(fence_state)):
        ref = _service_ref(fence_state, name)
        recorded = fence_state["services"][name].get("cid")
        try:
            rc, out, err = docker.run(["update", "--restart=no", ref])
            if rc != 0:
                raise BackupError("BACKUP_BARRIER_UPDATE_FAILED", "docker update failed for %s: %s" % (name, (err or "").strip()))
            rc, out, err = docker.run(["stop", ref])
            if rc != 0:
                raise BackupError("BACKUP_BARRIER_STOP_FAILED", "docker stop failed for %s: %s" % (name, (err or "").strip()))
            raw = inspect_container(docker, ref)
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError("BACKUP_BARRIER_INSPECT_FAILED", "docker barrier failed for %s: %s" % (name, exc)) from exc
        snapshot = _runtime_snapshot(raw)
        if recorded and snapshot["id"] != recorded:
            raise BackupError(
                "BACKUP_BARRIER_OPEN",
                "%s was replaced: recorded %s, live %s" % (name, recorded, snapshot["id"]),
            )
        fields[name] = barrier_fields(raw)
    locked = {
        name: (state["running"] is False and state["restart_policy"] == "no" and state["status"] in STOPPED_STATES)
        for name, state in fields.items()
    }
    open_names = sorted(name for name, ok in locked.items() if not ok)
    if open_names:
        raise BackupError("BACKUP_BARRIER_OPEN", "stop barrier left open: %s" % ",".join(open_names))
    return {"fields": fields, "locked": locked, "open": open_names}


def _parse_acl_text(text):
    """Decode a PostgreSQL `aclitem[]` text value, refusing unknown shapes."""
    raw = str(text).strip()
    if not (raw.startswith("{") and raw.endswith("}")):
        raise BackupError("EXTERNAL_PG_ACL_UNREADABLE", "database ACL text is not an array: %r" % text)
    inner = raw[1:-1]
    if inner == "":
        return []
    items = []
    buf = []
    quoted = False
    index = 0
    while index < len(inner):
        char = inner[index]
        if quoted:
            if char == "\\" and index + 1 < len(inner):
                buf.append(inner[index + 1])
                index += 2
                continue
            if char == '"':
                quoted = False
                index += 1
                continue
            buf.append(char)
            index += 1
            continue
        if char == '"':
            quoted = True
            index += 1
            continue
        if char == ",":
            items.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    if quoted:
        raise BackupError("EXTERNAL_PG_ACL_UNREADABLE", "database ACL text has an unterminated quote")
    items.append("".join(buf))
    return items


READY_DELAY = 0.2


def pg_server_name():
    return "mega2-backup-pg-%s" % os.urandom(6).hex()


def resolve_pgdata_dir(pgdata):
    """Return the directory that actually holds `PG_VERSION`.

    Official PostgreSQL 18 images keep the cluster at `18/docker` under the
    volume root mounted at `/var/lib/postgresql`.
    """
    root = Path(pgdata)
    if (root / "PG_VERSION").is_file():
        return root
    nested = sorted(root.glob("*/docker/PG_VERSION"))
    if len(nested) == 1:
        return nested[0].parent
    return root


def pgdata_is_live(pgdata):
    """True when a postmaster still owns this data directory."""
    root = resolve_pgdata_dir(pgdata)
    pidfile = root / "postmaster.pid"
    return pidfile.is_file() and not pidfile.is_symlink()


def default_pg_image(pgdata, requested=None):
    if requested:
        return requested
    version_file = resolve_pgdata_dir(pgdata) / "PG_VERSION"
    try:
        version = version_file.read_text(encoding="utf-8").strip()
    except OSError:
        version = ""
    if version.startswith("18"):
        return "postgres:18.7-alpine3.24"
    if version.startswith("16"):
        return "postgres:16"
    return "postgres:16"


def resolve_pg_role(raw, explicit=None):
    """The dump role comes from the container's `POSTGRES_USER` or an explicit input.

    The shipped templates create the cluster with `POSTGRES_USER: mega2`, so a
    hard-coded `postgres` role can never connect. An unresolved role refuses
    before any container is stopped.
    """
    if explicit:
        text = str(explicit).strip()
        if text:
            return text
    config = raw.get("Config") if isinstance(raw, dict) and isinstance(raw.get("Config"), dict) else {}
    env = config.get("Env") if isinstance(config.get("Env"), list) else []
    for item in env:
        key, _, value = str(item).partition("=")
        if key == PG_ROLE_ENV and value.strip():
            return value.strip()
    raise BackupError(
        "PG_ROLE_UNRESOLVED",
        "the postgres container declares no %s and no explicit role was supplied" % PG_ROLE_ENV,
    )


def _require_pg_role(user):
    text = str(user or "").strip()
    if not text:
        raise BackupError("PG_ROLE_UNRESOLVED", "the isolated export needs an explicit postgres role")
    return text


def pg_identity_argv(name, database, user=None):
    return [
        "exec", name, "psql", "-h", PG_SOCKET_MOUNT, "-U", _require_pg_role(user), "-d", database,
        "-tAc", "SELECT current_database()",
    ]


def pg_cluster_argv(name, database, user=None):
    return [
        "exec", name, "psql", "-h", PG_SOCKET_MOUNT, "-U", _require_pg_role(user), "-d", database,
        "-tAc", "SELECT system_identifier::text FROM pg_control_system()",
    ]


def pg_database_oid_argv(name, database, user=None):
    return [
        "exec", name, "psql", "-h", PG_SOCKET_MOUNT, "-U", _require_pg_role(user), "-d", database,
        "-tAc", "SELECT oid FROM pg_database WHERE datname = current_database()",
    ]


def _wait_for_pg(docker, name, socket_dir, user=None):
    socket_file = Path(socket_dir) / ".s.PGSQL.5432"
    last = ""
    for _attempt in range(READY_ATTEMPTS):
        rc, out, err = docker.run(pg_ready_argv(name, user=user))
        last = (err or out or "").strip()
        if rc == 0 and socket_file.exists():
            return True
        time.sleep(READY_DELAY)
    raise BackupError("PG_SOCKET_NOT_READY", "isolated postgres did not open %s: %s" % (socket_file, last))


def _container_owner_label(raw):
    labels = ((raw.get("Config") or {}).get("Labels") or {})
    return labels.get("mega2.backup.owner")


def _stop_pg_server(docker, name, *, container_id=None, owner=None):
    """Remove only the temporary server this invocation created."""
    ref = container_id or name
    if owner and not container_id:
        rc, out, err = docker.run(["inspect", name])
        if rc != 0:
            if not _inspect_is_absence(err):
                raise BackupError("EXPORT_TEARDOWN_FAILED", "docker inspect failed for %s: %s" % (name, (err or "").strip()))
            ref = name
        else:
            raw = _parse_inspect_payload(out, name)
            if _container_owner_label(raw) != owner:
                raise BackupError("EXPORT_TEARDOWN_FAILED", "refusing to remove a postgres container this backup did not create")
            ref = raw.get("Id") or name
    rc, _out, err = docker.run(["rm", "-f", ref])
    text = (err or "").lower()
    if rc != 0 and "no such container" not in text and "no such object" not in text:
        raise BackupError("EXPORT_TEARDOWN_FAILED", "docker rm failed for %s: %s" % (ref, (err or "").strip()))
    return ref


def _assert_isolated_identity(docker, name, database, captured, user=None):
    if not captured:
        return
    entry = ((captured.get("databases") or {}).get(database) or {})
    cluster_rc, cluster_out, cluster_err = docker.run(pg_cluster_argv(name, database, user=user))
    oid_rc, oid_out, oid_err = docker.run(pg_database_oid_argv(name, database, user=user))
    cluster = (cluster_out or "").strip()
    oid = (oid_out or "").strip()
    expected_cluster = str(captured.get("system_identifier") or entry.get("system_identifier") or "")
    expected_oid = str(entry.get("database_oid") or entry.get("oid") or "")
    if cluster_rc != 0 or oid_rc != 0 or cluster != expected_cluster or oid != expected_oid:
        raise BackupError(
            "PG_EXPORT_IDENTITY_MISMATCH",
            "isolated postgres for %s is not the frozen source cluster: %s"
            % (database, (cluster_err or oid_err or cluster or oid or "").strip()),
        )


def _copy_rustfs_tree(copy_dir, out_dir):
    source = Path(copy_dir)
    dest = ensure_private_dir(out_dir)
    for path in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        rel = path.relative_to(source)
        target = dest / rel
        if path.is_symlink():
            raise BackupError("RUSTFS_LAYOUT_UNSUPPORTED", "refusing to copy symlinked entry %s" % path)
        if path.is_dir():
            ensure_private_dir(target)
            continue
        if not path.is_file():
            raise BackupError("RUSTFS_LAYOUT_UNSUPPORTED", "entry %s is not a regular file" % path)
        ensure_private_dir(target.parent)
        shutil.copyfile(path, target)
        os.chmod(target, ARCHIVE_MODE)
    return dest


def authority_provenance_members(roots):
    """Route every authority artifact under `roots` through the provenance helper.

    The artifact must exist at exactly one location, be a regular file and
    carry the `0400` read-only mode; the member is classified `provenance-only`
    and never enters the ordinary payload.
    """
    found = []
    for root in roots:
        root = Path(root)
        if not root.is_dir():
            continue
        for path in sorted(root.rglob(AUTHORITY_ARTIFACT), key=lambda item: item.as_posix()):
            found.append(path)
    if not found:
        return []
    if len(found) > 1:
        raise BackupError(
            "AUTHORITY_ARTIFACT_AMBIGUOUS",
            "the authority artifact exists at %d locations: %s"
            % (len(found), ",".join(str(item) for item in found)),
        )
    source = found[0]
    if source.is_symlink() or not source.is_file():
        raise BackupError("UNSAFE_PATH", "the authority artifact must be a regular file: %s" % source)
    mode = mode_of(source)
    if mode != READ_ONLY_MEMBER_MODE:
        raise BackupError(
            "AUTHORITY_ARTIFACT_MODE",
            "the authority artifact must be %04o, found %04o" % (READ_ONLY_MEMBER_MODE, mode),
        )
    return [provenance_member(source)]


def _redis_aof_complete(redis_dir):
    """Refuse an AOF directory whose manifest names a missing increment."""
    root = Path(redis_dir)
    manifests = list(root.glob("appendonlydir/*.manifest")) + list(root.glob("*.manifest"))
    for manifest in manifests:
        try:
            lines = manifest.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise BackupError("REDIS_PERSISTENCE_INCOMPLETE", "cannot read %s: %s" % (manifest, exc)) from exc
        for line in lines:
            parts = line.split()
            if len(parts) >= 2 and parts[0] == "file":
                target = manifest.parent / parts[1]
                if not target.is_file() or target.is_symlink():
                    raise BackupError(
                        "REDIS_PERSISTENCE_INCOMPLETE",
                        "AOF manifest %s names missing file %s" % (manifest.name, parts[1]),
                    )


def freeze_redis_snapshot(redis_dir, dest):
    """Copy Redis persistence into a private snapshot and refuse a torn source."""
    source = Path(redis_dir)
    if not source.is_dir():
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "no Redis directory at %s" % source)
    before = []
    for path in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        if path.is_symlink():
            raise BackupError("UNSAFE_PATH", "refusing to archive symlinked entry %s" % path)
        if path.is_dir():
            continue
        digest, _ = file_sha256(path)
        before.append((path.relative_to(source).as_posix(), digest, os.path.getsize(path)))
    dest = ensure_private_dir(dest)
    for rel, _digest, _size in before:
        target = dest / rel
        ensure_private_dir(target.parent)
        shutil.copyfile(source / rel, target)
        os.chmod(target, ARCHIVE_MODE)
    after = []
    for path in sorted(source.rglob("*"), key=lambda item: item.as_posix()):
        if path.is_symlink() or path.is_dir():
            continue
        digest, _ = file_sha256(path)
        after.append((path.relative_to(source).as_posix(), digest, os.path.getsize(path)))
    if before != after:
        raise BackupError("REDIS_SNAPSHOT_TORN", "Redis persistence changed while the snapshot was copied")
    for rel, digest, size in before:
        copied, _ = file_sha256(dest / rel)
        if copied != digest or os.path.getsize(dest / rel) != size:
            raise BackupError("REDIS_SNAPSHOT_TORN", "Redis snapshot does not match the frozen source")
    return dest


LOCK_STATE_NAME = "external-pg-lock-state.json"


RUN_BACKUP_KEYS = (
    "docker", "pg", "authority_root", "fence_state", "tx_id", "archive_path",
    "bind_root", "mega2_root", "managed_dbs", "managed_roles", "apply_order",
    "export_phase", "project", "maintenance_db", "connect", "manifest_path",
    "pgdata", "redis_dir", "rustfs_dir", "pg_image", "rustfs_objects",
    "pg_role", "anchor_image", "environ", "external_s3", "external_pg_dsn",
)


INSTALL_LOCK_NAME = "install.lock"


PG_DUMP_HEADER_MARKERS = (b"PGDMP", b"PostgreSQL database dump")


def lock_state_path(authority_root):
    return Path(authority_root) / LOCK_STATE_NAME


LOCK_ACL_SQL = (
    "SELECT d.datname, d.datacl, pg_get_userbyid(d.datdba) AS owner "
    "FROM pg_database d WHERE d.datname = %s"
)


def connect_preimage(row, managed_roles):
    """CONNECT evidence of one database for PUBLIC and each managed role.

    A NULL `datacl` means the built-in default: PUBLIC may connect and the
    owner holds an explicit grant that a later REVOKE would materialise away.
    """
    datacl = row.get("datacl")
    if isinstance(datacl, str):
        datacl = _parse_acl_text(datacl)
    direct = {}
    for grantee, can, option in _acl_entries(datacl):
        if can:
            direct[grantee] = direct.get(grantee, False) or option
    if datacl is None and row.get("owner"):
        direct.setdefault(row["owner"], False)
    return {
        "public_connect": "PUBLIC" in direct,
        "public_grant_option": direct.get("PUBLIC", False),
        "role_connect": {role: role in direct for role in managed_roles},
        "role_grant_option": {role: direct.get(role, False) for role in managed_roles},
    }


def capture_lock_preimage(pg, managed_dbs, apply_order, *, managed_roles=(), maintenance_db=None):
    """Read the PUBLIC and direct role CONNECT preimage before the first REVOKE."""
    roles = list(managed_roles)
    preimage = {}
    for db in apply_order:
        if db not in set(managed_dbs):
            raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "apply_order names unmanaged %s" % db)
        rows = pg.query(LOCK_ACL_SQL, (db,))
        if not rows or rows[0].get("datname") != db or "datacl" not in rows[0]:
            raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "no ACL row for %s" % db)
        preimage[db] = connect_preimage(rows[0], roles)
    return {
        "apply_order": list(apply_order),
        "preimage": preimage,
        "roles": roles,
        "maintenance_db": maintenance_db,
        "applied": [],
        "in_flight": None,
        "uncertain": False,
        "mechanism": "revoke_connect",
    }


def persist_lock_state(authority_root, state, *, create=False):
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    path = lock_state_path(authority_root)
    if create:
        if path.exists() or path.is_symlink():
            raise BackupError("BACKUP_LOCK_STATE_PRESENT", "refusing to consume an existing %s" % LOCK_STATE_NAME)
        data = payload.encode("utf-8")
        try:
            handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, ARCHIVE_MODE)
        except FileExistsError:
            raise BackupError("BACKUP_LOCK_STATE_PRESENT", "refusing to consume an existing %s" % LOCK_STATE_NAME)
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            try:
                if path.is_file() and not path.is_symlink():
                    path.unlink()
            except OSError:
                pass
            raise
        return path
    return write_private_file(path, payload)


def _lock_undo_order(state):
    """Applied databases plus the in-flight database whose commit is uncertain."""
    order = list(state.get("applied") or ())
    inflight = state.get("in_flight")
    if inflight and inflight not in order:
        order.append(inflight)
    return order


def apply_lock_state(pg, state, managed_roles, *, authority_root=None):
    """REVOKE CONNECT from PUBLIC and every managed role, in-flight database first.

    A role that keeps a direct grant could reconnect after the drain, so it is
    revoked with PUBLIC. The intended database is persisted before each statement so a lost acknowledgement or interrupt can still be
    reconciled against the preimage. A failure restores that uncertain prefix
    once and does not mark later databases.
    """
    applied = []
    roles = list(managed_roles or ())
    for db in state["apply_order"]:
        if set(state["preimage"][db].get("role_connect") or {}) != set(roles):
            raise BackupError(
                "EXTERNAL_PG_LOCK_STATE_INCOMPLETE",
                "the CONNECT preimage of %s does not cover the managed roles" % db,
            )
    grantees = ", ".join(["PUBLIC"] + [quote_pg_ident(role) for role in roles])
    try:
        for db in state["apply_order"]:
            state["in_flight"] = db
            state["applied"] = list(applied)
            if authority_root is not None:
                persist_lock_state(authority_root, state)
            pg.execute("REVOKE CONNECT ON DATABASE %s FROM %s" % (_identifier(db), grantees), ())
            applied.append(db)
            state["applied"] = list(applied)
            state["in_flight"] = None
            if authority_root is not None:
                persist_lock_state(authority_root, state)
    except BaseException as exc:
        undo = dict(state)
        undo["apply_order"] = _lock_undo_order(state)
        undo["preimage"] = {db: state["preimage"][db] for db in undo["apply_order"]}
        try:
            restore_external_pg_lock_state(pg, undo)
            state["applied"] = []
            state["in_flight"] = None
            state["undone"] = True
            state["uncertain"] = False
            if authority_root is not None:
                persist_lock_state(authority_root, state)
        except BaseException:
            state["uncertain"] = True
            if authority_root is not None:
                persist_lock_state(authority_root, state)
            raise
        if not isinstance(exc, Exception):
            raise
        raise BackupError("EXTERNAL_PG_LOCK_PARTIAL", "lock failed after %s: %s" % (",".join(applied), exc)) from exc
    return state


def acquire_fence(authority_root, document):
    """Exclusive O_EXCL create. The loser recovers nothing and deletes nothing."""
    path = fence_state_path(authority_root)
    parent = Path(authority_root)
    if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
        raise BackupError("UNSAFE_PATH", "authority root must be a real directory")
    if not parent.exists():
        ensure_private_dir(parent)
    payload = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        handle = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, ARCHIVE_MODE)
    except FileExistsError:
        raise BackupError("BACKUP_FENCE_STATE_PRESENT", "another transaction owns %s" % path.name)
    created = os.fstat(handle)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(out.fileno())
    except BaseException:
        try:
            current = os.lstat(path)
            if current.st_ino == created.st_ino and current.st_dev == created.st_dev and not path.is_symlink():
                path.unlink()
        except OSError:
            pass
        raise
    return path


def remove_owned_fence(authority_root, tx_id):
    """Unlink the fence only when it still belongs to this transaction."""
    path = fence_state_path(authority_root)
    if not path.is_file():
        return False
    try:
        owner = json.loads(path.read_text(encoding="utf-8")).get("tx_id")
    except ValueError:
        return False
    if owner != tx_id:
        return False
    path.unlink()
    return True


def require_running_flags(fence_state):
    """`running` must be a real boolean before any container is touched."""
    for name, snapshot in (fence_state.get("services") or {}).items():
        if not isinstance(snapshot.get("was_running"), bool):
            raise BackupError(
                "BACKUP_WAS_RUNNING_INVALID",
                "service %s recorded running=%r, which is not a boolean" % (name, snapshot.get("was_running")),
            )
    return True


def restore_restart_policies(docker, fence_state):
    restored = {}
    failures = []
    for name in _present_services(fence_state):
        value = restart_policy_value(fence_state, name)
        ref = _service_ref(fence_state, name)
        try:
            rc, _out, err = docker.run(["update", "--restart=%s" % value, ref])
        except Exception as exc:
            failures.append("policy restore failed for %s: %s" % (name, exc))
            continue
        if rc != 0:
            failures.append("policy restore failed for %s: %s" % (name, (err or "").strip()))
            continue
        restored[name] = value
    if failures:
        raise BackupError("ROLLBACK_RESTART_POLICY_FAILED", "; ".join(failures))
    return restored


def restart_recorded_running(docker, fence_state):
    """Start only the services whose snapshot says `running is True`."""
    started = []
    failures = []
    for name in _present_services(fence_state):
        if fence_state["services"][name].get("was_running") is not True:
            continue
        ref = _service_ref(fence_state, name)
        try:
            rc, _out, err = docker.run(["start", ref])
        except Exception as exc:
            failures.append("start failed for %s: %s" % (name, exc))
            continue
        if rc != 0:
            failures.append("start failed for %s: %s" % (name, (err or "").strip()))
            continue
        started.append(name)
    if failures:
        raise BackupError("BACKUP_RESTART_FAILED", "; ".join(failures))
    return started


def _image_inspect_absent(err):
    text = (err or "").lower()
    return ("no such image" in text) or ("no such object" in text)


def _normalize_image_id(value):
    text = str(value or "").strip()
    if text.startswith("sha256:"):
        return text
    if text and all(char in "0123456789abcdef" for char in text):
        return "sha256:" + text
    return text


def _inspect_image_id_text(out):
    text = (out or "").strip()
    if not text or text == "[]":
        return ""
    try:
        payload = json.loads(text)
    except ValueError:
        return ""
    raw = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(raw, dict):
        return ""
    return _normalize_image_id(raw.get("Id"))


def _remove_rollback_tag(docker, tag, expected_image=None):
    rc, out, err = docker.run(["image", "inspect", tag])
    if rc != 0:
        if _image_inspect_absent(err):
            return tag
        raise BackupError(
            "ROLLBACK_TAG_INSPECT_FAILED",
            "docker image inspect failed for %s: %s" % (tag, (err or "").strip()),
        )
    if (out or "").strip() in ("", "[]"):
        return tag
    if expected_image:
        current = _inspect_image_id_text(out)
        if current != _normalize_image_id(expected_image):
            raise BackupError(
                "ROLLBACK_TAG_OWNERSHIP",
                "rollback tag %s no longer points at the recorded image" % tag,
            )
    rc, _out, err = docker.run(["image", "rm", tag])
    if rc != 0:
        raise BackupError("ROLLBACK_TAG_REMOVE_FAILED", "docker image rm failed for %s: %s" % (tag, (err or "").strip()))
    return tag


def reconcile_rollback_tag_intents(docker, fence_state):
    """Fold every persisted rollback-tag intent back into confirmed ownership.

    Returns the list of tags whose outcome is still unresolved. A confirmed
    tag joins `rollback_tags`; an absent tag needs no undo; an uncertain or
    foreign tag must keep the fence in place.
    """
    tags = fence_state.setdefault("rollback_tags", {})
    unresolved = []
    for name, intent in sorted((fence_state.get("rollback_tag_intents") or {}).items()):
        tag = intent.get("tag")
        image_id = intent.get("image_id")
        if not tag:
            continue
        status = _reconcile_rollback_tag(docker, tag, image_id)
        if status == "owned":
            tags[name] = tag
        elif status == "absent":
            continue
        else:
            unresolved.append(tag)
    return unresolved


def cleanup_owned_artifacts(docker, authority_root, fence_state, tx_id, *, owned_lock=False):
    """Remove only what this transaction created. A failed removal is not success.

    Every persisted rollback-tag intent is reconciled first, so an interrupt
    between `docker tag` and its confirmation can never lose the evidence that
    finds the orphan tag. The fence stays in place while any intent is still
    unresolved.
    """
    removed = {"rollback_tags": [], "rollback_compose": False, "lock_state": False, "fence_state": False}
    unresolved = reconcile_rollback_tag_intents(docker, fence_state)
    if unresolved:
        raise BackupError(
            "BACKUP_RECOVERY_INCOMPLETE",
            "rollback tag outcome is unresolved: %s" % ",".join(sorted(unresolved)),
        )
    tags = fence_state.get("rollback_tags") or {}
    for name, tag in sorted(tags.items()):
        expected = ((fence_state.get("services") or {}).get(name) or {}).get("image_id")
        _remove_rollback_tag(docker, tag, expected_image=expected)
        removed["rollback_tags"].append(tag)
    compose = rollback_compose_path(authority_root, tx_id)
    if fence_state.get("rollback_compose_owned") and compose.is_file() and not compose.is_symlink():
        compose.unlink()
        removed["rollback_compose"] = True
    if owned_lock:
        lock = lock_state_path(authority_root)
        if lock.is_file() and not lock.is_symlink():
            try:
                state = json.loads(lock.read_text(encoding="utf-8"))
            except ValueError:
                state = {"uncertain": True}
            if state.get("uncertain") or state.get("in_flight"):
                raise BackupError(
                    "BACKUP_LOCK_STATE_UNCERTAIN",
                    "refusing to delete lock evidence while the REVOKE outcome is uncertain",
                )
            lock.unlink()
            removed["lock_state"] = True
    if fence_state_path(authority_root).is_file():
        removed["fence_state"] = remove_owned_fence(authority_root, tx_id)
        if not removed["fence_state"]:
            raise BackupError("BACKUP_FENCE_STATE_PRESENT", "fence is no longer owned by %s" % tx_id)
    else:
        removed["fence_state"] = True
    return removed


def managed_export_name(database):
    return "pg/%s.export" % database


def default_manifest_path(authority_root, manifest_path=None):
    if manifest_path:
        return str(manifest_path)
    return str(Path(authority_root) / "deployment-manifest.json")


def require_managed_roles(managed_roles):
    roles = [role for role in (managed_roles or ()) if role]
    if not roles:
        raise BackupError("EXTERNAL_PG_ROLE_SCOPE_EMPTY", "managed roles must be a non-empty writer scope")
    return roles


def pg_source_is_external(docker, project, pgdata, external_pg_dsn):
    """True when the backup DSN names the only PostgreSQL of this deployment.

    A configured PGDATA or a project-owned `postgres` container selects the
    isolated copy of the built-in cluster instead.
    """
    if pgdata or not external_pg_dsn or docker is None:
        return False
    return resolve_site_container(docker, "postgres", project) is None


def require_export_sources(pgdata, redis_dir, rustfs_dir, external_s3=None, *, external_pg=False):
    missing = []
    if not external_pg and (not pgdata or not Path(pgdata).is_dir()):
        missing.append("pgdata")
    if not redis_dir or not Path(redis_dir).is_dir():
        missing.append("redis_dir")
    if external_s3 is None and (not rustfs_dir or not Path(rustfs_dir).is_dir()):
        missing.append("rustfs_dir")
    if missing:
        raise BackupError(
            "BACKUP_EXPORTER_UNAVAILABLE",
            "required isolated exporters are unavailable: %s" % ",".join(missing),
        )
    return True


def backup_pg_preflight(pg, managed_dbs, managed_roles, maintenance_db, manifest_path, authority_root, *,
                        docker=None, project=None, environ=None):
    """Client, connectivity, authority, privileges and prepared xacts before any stop."""
    if pg is None:
        raise BackupError("BACKUP_DRIVERS_REQUIRED", "no postgres driver wired")
    try:
        rows = pg.query(CONNECTIVITY_SQL, ())
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("BACKUP_PG_UNAVAILABLE", "PostgreSQL connectivity preflight failed: %s" % exc) from exc
    if not rows or not rows[0].get("ok"):
        raise BackupError("BACKUP_PG_UNAVAILABLE", "PostgreSQL connectivity preflight returned no row")
    report = canonical_preflight(
        manifest_path, pg, managed_dbs, managed_roles, maintenance_db,
        authority_root=authority_root, docker=docker, project=project, environ=environ,
    )
    assert_no_prepared_xacts(pg, managed_dbs, phase="preflight")
    return report


def acquire_install_lock(authority_root):
    """Hold the deployment install.lock for the backup window."""
    path = Path(authority_root) / INSTALL_LOCK_NAME
    if path.is_symlink():
        raise BackupError("UNSAFE_PATH", "install.lock must not be a symlink")
    handle = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, ARCHIVE_MODE)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(handle)
        raise BackupError("BACKUP_INSTALL_LOCK_HELD", "install.lock is already held")
    except OSError as exc:
        os.close(handle)
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            raise BackupError("BACKUP_INSTALL_LOCK_HELD", "install.lock is already held") from exc
        raise
    return handle


def release_install_lock(handle):
    if handle is None:
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)


def _reconcile_rollback_tag(docker, tag, expected_image):
    """Return owned, absent or uncertain for one rollback tag."""
    rc, out, err = docker.run(["image", "inspect", tag])
    if rc != 0:
        if _image_inspect_absent(err):
            return "absent"
        return "uncertain"
    if (out or "").strip() in ("", "[]"):
        return "absent"
    current = _inspect_image_id_text(out)
    if current and current == _normalize_image_id(expected_image):
        return "owned"
    if current:
        return "foreign"
    return "uncertain"


def refuse_existing_rollback_tag(docker, tag):
    rc, out, err = docker.run(["image", "inspect", tag])
    if rc == 0:
        text = (out or "").strip()
        if text and text != "[]":
            raise BackupError("BACKUP_ROLLBACK_TAG_EXISTS", "rollback tag %s already exists" % tag)
        return tag
    if _image_inspect_absent(err):
        return tag
    raise BackupError(
        "ROLLBACK_TAG_INSPECT_FAILED",
        "docker image inspect failed for %s: %s" % (tag, (err or "").strip()),
    )


def validate_pg_dump_stream(handle, database):
    """A managed export must be a real dump, read as a bounded stream.

    Only the header is inspected for the format check; the digest and the byte
    count are accumulated block by block, so a dump larger than memory never
    materialises in the process.
    """
    header = handle.read(DUMP_HEADER_BYTES)
    if not header:
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "managed export for %s is empty" % database)
    if header.lstrip().startswith(b"{") and b"managed-export" in header:
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "managed export for %s is a placeholder" % database)
    if not (header.startswith(b"PGDMP") or any(marker in header for marker in PG_DUMP_HEADER_MARKERS)):
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "managed export for %s is not a PostgreSQL dump" % database)
    digest = hashlib.sha256(header)
    size = len(header)
    while True:
        block = handle.read(STREAM_CHUNK)
        if not block:
            break
        size += len(block)
        digest.update(block)
    return digest.hexdigest(), size


def validate_pg_dump_file(path, database):
    with open(path, "rb") as handle:
        return validate_pg_dump_stream(handle, database)


def _require_rustfs_layout(root):
    """The data directory must be copyable; its files are not S3 objects."""
    for path in Path(root).rglob("*"):
        if path.is_symlink():
            raise BackupError("RUSTFS_LAYOUT_UNSUPPORTED", "refusing to index symlinked entry %s" % path)
        if not path.is_dir() and not path.is_file():
            raise BackupError("RUSTFS_LAYOUT_UNSUPPORTED", "entry %s is not a regular file" % path)
    return True


def _rustfs_container_id(fence_state):
    """Return the recorded RustFS id from the fence, including renamed containers."""
    services = fence_state.get("services") or {}
    for name in _present_services(fence_state):
        snapshot = services.get(name) or {}
        labels = snapshot.get("labels") or {}
        service = labels.get("com.docker.compose.service") or snapshot.get("compose_service") or ""
        if service == "rustfs" or name == "rustfs" or name.endswith("rustfs") or name.endswith("-rustfs"):
            return snapshot.get("cid") or name
    raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "no RustFS container is present for isolated export")


def default_export_members(bind_root, mega2_root, managed_dbs, identity_path, *, dump_paths=None,
                           redis_dir=None, rustfs_members=None, provenance_members=(), vault_state=None):
    """Formal backup inventory built from real dump, Redis and RustFS members."""
    if not dump_paths:
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "managed database dumps are required")
    members = directory_members(bind_root, "bind")
    runtime = Path(mega2_root)
    if (runtime / "config.toml").is_file():
        members.append({"name": "runtime/config.toml", "path": str(runtime / "config.toml"), "mode": ARCHIVE_MODE})
    members.extend(runtime_members(mega2_root))
    for database in managed_dbs:
        dump = Path(dump_paths[database])
        validate_pg_dump_file(dump, database)
        members.append({"name": managed_export_name(database), "path": str(dump), "mode": ARCHIVE_MODE})
    if redis_dir is not None:
        members.extend(redis_persistence_members(redis_dir))
    members.extend(list(rustfs_members or ()))
    members.extend(list(provenance_members or ()))
    members.append({"name": PG_IDENTITY_FILE, "path": str(identity_path), "mode": ARCHIVE_MODE})
    if vault_state is not None:
        members.append({"name": VAULT_MARKER_MEMBER, "data": vault_state, "mode": ARCHIVE_MODE})
    return members


def _container_mount_sources(raw):
    sources = []
    host = raw.get("HostConfig") if isinstance(raw.get("HostConfig"), dict) else {}
    for item in host.get("Binds") or ():
        source = _bind_source(str(item))
        if source:
            sources.append(source)
    for mount in raw.get("Mounts") or ():
        if not isinstance(mount, dict):
            continue
        source = mount.get("Source") or mount.get("Name")
        if source:
            sources.append(str(source))
    return sources


def _require_pgdata_mount(raw, pgdata):
    """The export source must be a mount of the resolved postgres container."""
    target = Path(pgdata)
    try:
        resolved = target.resolve()
    except OSError:
        resolved = target
    for source in _container_mount_sources(raw):
        candidate = Path(source)
        try:
            candidate = candidate.resolve()
        except OSError:
            pass
        if resolved == candidate or candidate in resolved.parents:
            return True
    raise BackupError(
        "PGDATA_SOURCE_UNPROVABLE",
        "PGDATA %s is not a mount of the resolved postgres container" % target,
    )


def fence_builtin_pg_source(docker, pgdata, *, project="mega2", role=None):
    """Stop the built-in postgres container and prove the PGDATA source is its own.

    The plan requires the built-in cluster to be exported from a stopped,
    isolated `--network none` copy. This helper resolves the container, proves
    the PGDATA root is one of its mounts, resolves the dump role from
    `POSTGRES_USER` and stops the container before the copy is taken.
    """
    raw = resolve_site_container(docker, "postgres", project)
    if raw is None:
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "no postgres container is present for the isolated export")
    _require_pgdata_mount(raw, pgdata)
    snapshot = _runtime_snapshot(raw)
    resolved_role = resolve_pg_role(raw, role)
    was_running = snapshot.get("running") is True
    policy = snapshot.get("restart_policy") or "no"
    ref = snapshot.get("id") or "postgres"
    partial = {"id": ref, "name": snapshot.get("name"), "role": resolved_role,
               "was_running": was_running, "restart_policy": policy}
    try:
        if was_running:
            rc, _out, err = docker.run(["update", "--restart=no", ref])
            if rc != 0:
                raise BackupError("PG_SERVER_STOP_FAILED", "docker update failed for %s: %s" % (ref, (err or "").strip()))
            rc, _out, err = docker.run(["stop", ref])
            if rc != 0:
                raise BackupError("PG_SERVER_STOP_FAILED", "docker stop failed for %s: %s" % (ref, (err or "").strip()))
        live = _runtime_snapshot(inspect_container(docker, ref))
        if live.get("running") is not False:
            raise BackupError("PGDATA_LIVE", "the built-in postgres container is still running")
        if pgdata_is_live(pgdata):
            raise BackupError(
                "PGDATA_LIVE",
                "PGDATA still carries postmaster.pid; the fenced source is not provably stopped",
            )
    except BaseException:
        # A refusal after the stop attempt must not strand the built-in server.
        restore_builtin_pg_source(docker, partial)
        raise
    return partial


PG_RESTART_ATTEMPTS = 120


PG_RESTART_INTERVAL = 0.5


def wait_for_pg_connection(pg, *, attempts=None, interval=None):
    """Wait for a real connection after `docker start` of the built-in server."""
    attempts = PG_RESTART_ATTEMPTS if attempts is None else attempts
    interval = PG_RESTART_INTERVAL if interval is None else interval
    detail = "no row"
    for index in range(max(1, attempts)):
        if index:
            time.sleep(interval)
        try:
            if pg.query(CONNECTIVITY_SQL, ()):
                return True
        except BackupError:
            raise
        except Exception as exc:
            detail = str(exc).strip()
    raise BackupError("BACKUP_PG_UNAVAILABLE", "PostgreSQL did not accept connections after its restart: %s" % detail)


SERVER_VERSION_SQL = "SELECT current_setting('server_version_num')::int AS version"


def server_pg_image(pg):
    """The official image whose client and server match the live server's major version."""
    rows = pg.query(SERVER_VERSION_SQL, ())
    version = rows[0].get("version") if rows else None
    if type(version) is not int or version < 100000:
        raise BackupError("BACKUP_PG_UNAVAILABLE", "PostgreSQL reported no usable server version: %r" % version)
    major = version // 10000
    return PG18_IMAGE if major == 18 else "postgres:%d" % major


def split_dsn_password(dsn):
    """`(dsn without its password, password)`, so the secret stays out of argv."""
    text = str(dsn)
    if "://" in text:
        parts = urllib.parse.urlsplit(text)
        userinfo, at, host = parts.netloc.rpartition("@")
        user, _sep, secret = userinfo.partition(":")
        password = urllib.parse.unquote(secret) or None
        query = []
        for item in parts.query.split("&") if parts.query else ():
            name, _sep, value = item.partition("=")
            if urllib.parse.unquote(name) == "password":
                password = urllib.parse.unquote(value)
            else:
                query.append(item)
        return urllib.parse.urlunsplit(
            (parts.scheme, user + at + host, parts.path, "&".join(query), parts.fragment)), password
    password = None
    kept = []
    for match in re.finditer(r"\s*(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|(?:[^\s'\\]|\\.)*)", text):
        if match.group(1) == "password":
            value = match.group(2)
            if value.startswith("'"):
                value = value[1:-1]
            password = re.sub(r"\\(.)", r"\1", value)
        else:
            kept.append("%s=%s" % match.groups())
    return " ".join(kept), password


EXTERNAL_PG_IDENTITY_SQL = (
    "SELECT current_database() || '|' || (SELECT system_identifier::text FROM pg_control_system()) || '|' || "
    "(SELECT oid::text FROM pg_database WHERE datname = current_database())"
)


class ExternalPgExport:
    """Dump an external server with a disposable client container.

    The managed writers have no CONNECT and are drained by then, and the tail
    check compares the statistics, so each `pg_dump` snapshot is the frozen state.
    """

    def __init__(self, docker, dsn, image):
        self.docker = docker
        self.dsn = dsn
        self.image = image

    def _client(self, program, database, *args, mount=None):
        target, password = split_dsn_password(dsn_for_database(self.dsn, database))
        argv = ["run", "--rm", "--network", "host", "--user", "%d:%d" % (os.getuid(), os.getgid()),
                "-e", "PGCONNECT_TIMEOUT=%d" % PSQL_CONNECT_TIMEOUT]
        options = {}
        if password is not None:
            argv.extend(["-e", "PGPASSWORD"])
            options["env"] = {"PGPASSWORD": password}
        if mount is not None:
            argv.extend(["-v", "%s:%s:rw" % (mount, PG_EXPORT_MOUNT)])
        argv.extend(["--entrypoint", program, self.image, "-w", "-d", target])
        rc, out, err = self.docker.run(argv + list(args), **options)
        return rc, out, _redact_secret(err, password)

    def prove(self, captured):
        """The client container reaches the same databases the identity was read from."""
        for database, entry in sorted((captured.get("databases") or {}).items()):
            rc, out, err = self._client("psql", database, "-X", "-tAc", EXTERNAL_PG_IDENTITY_SQL)
            if rc != 0:
                raise BackupError(
                    "BACKUP_EXPORTER_UNAVAILABLE",
                    "the export client cannot reach %s: %s" % (database, (err or "").strip()),
                )
            expected = "%s|%s|%s" % (database, captured.get("system_identifier"), entry.get("oid"))
            if (out or "").strip() != expected:
                raise BackupError(
                    "PG_EXPORT_IDENTITY_MISMATCH", "the export client reached another server for %s" % database,
                )
        return True

    def dump(self, databases, out_dir, captured):
        self.prove(captured)
        root = ensure_private_dir(out_dir)
        dumps = {}
        for database in databases:
            name = "%s.sql" % database
            rc, _out, err = self._client(
                "pg_dump", database, "-Fp", "-f", "%s/%s" % (PG_EXPORT_MOUNT, name), mount=root,
            )
            if rc != 0:
                raise BackupError("PG_EXPORT_FAILED", "pg_dump failed for %s: %s" % (database, (err or "").strip()))
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise BackupError("PG_EXPORT_FAILED", "pg_dump produced no file for %s" % database)
            os.chmod(path, ARCHIVE_MODE)
            validate_pg_dump_file(path, database)
            dumps[database] = path
        return dumps


def external_vault_state(connect, databases):
    """`read_vault_state` over the backup connections of an external server."""
    def scalars(database, sql):
        return [str(next(iter(row.values()))) for row in connect(database).query(sql, ())]

    return read_vault_state(scalars, databases)


def restore_builtin_pg_source(docker, source):
    """Put the built-in postgres container back the way the fence found it."""
    ref = source["id"]
    errors = []
    rc, _out, err = docker.run(["update", "--restart=%s" % source["restart_policy"], ref])
    if rc != 0:
        errors.append("restart policy restore failed for %s: %s" % (ref, (err or "").strip()))
    if source["was_running"]:
        rc, _out, err = docker.run(["start", ref])
        if rc != 0:
            errors.append("start failed for %s: %s" % (ref, (err or "").strip()))
    return errors


def default_site_export(docker, *, authority_root, tx_id, bind_root, mega2_root, managed_dbs,
                        identity_path, pgdata, redis_dir, rustfs_dir, pg_image, fence_state,
                        rustfs_objects=None, work=None, captured=None, project="mega2", pg_role=None,
                        external_s3=None, external_pg=None, connect=None):
    """Run the PG, RustFS and Redis exporters and return archive members.

    `external_pg` replaces the isolated copy of the built-in cluster when the
    deployment has no PostgreSQL of its own.
    """
    require_export_sources(pgdata, redis_dir, rustfs_dir, external_s3, external_pg=external_pg is not None)
    if docker is None:
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "isolated export requires a docker driver")
    owned_here = False
    if work is None:
        work = reserve_exclusive_dir(Path(authority_root) / (".backup-export-%s" % tx_id))
        owned_here = True
    else:
        work = Path(work)
    source = None
    try:
        if external_pg is None:
            source = fence_builtin_pg_source(docker, pgdata, project=project, role=pg_role)
    except BaseException:
        if owned_here:
            remove_owned_dir(work)
        raise
    restore_errors = []
    body_error = None
    try:
        try:
            copy_dir = work / "pgdata"
            socket_dir = work / "pgsocket"
            dump_dir = work / "pgdump"
            rustfs_copy = work / "rustfs-copy"
            rustfs_out = work / "rustfs-out"
            redis_snap = work / "redis-snapshot"
            dump_paths = {}
            if external_pg is not None:
                dump_paths = external_pg.dump(managed_dbs, dump_dir, captured)
                vault_state = external_vault_state(connect, managed_dbs)
            else:
                image = default_pg_image(pgdata, pg_image)
                frozen_pgdata_copy(pgdata, copy_dir)
                exported = isolated_pg_export(
                    docker, image, copy_dir, socket_dir, dump_dir, managed_dbs,
                    user=source["role"], captured=captured,
                )
                for item in exported["dumps"]:
                    dump = Path(item["dump"])
                    if not dump.is_file():
                        raise BackupError("PG_EXPORT_FAILED", "pg_dump produced no file for %s" % item["database"])
                    validate_pg_dump_file(dump, item["database"])
                    dump_paths[item["database"]] = dump
                vault_state = exported.get("vault_state")
            if external_s3 is not None:
                external_s3_export(docker, external_s3, rustfs_out)
            else:
                objects = list(rustfs_objects) if rustfs_objects is not None else None
                frozen_pgdata_copy(rustfs_dir, rustfs_copy)
                isolated_rustfs_export(docker, None, rustfs_copy, rustfs_out, objects)
            rustfs_members = directory_members(rustfs_out, "rustfs", mode=ARCHIVE_MODE)
            if not rustfs_members:
                raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "RustFS export produced no members")
            freeze_redis_snapshot(redis_dir, redis_snap)
            return default_export_members(
                bind_root, mega2_root, managed_dbs, identity_path,
                dump_paths=dump_paths, redis_dir=redis_snap, rustfs_members=rustfs_members,
                provenance_members=authority_provenance_members([bind_root, mega2_root]),
                vault_state=vault_state,
            )
        except BaseException as exc:
            body_error = exc
            if owned_here:
                remove_owned_dir(work)
            raise
    finally:
        restore_errors = [] if source is None else restore_builtin_pg_source(docker, source)
        if restore_errors:
            detail = "; ".join(restore_errors)
            if body_error is not None:
                raise BackupError(
                    "PG_SERVER_RESTART_FAILED",
                    "%s; the built-in postgres could not be restored: %s" % (body_error, detail),
                ) from body_error
            raise BackupError("PG_SERVER_RESTART_FAILED", detail)


def validate_export_output(archive_path, identity_path, *, managed_dbs=(), mega2_root=None, captured=None):
    """Success needs a real archive whose identity matches the captured document."""
    path = Path(archive_path)
    if not path.is_file() or path.is_symlink():
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "export produced no archive at %s" % path)
    external = read_pg_physical_identity(identity_path)
    try:
        archive = tarfile.open(path, "r:gz")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "export produced no readable archive at %s" % path) from exc
    with archive:
        names = archive.getnames()
        if PG_IDENTITY_FILE not in names:
            raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "archive lacks %s" % PG_IDENTITY_FILE)
        raw = archive.extractfile(PG_IDENTITY_FILE).read()
        try:
            archived = validate_pg_identity(json.loads(raw.decode("utf-8")))
        except (BackupError, ValueError, UnicodeError) as exc:
            raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "archived identity is not the captured document") from exc
        expected = validate_pg_identity(dict(captured or external))
        if archived != expected:
            raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "archived identity disagrees with the captured document")
        missing = [managed_export_name(database) for database in managed_dbs if managed_export_name(database) not in names]
        if missing:
            raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "archive lacks managed export %s" % ",".join(missing))
        for database in managed_dbs:
            with archive.extractfile(managed_export_name(database)) as handle:
                validate_pg_dump_stream(handle, database)
        if mega2_root is not None and (Path(mega2_root) / "config.toml").is_file() and "runtime/config.toml" not in names:
            raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "archive lacks runtime/config.toml")
        index = json.loads(archive.extractfile("manifest.json").read().decode("utf-8"))
        for item in index.get("members") or ():
            name = item.get("name")
            if not name or name not in names:
                raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "archive lacks indexed member %s" % name)
            with archive.extractfile(name) as handle:
                digest, size, _peak = stream_sha256_size(handle)
            if item.get("sha256") != digest or int(item.get("size", -1)) != size:
                raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "indexed member digest mismatch for %s" % name)
            if item.get("classification") == PROVENANCE_ONLY:
                if not str(name).startswith("%s/" % PROVENANCE_DIR):
                    raise BackupError(
                        "BACKUP_OUTPUT_INCOMPLETE", "provenance member %s is outside %s/" % (name, PROVENANCE_DIR)
                    )
                if int(item.get("mode", 0)) != READ_ONLY_MEMBER_MODE:
                    raise BackupError(
                        "BACKUP_OUTPUT_INCOMPLETE", "provenance member %s is not %04o" % (name, READ_ONLY_MEMBER_MODE)
                    )
        leaked = [
            name for name in names
            if name.endswith("/" + AUTHORITY_ARTIFACT) and not name.startswith("%s/" % PROVENANCE_DIR)
        ]
        if leaked:
            raise BackupError(
                "BACKUP_OUTPUT_INCOMPLETE",
                "the authority artifact entered the ordinary payload: %s" % ",".join(sorted(leaked)),
            )
        index_member = "rustfs/%s/%s" % (RUSTFS_METADATA_DIR, RUSTFS_INDEX_NAME)
        if index_member in names:
            opaque = json.loads(archive.extractfile(index_member).read().decode("utf-8"))
            for opaque_id in sorted(opaque):
                entry = opaque[opaque_id] or {}
                member = "rustfs/%s/%s" % (RUSTFS_OBJECT_DIR, opaque_id)
                if member not in names:
                    raise BackupError(
                        "BACKUP_OUTPUT_INCOMPLETE", "archive lacks opaque object %s" % opaque_id
                    )
                with archive.extractfile(member) as handle:
                    digest, size, _peak = stream_sha256_size(handle)
                if entry.get("sha256") != digest or int(entry.get("size", -1)) != size:
                    raise BackupError(
                        "BACKUP_OUTPUT_INCOMPLETE",
                        "opaque object %s does not match the archived bytes" % opaque_id,
                    )
    assert_bundle_kind({"index": index})
    return {"archive": str(path), "members": len(names)}


def _fsync_path(path):
    handle = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def publish_staged_archive(staged, destination):
    """Admit a complete pair, and unwind only links owned by this publication."""
    staged, destination = Path(staged), Path(destination)
    verify_archive(staged)
    anchor = archive_anchor_path(staged)
    target = archive_anchor_path(destination)
    if target.exists() or target.is_symlink():
        raise BackupError("BACKUP_ARCHIVE_EXISTS", "destination anchor already exists")
    published = _link_staged_file(staged, destination)
    try:
        _link_staged_file(anchor, target)
    except BaseException:
        if os.path.lexists(destination) and os.path.samestat(destination.lstat(), published):
            destination.unlink()
            _fsync_dir(destination.parent)
        raise
    staged.unlink()
    anchor.unlink()
    _fsync_dir(staged.parent)
    return destination


def _link_staged_file(staged, destination):
    """Publish without replacing a destination that appeared during the run."""
    staged = Path(staged)
    destination = Path(destination)
    if destination.exists() or destination.is_symlink():
        raise BackupError("BACKUP_ARCHIVE_EXISTS", "refusing to replace the existing archive %s" % destination)
    _fsync_path(staged)
    owned_sibling = None
    owned_stat = None
    linked_dest = False
    try:
        try:
            os.link(str(staged), str(destination))
            linked_dest = True
        except FileExistsError:
            raise BackupError("BACKUP_ARCHIVE_EXISTS", "refusing to replace the existing archive %s" % destination)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            sibling = destination.parent / (".%s.%s.publish" % (destination.name, os.urandom(8).hex()))
            fd = os.open(str(sibling), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, ARCHIVE_MODE)
            owned_sibling = sibling
            owned_stat = os.fstat(fd)
            try:
                with open(staged, "rb") as source, os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(source, out)
                    out.flush()
                    os.fsync(out.fileno())
            except BaseException:
                try:
                    owned_sibling.unlink()
                except OSError:
                    pass
                owned_sibling = None
                raise
            try:
                os.link(str(owned_sibling), str(destination))
                linked_dest = True
            except FileExistsError:
                raise BackupError("BACKUP_ARCHIVE_EXISTS", "refusing to replace the existing archive %s" % destination)
        os.chmod(destination, ARCHIVE_MODE)
        parent = os.open(str(destination.parent), os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    except BaseException:
        if linked_dest and destination.exists() and not destination.is_symlink():
            try:
                same_stage = destination.stat().st_ino == staged.stat().st_ino
                same_sibling = (
                    owned_sibling is not None
                    and owned_sibling.exists()
                    and destination.stat().st_ino == owned_sibling.stat().st_ino
                )
                if same_stage or same_sibling:
                    destination.unlink()
            except OSError:
                pass
        raise
    finally:
        if owned_sibling is not None and owned_sibling.exists() and not owned_sibling.is_symlink():
            try:
                current = os.lstat(owned_sibling)
                if current.st_ino == owned_stat.st_ino and current.st_dev == owned_stat.st_dev:
                    owned_sibling.unlink()
            except OSError:
                pass
    return owned_stat or staged.stat()


def _exclusive_stage_path(authority_root, archive_path, tx_id):
    stage_dir = reserve_exclusive_dir(Path(authority_root) / (".backup-stage-%s" % tx_id))
    staged = stage_dir / (".%s.%s.partial" % (Path(archive_path).name, tx_id))
    fd = os.open(str(staged), os.O_WRONLY | os.O_CREAT | os.O_EXCL, ARCHIVE_MODE)
    os.close(fd)
    return stage_dir, staged


def recheck_backup_authority(manifest_path, authority_root, *, docker=None, project=None, environ=None):
    """Refresh the write-authority decision after the install lock is held."""
    return preflight_gate(
        manifest_path, authority_root=authority_root, docker=docker, project=project, environ=environ
    )


def recheck_service_preimage(docker, fence_state, *, project="mega2"):
    """Refuse when a recorded service changed state or an absent service appeared."""
    if docker is None or not isinstance(fence_state, dict):
        return fence_state
    for name in _present_services(fence_state):
        recorded = fence_state["services"][name]
        raw = inspect_container(docker, recorded.get("cid") or name)
        snapshot = _runtime_snapshot(raw)
        if recorded.get("cid") and snapshot["id"] != recorded.get("cid"):
            raise BackupError(
                "BACKUP_CONTAINER_REPLACED",
                "%s was replaced: recorded %s, live %s" % (name, recorded.get("cid"), snapshot["id"]),
            )
        if snapshot.get("running") != recorded.get("was_running") or snapshot.get("status") != fence_state["service_status"].get(name):
            raise BackupError(
                "BACKUP_SERVICE_STATE_DRIFT",
                "%s changed from running=%r status=%r to running=%r status=%r"
                % (name, recorded.get("was_running"), fence_state["service_status"].get(name), snapshot.get("running"), snapshot.get("status")),
            )
    for name in fence_state.get("absent_services") or ():
        appeared = resolve_site_container(docker, name, project)
        if appeared is not None:
            raise BackupError(
                "BACKUP_SERVICE_APPEARED",
                "service %s was recorded absent and is now present" % name,
            )
    return fence_state


def revalidate_fence_ownership(docker, fence_state):
    """Refuse when a recorded container id is gone or the live name moved."""
    if docker is None or not isinstance(fence_state, dict):
        return fence_state
    for name in _present_services(fence_state):
        recorded = fence_state["services"][name].get("cid")
        raw = inspect_container(docker, recorded or name)
        snapshot = _runtime_snapshot(raw)
        if recorded and snapshot["id"] != recorded:
            raise BackupError(
                "BACKUP_CONTAINER_REPLACED",
                "%s was replaced: recorded %s, live %s" % (name, recorded, snapshot["id"]),
            )
        try:
            named = inspect_container(docker, name)
        except BackupError:
            named = None
        if named is not None and recorded and _runtime_snapshot(named)["id"] != recorded:
            raise BackupError(
                "BACKUP_CONTAINER_REPLACED",
                "%s name now resolves to %s, not recorded %s" % (name, _runtime_snapshot(named)["id"], recorded),
            )
    return fence_state


def complete_write_authority(docker, authority, manifest_path, authority_root, *, project, anchor_image=None,
                             environ=None):
    """Canonical (3): finish a required adoption under the locks, before the fence.

    Runs only after every read-only check has passed. The result must read
    back as `v1_ready` with the deployment id the adoption returned.
    """
    if authority.get("state") == "v1_ready":
        return authority
    manifest = _manifest_module()
    adapter = ManifestDockerAdapter(docker)
    try:
        image = anchor_image or manifest.resolve_anchor_image(project, adapter, allow_pull=False)
        adopted = manifest.commit_local_write_authority_adoption(
            authority, adapter, anchor_image=image, environ=environ,
        )
    except (manifest.AuthorityError, manifest.ManifestError) as exc:
        raise BackupError(exc.code, exc.message) from exc
    current = preflight_gate(
        manifest_path, authority_root=authority_root, docker=docker, project=project, environ=environ,
    )
    expected = (adopted.get("manifest") or {}).get("deployment_id")
    observed = (current.get("manifest") or {}).get("deployment_id") or current.get("deployment_id")
    if current.get("state") != "v1_ready" or not expected or observed != expected:
        raise BackupError("AUTHORITY_CONFLICT", "the adopted write authority did not read back as v1_ready")
    return current


def _consistency_extra(manifest_path, project, generation):
    """Index evidence that PG and storage were captured in one generation.

    PG was drained and the storage tree frozen under `generation`; it is read
    again after both exports, so a commit in between is refused.
    """
    after = _disk_generation(manifest_path)
    if after != generation:
        raise BackupError(
            "BACKUP_CONSISTENCY_VIOLATED",
            "the deployment generation moved from %d to %d during the export" % (generation, after),
        )
    return {
        "project": project, "pg_generation": generation, "storage_generation": after, "prepared_xacts": 0,
    }


def return_recorded_services(docker, authority_root, fence_state, tx_id, *, project="mega2"):
    """Return every service to its recorded policy and running state.

    A container confirmed to be gone is rebuilt with the whole old generation
    from the pinned rollback compose, and only services recorded running are
    started. An uncertain inspect is an error, never an absence.
    """
    missing = []
    for name in _present_services(fence_state):
        rc, _out, err = docker.run(["inspect", _service_ref(fence_state, name)])
        if rc != 0:
            if not _inspect_is_absence(err):
                raise BackupError("BACKUP_INSPECT_FAILED", "cannot inspect %s: %s" % (name, (err or "").strip()))
            missing.append(name)
    if not missing:
        errors = []
        policies, started = {}, []
        try:
            policies = restore_restart_policies(docker, fence_state)
        except BackupError as exc:
            errors.append(exc)
        try:
            started = restart_recorded_running(docker, fence_state)
        except BackupError as exc:
            errors.append(exc)
        if errors:
            raise BackupError(errors[0].code, "; ".join(str(item) for item in errors))
        return policies, started
    rebuilt = recover_backup_failure(docker, authority_root, fence_state, tx_id, project=project)
    started = []
    for name, cid in sorted(rebuilt["resolved"].items()):
        wanted = fence_state["services"][name].get("was_running") is True
        if _runtime_snapshot(inspect_container(docker, cid))["running"] is not wanted:
            raise BackupError("BACKUP_RESTART_FAILED", "%s did not return to its recorded state" % name)
        if wanted:
            started.append(name)
    return rebuilt["restart_policies"], started


def _recover_run_backup(docker, pg, authority_root, fence_state, tx_id, *, barrier_started, owned_lock, published,
                        project="mega2", pg_restarted=False):
    """Attempt partial cleanup, PG restore and service recovery independently."""
    errors = []
    pg_ok = not owned_lock
    if owned_lock and lock_state_path(authority_root).is_file():
        try:
            state = json.loads(lock_state_path(authority_root).read_text(encoding="utf-8"))
            if state.get("uncertain"):
                pg_ok = False
                errors.append("lock outcome is uncertain")
            elif state.get("undone"):
                pg_ok = True
            else:
                undo = dict(state)
                undo["apply_order"] = _lock_undo_order(state)
                undo["preimage"] = {db: state["preimage"][db] for db in undo["apply_order"]}
                if undo["apply_order"]:
                    if pg_restarted:
                        wait_for_pg_connection(pg)
                    restore_external_pg_lock_state(pg, undo)
                state["applied"] = []
                state["in_flight"] = None
                state["undone"] = True
                persist_lock_state(authority_root, state)
                pg_ok = True
        except Exception as restore_exc:
            errors.append(str(restore_exc))
            pg_ok = False
    services_ok = not barrier_started
    if barrier_started:
        try:
            return_recorded_services(docker, authority_root, fence_state, tx_id, project=project)
            services_ok = True
        except Exception as recovery_exc:
            errors.append(str(recovery_exc))
    return {"pg_ok": pg_ok, "services_ok": services_ok, "errors": errors, "published": published}


def exporter_preflight(docker, *, pg, connect, managed_dbs, pgdata, redis_dir, rustfs_dir,
                       pg_image, project, pg_role, external_s3=None, external_pg=None):
    """Read-only proof that the real exporter can run, before any mutation.

    The plan requires the per-database exporter rights (tables, sequences, RLS
    and ACLs) to be measured before the first tag, ACL change or stop. The
    export source, the dump role, the isolated image and the RustFS/Redis
    layouts are proven in the same read-only pass.
    """
    if docker is None:
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "isolated export requires a docker driver")
    require_export_sources(pgdata, redis_dir, rustfs_dir, external_s3, external_pg=external_pg is not None)
    if external_pg is not None:
        role, image = None, external_pg.image
    else:
        raw = resolve_site_container(docker, "postgres", project)
        if raw is None:
            raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "no postgres container is present for the isolated export")
        _require_pgdata_mount(raw, pgdata)
        role = resolve_pg_role(raw, pg_role)
        image = default_pg_image(pgdata, pg_image)
    if not image:
        raise BackupError("BACKUP_EXPORTER_UNAVAILABLE", "no postgres image for the isolated export")
    if external_s3 is None:
        _require_rustfs_layout(rustfs_dir)
    else:
        require_external_s3_export(probe_external_s3(docker, **external_s3_target(external_s3)))
    _redis_aof_complete(redis_dir)
    report = {"role": role, "image": image, "databases": list(managed_dbs)}
    for database in managed_dbs:
        try:
            handle = connect(database)
        except BackupError:
            raise
        except Exception as exc:
            raise BackupError(
                "BACKUP_EXPORTER_UNAVAILABLE",
                "no exporter connection for %s: %s" % (database, exc),
            ) from exc
        rows = handle.query(EXPORTER_CAPABILITY_SQL, ())
        if not isinstance(rows, (list, tuple)) or len(rows) != 1 or not isinstance(rows[0], dict):
            raise BackupError(
                "BACKUP_EXPORTER_UNAVAILABLE", "exporter capability evidence is missing for %s" % database
            )
        row = rows[0]
        if row.get("datname") != database:
            raise BackupError(
                "BACKUP_EXPORTER_UNAVAILABLE",
                "exporter connection for %s is attached to %r" % (database, row.get("datname")),
            )
        for field in EXPORTER_CAPABILITY_FIELDS[1:]:
            value = row.get(field)
            if value is None or isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise BackupError(
                    "BACKUP_EXPORTER_UNAVAILABLE",
                    "exporter capability %s for %s is not a nonnegative count" % (field, database),
                )
    report["identity"] = collect_pg_physical_identity(pg, managed_dbs, connect=connect)
    if external_pg is not None:
        external_pg.prove(report["identity"])
    return report


def run_backup(docker, pg, authority_root, fence_state, tx_id, archive_path, *,
               bind_root, mega2_root, managed_dbs, managed_roles, apply_order,
               export_phase=None, project="mega2", maintenance_db=None, connect=None,
               manifest_path=None, pgdata=None, redis_dir=None, rustfs_dir=None,
               pg_image=None, rustfs_objects=None, pg_role=None, anchor_image=None,
               environ=None, external_s3=None, external_pg_dsn=None):
    """Transactional backup: exclusive ownership, staged archive, full undo."""
    archive_path = Path(archive_path)
    if archive_path.exists() or archive_path.is_symlink():
        raise BackupError("BACKUP_ARCHIVE_EXISTS", "refusing to replace the existing archive %s" % archive_path)
    if lock_state_path(authority_root).exists() or lock_state_path(authority_root).is_symlink():
        raise BackupError("BACKUP_LOCK_STATE_PRESENT", "refusing to consume an existing %s" % LOCK_STATE_NAME)
    if os.path.lexists(fence_state_path(authority_root)):
        raise BackupError("BACKUP_FENCE_STATE_PRESENT", "refusing to consume an existing backup fence")
    require_running_flags(fence_state)
    if connect is None:
        raise BackupError("PG_IDENTITY_CONNECT_REQUIRED", "each managed database needs its own connection")
    managed_roles = require_managed_roles(managed_roles)
    if maintenance_db and maintenance_db in set(managed_dbs or ()):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "managed databases include the maintenance database")
    manifest_path = default_manifest_path(authority_root, manifest_path)
    external_source = export_phase is None and pg_source_is_external(docker, project, pgdata, external_pg_dsn)
    external_pg = None
    if export_phase is None:
        require_export_sources(pgdata, redis_dir, rustfs_dir, external_s3, external_pg=external_source)
    install_fd = acquire_install_lock(authority_root)
    operational = None
    try:
        operational = acquire_operational_locks(docker, project, authority_root, anchor_image=anchor_image)
        preflight = backup_pg_preflight(
            pg, managed_dbs, managed_roles, maintenance_db, manifest_path, authority_root,
            docker=docker, project=project, environ=environ,
        )
        if external_source:
            external_pg = ExternalPgExport(docker, external_pg_dsn, pg_image or server_pg_image(pg))
        if export_phase is None:
            exporter_preflight(
                docker, pg=pg, connect=connect, managed_dbs=list(managed_dbs or ()),
                pgdata=pgdata, redis_dir=redis_dir, rustfs_dir=rustfs_dir,
                pg_image=pg_image, project=project, pg_role=pg_role, external_s3=external_s3,
                external_pg=external_pg,
            )
        complete_write_authority(
            docker, preflight["authority"], manifest_path, authority_root,
            project=project, anchor_image=anchor_image, environ=environ,
        )
        generation = _disk_generation(manifest_path)
    except BaseException:
        release_install_lock(install_fd)
        if operational is not None:
            operational.release()
        raise
    fence_state = dict(fence_state)
    # The tail check looks absent services up under the project they belong to.
    fence_state["project"] = project
    fence_state["external_pg_lock_state"] = dict(preflight["external_pg_lock_state"])
    fence_state["tx_id"] = tx_id
    try:
        if archive_path.exists() or archive_path.is_symlink():
            raise BackupError("BACKUP_ARCHIVE_EXISTS", "refusing to replace the existing archive %s" % archive_path)
        if lock_state_path(authority_root).exists() or lock_state_path(authority_root).is_symlink():
            raise BackupError("BACKUP_LOCK_STATE_PRESENT", "refusing to consume an existing %s" % LOCK_STATE_NAME)
        fence_state["project"] = project
        fence_state["authority_root"] = str(authority_root)
        acquire_fence(authority_root, fence_state)
        try:
            recheck_backup_authority(
                manifest_path, authority_root, docker=docker, project=project, environ=environ
            )
            recheck_service_preimage(docker, fence_state, project=project)
            revalidate_fence_ownership(docker, fence_state)
        except BaseException:
            remove_owned_fence(authority_root, tx_id)
            raise
    except BaseException:
        release_install_lock(install_fd)
        if operational is not None:
            operational.release()
        raise
    barrier_started = False
    owned_lock = False
    published = False
    stage_dir = None
    staged = None
    captured = None
    owned_stage = False
    owned_export = None
    try:
        stage_dir, staged = _exclusive_stage_path(authority_root, archive_path, tx_id)
        owned_stage = True
        tags = fence_state.setdefault("rollback_tags", {})
        intents = fence_state.setdefault("rollback_tag_intents", {})
        made = []
        try:
            for name in _present_services(fence_state):
                snapshot = fence_state["services"][name]
                tag = rollback_tag_name(project, tx_id, name)
                refuse_existing_rollback_tag(docker, tag)
                intents[name] = {"tag": tag, "image_id": snapshot["image_id"]}
                write_fence_state(authority_root, fence_state)
                try:
                    rc, _out, err = docker.run(["tag", snapshot["image_id"], tag])
                except BackupError:
                    rc, err = 1, "tag acknowledgement lost"
                    reconciled = _reconcile_rollback_tag(docker, tag, snapshot["image_id"])
                    if reconciled == "owned":
                        tags[name] = tag
                        made.append(tag)
                        write_fence_state(authority_root, fence_state)
                        raise
                    if reconciled == "absent":
                        raise BackupError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: acknowledgement lost" % name)
                    raise BackupError(
                        "BACKUP_RECOVERY_INCOMPLETE",
                        "rollback tag %s is unresolved after a lost acknowledgement" % tag,
                    )
                if rc != 0:
                    raise BackupError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: %s" % (name, (err or "").strip()))
                confirmed = _reconcile_rollback_tag(docker, tag, snapshot["image_id"])
                if confirmed != "owned":
                    raise BackupError("ROLLBACK_TAG_FAILED", "docker tag for %s did not land on the recorded image" % name)
                tags[name] = tag
                made.append(tag)
                write_fence_state(authority_root, fence_state)
        except BaseException as tag_exc:
            unresolved = False
            for name, intent in list(intents.items()):
                status = _reconcile_rollback_tag(docker, intent["tag"], intent["image_id"])
                if status == "owned":
                    tags[name] = intent["tag"]
                    if intent["tag"] not in made:
                        made.append(intent["tag"])
                elif status in ("uncertain", "foreign"):
                    unresolved = True
            if unresolved or getattr(tag_exc, "code", None) == "BACKUP_RECOVERY_INCOMPLETE":
                write_fence_state(authority_root, fence_state)
                raise BackupError(
                    "BACKUP_RECOVERY_INCOMPLETE",
                    "rollback tag outcome is unresolved; fence evidence was kept",
                ) from tag_exc
            for name, tag in list(tags.items()):
                expected = ((fence_state.get("services") or {}).get(name) or {}).get("image_id")
                _remove_rollback_tag(docker, tag, expected_image=expected)
            tags.clear()
            intents.clear()
            raise
        write_rollback_compose(authority_root, fence_state, tx_id)
        write_fence_state(authority_root, fence_state)
        state = capture_lock_preimage(
            pg, managed_dbs, apply_order, managed_roles=managed_roles, maintenance_db=maintenance_db
        )
        persist_lock_state(authority_root, state, create=True)
        owned_lock = True
        apply_lock_state(pg, state, managed_roles, authority_root=authority_root)
        fence_state["external_pg_lock_state"].update({
            "apply_order": list(state["apply_order"]),
            "preimage": dict(state["preimage"]),
            "maintenance_db": maintenance_db,
        })
        write_fence_state(authority_root, fence_state)
        frozen_dbs, frozen_roles = freeze_backup_scope(
            managed_dbs, managed_roles, fence_state, maintenance_db=maintenance_db
        )
        revalidate_fence_ownership(docker, fence_state)
        barrier_started = True
        barrier = close_bound_barrier(docker, fence_state)
        require_closed_barrier(barrier, fence_state, docker=docker)
        drained = drain_external_pg_sessions(pg, frozen_dbs, frozen_roles, maintenance_db=maintenance_db)
        confirm_scoped_quiescence(pg, frozen_dbs, frozen_roles, drained)
        assert_no_prepared_xacts(pg, frozen_dbs, phase="drain")
        identity_path = Path(authority_root) / PG_IDENTITY_FILE
        captured = collect_pg_physical_identity(pg, frozen_dbs, connect=connect)
        write_pg_physical_identity(identity_path, captured)
        recheck_fenced_barrier(docker, fence_state)
        before = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=frozen_dbs
        )
        if export_phase is None:
            owned_export = reserve_exclusive_dir(Path(authority_root) / (".backup-export-%s" % tx_id))
            members = (
                default_site_export(
                    docker,
                    authority_root=authority_root,
                    tx_id=tx_id,
                    bind_root=bind_root,
                    mega2_root=mega2_root,
                    managed_dbs=frozen_dbs,
                    identity_path=identity_path,
                    pgdata=pgdata,
                    redis_dir=redis_dir,
                    rustfs_dir=rustfs_dir,
                    pg_image=pg_image,
                    fence_state=fence_state,
                    rustfs_objects=rustfs_objects,
                    work=owned_export,
                    captured=captured,
                    project=project,
                    pg_role=pg_role,
                    external_s3=external_s3,
                    external_pg=external_pg,
                    connect=connect,
                )
            )
            if external_pg is None:
                # `docker start` returns before the server accepts connections.
                wait_for_pg_connection(pg)
            assert_no_prepared_xacts(pg, frozen_dbs, phase="export")
            write_archive(staged, members, extra=_consistency_extra(manifest_path, project, generation))
        else:
            export_phase(staged)
        assert_no_prepared_xacts(pg, frozen_dbs, phase="tail")
        recheck_fenced_barrier(docker, fence_state)
        after = capture_tail_baseline(
            docker, fence_state, bind_root=bind_root, mega2_root=mega2_root, pg=pg, managed_dbs=frozen_dbs
        )
        tail_verification(before, after)
        output = validate_export_output(
            staged, identity_path, managed_dbs=frozen_dbs, mega2_root=mega2_root, captured=captured
        )
        publish_staged_archive(staged, archive_path)
        published = True
        pg_restored = restore_external_pg_lock_state(pg, state)
        policies, started = return_recorded_services(docker, authority_root, fence_state, tx_id, project=project)
        residue = cleanup_owned_artifacts(docker, authority_root, fence_state, tx_id, owned_lock=True)
        if owned_stage:
            remove_owned_dir(stage_dir)
            owned_stage = False
        if owned_export is not None:
            remove_owned_dir(owned_export)
            owned_export = None
        return {
            "ok": True,
            "archive": str(archive_path),
            "members": output["members"],
            "pg_restored": pg_restored["restored"],
            "restart_policies": policies,
            "restarted": started,
            "residue": residue,
        }
    except BaseException as exc:
        cleanup_errors = []
        if owned_stage and staged is not None:
            try:
                if staged.exists() and not staged.is_symlink():
                    staged.unlink()
            except Exception as cleanup_exc:
                cleanup_errors.append(str(cleanup_exc))
        if owned_stage:
            try:
                remove_owned_dir(stage_dir)
            except Exception as cleanup_exc:
                cleanup_errors.append(str(cleanup_exc))
        if owned_export is not None:
            try:
                remove_owned_dir(owned_export)
            except Exception as cleanup_exc:
                cleanup_errors.append(str(cleanup_exc))
        outcome = _recover_run_backup(
            docker, pg, authority_root, fence_state, tx_id,
            barrier_started=barrier_started, owned_lock=owned_lock, published=published, project=project,
            pg_restarted=owned_export is not None and external_pg is None,
        )
        outcome["errors"].extend(cleanup_errors)
        compose = rollback_compose_path(authority_root, tx_id)
        evidence_missing = barrier_started and not compose.is_file()
        if outcome["pg_ok"] and outcome["services_ok"] and not evidence_missing and not outcome["errors"]:
            try:
                cleanup_owned_artifacts(docker, authority_root, fence_state, tx_id, owned_lock=owned_lock)
            except Exception as cleanup_exc:
                outcome["errors"].append(str(cleanup_exc))
        if published:
            outcome["errors"].append("archive already published at %s" % archive_path)
        if (not outcome["pg_ok"]) or (not outcome["services_ok"]) or evidence_missing or outcome["errors"]:
            failure = BackupError(
                "BACKUP_RECOVERY_INCOMPLETE",
                "recovery did not finish (%s)%s%s" % (
                    exc,
                    "" if not published else "; archive remains at %s" % archive_path,
                    "".join("; %s" % item for item in outcome["errors"]),
                ),
            )
            failure.recovery_errors = outcome["errors"]
            raise failure from exc
        raise
    finally:
        release_install_lock(install_fd)
        if operational is not None:
            operational.release()


def preview_backup_destination(options, drivers=None):
    """Read-only destination checks. This does not replace canonical_preflight."""
    archive = options.get("archive")
    checks = []
    destination = Path(archive) if archive else None
    parent = destination.parent if destination else None
    checks.append({"check": "destination_given", "ok": destination is not None})
    if destination is not None:
        checks.append({"check": "destination_absent", "ok": not destination.exists() and not destination.is_symlink()})
        resolved_parent = parent.resolve() if parent.exists() or parent.is_symlink() else parent
        checks.append({"check": "parent_is_directory", "ok": resolved_parent.is_dir()})
        checks.append({"check": "parent_writable", "ok": os.access(str(resolved_parent), os.W_OK)})
    drivers = drivers or {}
    checks.append({"check": "drivers_wired", "ok": bool(drivers.get("pg"))})
    authority_root = drivers.get("authority_root")
    checks.append({
        "check": "fence_state_absent",
        "ok": bool(authority_root) and not fence_state_path(authority_root).exists(),
    })
    checks.append({
        "check": "lock_state_absent",
        "ok": bool(authority_root) and not lock_state_path(authority_root).exists(),
    })
    if drivers.get("export_phase") is None:
        missing = []
        try:
            external_pg = pg_source_is_external(
                drivers.get("docker"), drivers.get("project") or "mega2", drivers.get("pgdata"),
                drivers.get("external_pg_dsn"),
            )
        except BackupError as exc:
            external_pg = False
            checks.append({"check": "pg_source", "ok": False, "code": exc.code})
        wanted = ("redis_dir",) if external_pg else ("pgdata", "redis_dir")
        for key in wanted + (() if drivers.get("external_s3") else ("rustfs_dir",)):
            value = drivers.get(key)
            if not value or not Path(value).is_dir():
                missing.append(key)
        checks.append({"check": "export_sources", "ok": not missing, "missing": missing})
    canonical = None
    canonical_error = None
    if drivers.get("pg") is not None and authority_root:
        roles = list(drivers.get("managed_roles") or ())
        manifest = default_manifest_path(authority_root, drivers.get("manifest_path"))
        if not roles:
            checks.append({"check": "managed_roles", "ok": False})
        else:
            try:
                canonical = backup_pg_preflight(
                    drivers["pg"],
                    drivers.get("managed_dbs") or (),
                    roles,
                    drivers.get("maintenance_db"),
                    manifest,
                    authority_root,
                    docker=drivers.get("docker"),
                    project=drivers.get("project"),
                    environ=drivers.get("environ"),
                )
            except BackupError as exc:
                canonical_error = {"code": exc.code, "message": exc.message}
                checks.append({"check": "canonical_preflight", "ok": False, "code": exc.code})
    ok = all(item["ok"] for item in checks if item["check"] != "destination_given")
    if canonical is not None and not canonical.get("ok"):
        ok = False
    return {
        "archive": archive,
        "checks": checks,
        "canonical": canonical,
        "canonical_error": canonical_error,
        "ok": ok,
        "committed": False,
    }


def parse_cli_args(argv):
    """Parse the open `backup` command line; retired flags are rejected."""
    options = {
        "verify": False,
        "dry_run": False,
        "archive": None,
        "rejected": [],
    }
    pending = list(argv)
    while pending:
        token = pending.pop(0)
        if token in DEPRECATED_BACKUP_FLAGS:
            options["rejected"].append(token)
            continue
        if token == "--dry-run":
            options["dry_run"] = True
            continue
        if token == "--trial-restore" and options["verify"]:
            options["trial_restore"] = True
            continue
        if token == "--target-server-address" and options["verify"]:
            if not pending or pending[0].startswith("-"):
                raise BackupError("MISSING_VALUE", "--target-server-address needs a value")
            options["target_server_address"] = pending.pop(0)
            continue
        if token == "--target-server-address":
            raise BackupError(
                "UNKNOWN_ARGUMENT", "--target-server-address is not supported by the backup route"
            )
        if token == "verify" and not options["verify"] and options["archive"] is None:
            options["verify"] = True
            continue
        if token.startswith("-"):
            raise BackupError("UNKNOWN_ARGUMENT", "unknown backup argument %r" % token)
        if options["archive"] is not None:
            raise BackupError("UNRESOLVED_ARGUMENT", "unexpected argument %r" % token)
        options["archive"] = token
    return options


def backup_command(options, out=None, err=None, drivers=None):
    """`backup <destination>`: dry-run preflight or the wired export."""
    out = out or sys.stdout
    if options["dry_run"]:
        payload = {"stage": DRY_RUN_MARKER, "archive": options["archive"], "committed": False}
        payload["preflight"] = preview_backup_destination(options, drivers)
        print(DRY_RUN_MARKER, file=out)
        print(json.dumps(payload, sort_keys=True, default=str), file=out)
        if options.get("archive") and not payload["preflight"]["ok"]:
            return 2
        return 0
    if drivers is None:
        drivers = site_drivers()
    if not drivers or not drivers.get("pg"):
        raise BackupError("BACKUP_DRIVERS_REQUIRED", "no docker/postgres drivers wired")
    if not options["archive"]:
        raise BackupError("BACKUP_DESTINATION_REQUIRED", "backup needs a destination archive path")
    drivers = complete_site_drivers(drivers)
    missing = [key for key in ("docker", "authority_root", "fence_state", "tx_id", "bind_root", "mega2_root", "managed_dbs", "apply_order", "connect") if not drivers.get(key) and drivers.get(key) != []]
    if missing:
        raise BackupError("BACKUP_SITE_STATE_INCOMPLETE", "site drivers lack %s" % ",".join(missing))
    require_managed_roles(drivers.get("managed_roles"))
    call = {key: drivers[key] for key in RUN_BACKUP_KEYS if key in drivers}
    call["archive_path"] = options["archive"]
    result = run_backup(**call)
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


def _split_keyword_dsn(text):
    tokens = []
    buf = []
    quote = None
    index = 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            buf.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            buf.append(char)
            index += 1
            continue
        if char.isspace():
            if buf:
                tokens.append("".join(buf))
                buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    if buf:
        tokens.append("".join(buf))
    return tokens


def dsn_for_database(dsn, database):
    """Return `dsn` attached to `database`, for URI and keyword forms."""
    if not database:
        return dsn
    text = str(dsn)
    if "://" in text:
        parts = urllib.parse.urlsplit(text)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, "/" + database, parts.query, parts.fragment))
    parts = []
    replaced = False
    for token in _split_keyword_dsn(text):
        if token.startswith("dbname="):
            parts.append("dbname=" + database)
            replaced = True
        else:
            parts.append(token)
    if not replaced:
        parts.append("dbname=" + database)
    return " ".join(parts)


def _inspect_is_absence(err):
    text = (err or "").lower()
    return ("no such object" in text) or ("no such container" in text)


def _parse_inspect_payload(out, label):
    try:
        payload = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise BackupError("BACKUP_INSPECT_FAILED", "inspect of %s returned invalid JSON" % label) from exc
    raw = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(raw, dict):
        raise BackupError("BACKUP_INSPECT_FAILED", "inspect of %s returned no container" % label)
    return raw


def _compose_project_label(raw):
    labels = ((raw.get("Config") or {}).get("Labels") or {})
    return labels.get("com.docker.compose.project")


def resolve_site_container(docker, service, project):
    """Resolve one service by Compose labels, refusing a foreign bare name."""
    named = None
    foreign = False
    rc, out, err = docker.run(["inspect", service])
    if rc == 0:
        named = _parse_inspect_payload(out, service)
        labeled_project = _compose_project_label(named)
        if labeled_project and labeled_project != project:
            named = None
            foreign = True
    elif not _inspect_is_absence(err):
        raise BackupError("BACKUP_INSPECT_FAILED", "docker inspect failed for %s: %s" % (service, (err or "").strip()))
    rc, out, err = docker.run([
        "ps", "-aq",
        "--filter", "label=com.docker.compose.project=%s" % project,
        "--filter", "label=com.docker.compose.service=%s" % service,
    ])
    if rc != 0:
        raise BackupError("BACKUP_INSPECT_FAILED", "docker ps failed for %s: %s" % (service, (err or "").strip()))
    ids = [line.strip() for line in (out or "").splitlines() if line.strip()]
    labeled = None
    if len(ids) > 1:
        raise BackupError("BACKUP_INSPECT_AMBIGUOUS", "compose labels matched multiple containers for %s" % service)
    if len(ids) == 1:
        irc, iout, ierr = docker.run(["inspect", ids[0]])
        if irc != 0:
            if not _inspect_is_absence(ierr):
                raise BackupError("BACKUP_INSPECT_FAILED", "docker inspect failed for %s: %s" % (ids[0], (ierr or "").strip()))
        else:
            labeled = _parse_inspect_payload(iout, ids[0])
    if labeled is not None and named is not None and labeled.get("Id") != named.get("Id"):
        raise BackupError("BACKUP_INSPECT_AMBIGUOUS", "bare name %s disagrees with the compose labels" % service)
    if labeled is not None:
        return labeled
    if named is not None:
        return named
    if foreign:
        raise BackupError("BACKUP_CONTAINER_FOREIGN", "container %s belongs to another compose project" % service)
    return None


DEFAULT_BACKUP_SERVICES = ("mega2", "rustfs")


def managed_backup_services(docker, project, requested=None):
    """The complete controlled set: requested services plus every live project member.

    `postgres` is left out because the exporter fences the built-in server
    itself. An explicit list that misses a live member is refused, since that
    member would keep writing behind the barrier.
    """
    try:
        rc, out, err = docker.run(["ps", "-aq", "--filter", "label=com.docker.compose.project=%s" % project])
    except OSError as exc:
        raise BackupError("DAEMON_UNREACHABLE", "docker cannot be started: %s" % exc) from exc
    if rc != 0:
        raise BackupError("BACKUP_INSPECT_FAILED", "docker ps failed for %s: %s" % (project, (err or "").strip()))
    live = set()
    for cid in (out or "").split():
        raw = inspect_container(docker, cid)
        labels = (raw.get("Config") or {}).get("Labels") or {}
        if str(labels.get("com.docker.compose.oneoff", "")).lower() == "true":
            if (raw.get("State") or {}).get("Running") is not False:
                raise BackupError("BACKUP_BARRIER_INCOMPLETE", "a one-off container of %s is running: %s" % (project, cid))
            continue
        service = compose_service_name(raw)
        if service != "postgres":
            live.add(service)
    if requested is None:
        return sorted(live | set(DEFAULT_BACKUP_SERVICES))
    omitted = sorted(live - set(requested))
    if omitted:
        raise BackupError(
            "BACKUP_BARRIER_INCOMPLETE", "the managed service list omits live %s" % ",".join(omitted),
        )
    return list(requested)


COMPOSE_CONFIG_HASH_LABEL = "com.docker.compose.config-hash"


def _live_recovery_metadata(raw, project, tx_id):
    """Recovery metadata of a live container, none of which Docker reports itself.

    The compose digest is the config hash Compose stamped on the container;
    without one it is the digest of the recorded runtime configuration.
    """
    digest = _label_map(raw).get(COMPOSE_CONFIG_HASH_LABEL)
    if not _hex_digest(digest):
        config = _runtime_config(raw, _container_name(raw))
        digest = hashlib.sha256(json.dumps(config, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    return {
        "rollback_tag": rollback_tag_name(project, tx_id, compose_service_name(raw)),
        "rendered_compose_sha256": digest,
    }


def complete_site_drivers(drivers):
    """Fill a missing transaction id and fence from the live containers.

    Dry-run does not call this. A mutating backup inspects each named service
    and refuses when inspection fails for a reason other than confirmed absence.
    """
    filled = dict(drivers or {})
    if not filled.get("tx_id"):
        filled["tx_id"] = "tx-" + os.urandom(8).hex()
    docker = filled.get("docker")
    if docker is None:
        return filled
    project = filled.get("project") or "mega2"
    if filled.get("fence_state"):
        services = _present_services(filled["fence_state"])
        labels = [filled["fence_state"]["services"][name].get("service") or name for name in services]
        managed_backup_services(docker, project, labels)
        return filled
    services = managed_backup_services(docker, project, filled.get("services"))
    containers = []
    absent = []
    for name in services:
        raw = resolve_site_container(docker, name, project)
        if raw is None:
            absent.append(name)
            continue
        containers.append(raw)
    if not containers:
        raise BackupError("BACKUP_SITE_STATE_INCOMPLETE", "no managed container could be inspected")
    expected = [compose_service_name(raw) for raw in containers] + absent
    filled["fence_state"] = fence_state_document(
        filled["tx_id"], containers, internal_pg_lock_state(), expected_services=expected, docker=docker,
        service_metadata={
            compose_service_name(raw): _live_recovery_metadata(raw, project, filled["tx_id"]) for raw in containers
        },
    )
    filled["fence_state"]["absent_services"] = sorted(set(absent))
    filled["fence_state"]["project"] = project
    return filled


class _DsnPg:
    """PostgreSQL adapter bound to one DSN. Queries fail closed without a client."""

    def __init__(self, dsn, database=None):
        self.dsn = dsn
        self.database = database

    def _connect(self):
        try:
            import psycopg
        except ImportError:
            try:
                import psycopg2 as psycopg
            except ImportError as exc:
                raise BackupError("BACKUP_PG_CLIENT_MISSING", "no PostgreSQL client is installed") from exc
        return psycopg.connect(dsn_for_database(self.dsn, self.database))

    def query(self, sql, params=()):
        connection = self._connect()
        try:
            cursor = connection.cursor()
            cursor.execute(sql, params)
            if cursor.description is None:
                return []
            columns = [item[0] for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            connection.close()

    def read(self, database, sql, params=()):
        """Read one database: `pg_class` and `pg_trigger` are per-database catalogs."""
        return _DsnPg(self.dsn, database).query(sql, params)

    def execute(self, sql, params=()):
        connection = self._connect()
        try:
            cursor = connection.cursor()
            cursor.execute(sql, params)
            connection.commit()
            return cursor.rowcount
        finally:
            connection.close()


def _external_s3_from_env():
    """An external bucket is selected by `MEGA_BACKUP_S3_ENDPOINT`."""
    endpoint = os.environ.get("MEGA_BACKUP_S3_ENDPOINT")
    if not endpoint:
        return None
    return {
        "endpoint": endpoint,
        "bucket": os.environ.get("MEGA_BACKUP_S3_BUCKET"),
        "access_key": os.environ.get("MEGA_BACKUP_S3_ACCESS_KEY"),
        "secret_key": os.environ.get("MEGA_BACKUP_S3_SECRET_KEY"),
    }


def site_drivers():
    """Production driver bundle for the public `backup` route.

    `MEGA_BACKUP_PG_DSN` wires a real adapter object. Each managed database is
    opened on that DSN with its own database name. Dry-run does not inspect
    containers. A mutating backup fills a missing fence from `docker inspect`.
    """
    import subprocess

    class DockerCli:
        def run(self, argv, *, timeout=600, input=None, stdin=None, env=None):
            try:
                binary = isinstance(input, (bytes, bytearray)) or hasattr(input, "read")
                kwargs = {"stdin": input} if hasattr(input, "read") else {"input": input if input is not None else stdin}
                proc = subprocess.run(["docker", *argv], capture_output=True, text=not binary, timeout=timeout,
                                      env=None if env is None else {**os.environ, **env}, **kwargs)
                if binary:
                    return proc.returncode, proc.stdout.decode("utf-8"), proc.stderr.decode("utf-8")
            except subprocess.TimeoutExpired as exc:
                raise BackupError("BACKUP_DOCKER_TIMEOUT", "docker %s timed out" % (argv[0] if argv else "run")) from exc
            except OSError as exc:
                raise BackupError("BACKUP_DOCKER_FAILED", "docker %s failed: %s" % (argv[0] if argv else "run", exc)) from exc
            return proc.returncode, proc.stdout, proc.stderr

    dsn = os.environ.get("MEGA_BACKUP_PG_DSN") or ""
    pg = _DsnPg(dsn) if dsn else None

    def connect(database):
        if not dsn:
            raise BackupError("BACKUP_DRIVERS_REQUIRED", "no postgres driver wired")
        return _DsnPg(dsn, database)

    deploy = os.environ.get("MEGA2_DEPLOY_DIR") or str(Path.home() / ".mega2")
    project = os.environ.get("MEGA_BACKUP_PROJECT") or "mega2"
    managed = [item for item in (os.environ.get("MEGA_BACKUP_MANAGED_DBS") or DEFAULT_MANAGED_DBS).split(",") if item]
    roles = [item for item in (os.environ.get("MEGA_BACKUP_MANAGED_ROLES") or "").split(",") if item]
    authority = str(Path(deploy) / "secrets" / project)
    manifest = os.environ.get("MEGA_BACKUP_MANIFEST") or None
    if manifest is None:
        manifest = default_manifest_path(authority)
    bundle = {
        "docker": DockerCli(),
        "check_live_volume": True,
        "live_services": None,
        "images": _site_trial_images(),
        "trial_database_url": os.environ.get("MEGA_BACKUP_TRIAL_DSN") or None,
        "trial_image": os.environ.get("MEGA_BACKUP_TRIAL_IMAGE") or None,
        "pg": pg,
        "connect": connect if dsn else None,
        "external_pg_dsn": dsn or None,
        "authority_root": authority,
        "bind_root": os.environ.get("MEGA_BACKUP_BIND_ROOT") or None,
        "mega2_root": os.environ.get("MEGA_BACKUP_MEGA2_ROOT") or None,
        "managed_dbs": managed,
        "managed_roles": roles,
        "apply_order": list(managed),
        "maintenance_db": os.environ.get("MEGA_BACKUP_MAINTENANCE_DB") or None,
        "manifest_path": manifest,
        "tx_id": os.environ.get("MEGA_BACKUP_TX") or None,
        "fence_state": None,
        "services": _split_env_list("MEGA_BACKUP_SERVICES") or None,
        "external_s3": _external_s3_from_env(),
        "project": project,
        "pgdata": os.environ.get("MEGA_BACKUP_PGDATA") or os.environ.get("MEGA2_POSTGRES_DIR") or None,
        "redis_dir": os.environ.get("MEGA_BACKUP_REDIS_DIR") or os.environ.get("MEGA2_REDIS_DIR") or None,
        "rustfs_dir": os.environ.get("MEGA_BACKUP_RUSTFS_DIR") or os.environ.get("MEGA2_RUSTFS_DIR") or None,
        "pg_image": os.environ.get("MEGA_BACKUP_PG_IMAGE") or None,
        "pg_role": os.environ.get("MEGA_BACKUP_PG_ROLE") or None,
        "anchor_image": os.environ.get("MEGA_BACKUP_ANCHOR_IMAGE") or None,
        "environ": dict(os.environ),
    }
    return bundle


def _verify_dispatch(options, out, err, drivers):
    return verify_command(dict(options, drivers=drivers), out=out, err=err)


DEFAULT_DISPATCH = {"backup": backup_command, "backup verify": _verify_dispatch}


def cli(argv, *, out=None, err=None, drivers=None, dispatch=None):
    """`deploy-local.sh backup ...` entry; returns the process exit code."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        options = parse_cli_args(argv)
        if options["rejected"]:
            raise BackupError("DEPRECATED_FLAG_REJECTED", "the %s flag was retired" % options["rejected"][0])
        entry = "backup verify" if options["verify"] else "backup"
        refusal = gate_refusal_code(entry)
        if refusal:
            raise BackupError(refusal, "%s is not open in this snapshot" % entry)
        handlers = DEFAULT_DISPATCH if dispatch is None else dispatch
        handler = handlers.get(entry)
        if handler is None:
            raise BackupError("BACKUP_ENTRY_UNWIRED", "%s has no handler" % entry)
        return int(handler(options, out, err, drivers) or 0)
    except BackupError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    except Exception as exc:
        failure = BackupError("BACKUP_FAILED", str(exc) or exc.__class__.__name__)
        print(json.dumps(failure.as_dict()), file=err)
        return 2



STREAM_VERIFY_CHUNK = 64 * 1024


ARCHIVE_ANCHOR_SCHEMA = "mega2.backup-archive-anchor.v1"


ARCHIVE_INDEX_LIMIT = 8 * 1024 * 1024


ARCHIVE_ANCHOR_LIMIT = 64 * 1024


IDENTITY_MEMBER_LIMIT = 1024 * 1024


VAULT_MARKER_MEMBER = "vault/trial-marker"


VAULT_MARKER_LIMIT = 4096


LIVE_DATA_VOLUME = "mega2_mega2-data"


TRIAL_RUN_LABEL = "mega2.trial-run"


JSON_OBJECT_COST = 48


JSON_NESTING_LIMIT = 64


TAR_EXTENSION_LIMIT = 64 * 1024


ARCHIVE_INTEGRITY_UNKNOWN = "ARCHIVE_INTEGRITY_UNKNOWN"


def _fsync_file(path):
    handle = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def normalized_rss_bytes(raw):
    """Convert `ru_maxrss` to bytes on every supported platform."""
    value = int(raw)
    if sys.platform == "darwin":
        return value
    return value * 1024


def _owned_pair_token(archive_name, name, suffix):
    prefix = ".%s." % archive_name
    if not name.startswith(prefix) or not name.endswith(suffix):
        return False
    token = name[len(prefix):-len(suffix)]
    return len(token) == 16 and all(char in "0123456789abcdef" for char in token)


def _pair_recovery_paths(path):
    parent = path.parent
    saved_archives = []
    saved_anchors = []
    if parent.is_dir():
        for child in parent.iterdir():
            name = child.name
            if child.is_symlink() or not child.is_file():
                continue
            if _owned_pair_token(path.name, name, ".prev-anchor"):
                saved_anchors.append(child)
            elif _owned_pair_token(path.name, name, ".prev"):
                saved_archives.append(child)
    return saved_archives, saved_anchors


def _restore_published_pair(path, anchor_path, saved_archive, saved_anchor, had_archive, had_anchor):
    """Restore the previous public pair from on-disk names, not in-memory flags."""
    if saved_archive.exists() and not saved_archive.is_symlink():
        if path.exists() and not path.is_symlink():
            path.unlink()
        os.replace(saved_archive, path)
    elif not had_archive and path.exists() and not path.is_symlink():
        path.unlink()
    if saved_anchor.exists() and not saved_anchor.is_symlink():
        if anchor_path.exists() and not anchor_path.is_symlink():
            anchor_path.unlink()
        os.replace(saved_anchor, anchor_path)
    elif not had_anchor and anchor_path.exists() and not anchor_path.is_symlink():
        anchor_path.unlink()


def _recover_interrupted_publication(path, anchor_path):
    """Restore or finish a pair after an abrupt exit, using on-disk names."""
    saved_archives, saved_anchors = _pair_recovery_paths(path)
    parent = path.parent
    if parent.is_dir():
        for child in list(parent.iterdir()):
            name = child.name
            if child.is_symlink() or not child.is_file():
                continue
            if _owned_pair_token(path.name, name, ".partial") or _owned_pair_token(path.name, name, ".anchor"):
                child.unlink()
    if not saved_archives and not saved_anchors:
        return
    public_ok = path.is_file() and not path.is_symlink() and anchor_path.is_file() and not anchor_path.is_symlink()
    if public_ok:
        try:
            verify_archive(path)
        except BackupError:
            public_ok = False
        except Exception:
            public_ok = False
    if public_ok:
        for leftover in saved_archives + saved_anchors:
            if leftover.exists() and not leftover.is_symlink():
                leftover.unlink()
        _fsync_dir(parent)
        return
    if saved_archives:
        saved = saved_archives[0]
        if path.exists() and not path.is_symlink():
            path.unlink()
        os.replace(saved, path)
    if saved_anchors:
        saved = saved_anchors[0]
        if anchor_path.exists() and not anchor_path.is_symlink():
            anchor_path.unlink()
        os.replace(saved, anchor_path)
    for leftover in saved_archives[1:] + saved_anchors[1:]:
        if leftover.exists() and not leftover.is_symlink():
            leftover.unlink()
    _fsync_dir(parent)


def _publish_archive_pair(path, anchor_path, members, records, index, payload):
    parent = path.parent
    _recover_interrupted_publication(path, anchor_path)
    nonce = secrets.token_hex(8)
    stage_archive = parent / (".%s.%s.partial" % (path.name, nonce))
    stage_anchor = parent / (".%s.%s.anchor" % (path.name, nonce))
    saved_archive = parent / (".%s.%s.prev" % (path.name, nonce))
    saved_anchor = parent / (".%s.%s.prev-anchor" % (path.name, nonce))
    had_archive = path.exists()
    had_anchor = anchor_path.exists()
    committed = False
    digest = None
    index_digest = None
    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                previous[signum] = signal.signal(signum, signal.SIG_IGN)
            except (ValueError, OSError):
                continue
        fd = os.open(str(stage_archive), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, ARCHIVE_MODE)
        os.close(fd)
        with tarfile.open(stage_archive, "w:gz") as archive:
            header = tarfile.TarInfo("manifest.json")
            header.size = len(payload)
            header.mode = ARCHIVE_MODE
            header.mtime = 0
            archive.addfile(header, io.BytesIO(payload))
            for spec, record in zip(members, records):
                info = tarfile.TarInfo(record["name"])
                info.size = record["size"]
                info.mode = record["mode"]
                info.mtime = 0
                if spec.get("path"):
                    with open(spec["path"], "rb") as handle:
                        archive.addfile(info, handle)
                else:
                    body = spec.get("data")
                    raw = body.encode("utf-8") if isinstance(body, str) else (body or b"")
                    archive.addfile(info, io.BytesIO(raw))
        os.chmod(stage_archive, ARCHIVE_MODE)
        _fsync_file(stage_archive)
        digest, staged_size, _ = file_sha256_size(stage_archive)
        index_digest = hashlib.sha256(payload).hexdigest()
        anchor = {
            "schema": ARCHIVE_ANCHOR_SCHEMA,
            "archive_sha256": digest,
            "index_sha256": index_digest,
        }
        anchor_bytes = (json.dumps(anchor, indent=2, sort_keys=True) + "\n").encode("utf-8")
        handle = os.open(str(stage_anchor), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, ARCHIVE_MODE)
        try:
            _write_all(handle, anchor_bytes)
            os.fsync(handle)
        finally:
            os.close(handle)
        os.chmod(stage_anchor, ARCHIVE_MODE)
        if path.exists():
            os.replace(path, saved_archive)
        os.replace(stage_archive, path)
        if anchor_path.exists():
            os.replace(anchor_path, saved_anchor)
        os.replace(stage_anchor, anchor_path)
        _fsync_dir(parent)
        committed = True
    except BaseException:
        if not committed:
            _restore_published_pair(path, anchor_path, saved_archive, saved_anchor, had_archive, had_anchor)
            _fsync_dir(parent)
        raise
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError):
                continue
        if committed:
            for saved in (saved_archive, saved_anchor):
                if saved.exists() and not saved.is_symlink():
                    saved.unlink()
            _fsync_dir(parent)
        for leftover in (stage_archive, stage_anchor):
            if leftover.exists() and not leftover.is_symlink():
                leftover.unlink()
    return {
        "path": str(path),
        "sha256": digest,
        "size": staged_size,
        "mode": ARCHIVE_MODE,
        "members": records,
        "index": index,
        "anchor": str(anchor_path),
        "index_sha256": index_digest,
    }


def validate_pg_dump_payload(payload, database):
    """A managed export must be a real dump, not a database-name placeholder."""
    if not payload:
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "managed export for %s is empty" % database)
    if payload.lstrip().startswith(b"{") and b"managed-export" in payload:
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "managed export for %s is a placeholder" % database)
    header = payload[:4096]
    if not (payload.startswith(b"PGDMP") or any(marker in header for marker in PG_DUMP_HEADER_MARKERS)):
        raise BackupError("BACKUP_OUTPUT_INCOMPLETE", "managed export for %s is not a PostgreSQL dump" % database)
    return hashlib.sha256(payload).hexdigest()


def preflight_archive_index_budget(bind_root, mega2_root, managed_dbs, *, redis_dir=None, rustfs_dir=None):
    """Refuse an export whose compact index cannot be verified, before any stop."""
    names = ["manifest.json"]
    bind = Path(bind_root)
    if bind.is_dir():
        for path in bind.rglob("*"):
            if path.is_file() and not path.is_symlink():
                names.append("bind/%s" % path.relative_to(bind).as_posix())
    runtime = Path(mega2_root)
    if (runtime / "config.toml").is_file():
        names.append("runtime/config.toml")
    if runtime.is_dir():
        for path in runtime.rglob("*"):
            if path.is_file() and not path.is_symlink():
                names.append("runtime/var-lib-mega2/%s" % path.relative_to(runtime).as_posix())
    for database in managed_dbs or ():
        names.append(managed_export_name(database))
    if redis_dir is not None and Path(redis_dir).is_dir():
        for path in Path(redis_dir).rglob("*"):
            if path.is_file() and not path.is_symlink():
                names.append("redis/%s" % path.relative_to(redis_dir).as_posix())
    if rustfs_dir is not None and Path(rustfs_dir).is_dir():
        for path in Path(rustfs_dir).rglob("*"):
            if path.is_file() and not path.is_symlink():
                names.append("rustfs/%s" % path.relative_to(rustfs_dir).as_posix())
    names.extend([PG_IDENTITY_FILE, VAULT_MARKER_MEMBER])
    records = [{
        "name": name,
        "size": 10 ** 18,
        "sha256": "0" * 64,
        "mode": ARCHIVE_MODE,
        "classification": "payload",
    } for name in names if name != "manifest.json"]
    index = {
        "schema": ARCHIVE_SCHEMA,
        "bundle_kind": BUNDLE_KIND_BACKUP,
        "created_at": "2026-01-01T00:00:00Z",
        "members": records,
        "extra": {},
    }
    payload = (json.dumps(index, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    refuse_unusable_archive_index(payload)
    return len(payload)


def live_pg_export(docker, container_id, out_dir, databases, user="postgres", captured=None):
    """Dump a running built-in server without copying its live PGDATA."""
    ensure_private_dir(out_dir)
    dumps = []
    for database in databases:
        ident_rc, ident_out, ident_err = docker.run([
            "exec", container_id, "psql", "-U", user, "-d", database, "-tAc", "SELECT current_database()",
        ])
        if ident_rc != 0 or (ident_out or "").strip() != database:
            raise BackupError(
                "PG_EXPORT_FAILED",
                "live postgres identity mismatch for %s: %s" % (database, (ident_err or ident_out or "").strip()),
            )
        if captured:
            cluster_rc, cluster_out, cluster_err = docker.run([
                "exec", container_id, "psql", "-U", user, "-d", database,
                "-tAc", "SELECT system_identifier::text FROM pg_control_system()",
            ])
            oid_rc, oid_out, oid_err = docker.run([
                "exec", container_id, "psql", "-U", user, "-d", database,
                "-tAc", "SELECT oid FROM pg_database WHERE datname = current_database()",
            ])
            entry = ((captured.get("databases") or {}).get(database) or {})
            expected_cluster = str(captured.get("system_identifier") or entry.get("system_identifier") or "")
            expected_oid = str(entry.get("database_oid") or entry.get("oid") or "")
            if (
                cluster_rc != 0 or oid_rc != 0
                or (cluster_out or "").strip() != expected_cluster
                or (oid_out or "").strip() != expected_oid
            ):
                raise BackupError(
                    "PG_EXPORT_IDENTITY_MISMATCH",
                    "live postgres for %s is not the frozen source cluster: %s"
                    % (database, (cluster_err or oid_err or cluster_out or oid_out or "").strip()),
                )
        dump_rc, dump_out, dump_err = docker.run([
            "exec", container_id, "pg_dump", "-U", user, "-d", database,
        ])
        dump = Path(out_dir) / ("%s.sql" % database)
        if dump_rc != 0 or not (dump_out or ""):
            raise BackupError("PG_EXPORT_FAILED", "live pg_dump failed for %s: %s" % (database, (dump_err or "").strip()))
        dump.write_text(dump_out, encoding="utf-8")
        os.chmod(dump, ARCHIVE_MODE)
        dumps.append({"database": database, "dump": str(dump)})
    return {"databases": list(databases), "dumps": dumps, "network": "live", "name": container_id}


# DL46_VERIFY_BEGIN
def refuse_unusable_archive_index(raw):
    """Shared writer/verifier acceptance for the compact archive index."""
    if len(raw) > ARCHIVE_INDEX_LIMIT:
        raise BackupError(
            "ARCHIVE_INDEX_TOO_LARGE",
            "archive index is %d bytes; the verifier refuses more than %d" % (len(raw), ARCHIVE_INDEX_LIMIT),
        )
    return _refuse_if_metadata_expands(raw, "manifest.json")


def _utf8_profile(raw):
    """Return `(chars, width, structural)` without allocating a decoded string."""
    chars = 0
    structural = 0
    max_cp = 0
    index = 0
    size = len(raw)
    in_string = False
    escape = False
    while index < size:
        byte = raw[index]
        if in_string:
            if escape:
                escape = False
            elif byte == 0x5C:
                escape = True
            elif byte == 0x22:
                in_string = False
            if byte < 0x80:
                max_cp = max(max_cp, byte)
                index += 1
                chars += 1
                continue
        if byte == 0x22:
            in_string = not in_string
        elif not in_string and byte in (0x7B, 0x5B, 0x2C):
            structural += 1
        if byte < 0x80:
            max_cp = max(max_cp, byte)
            index += 1
            chars += 1
            continue
        if 0xC0 <= byte <= 0xDF and index + 1 < size and 0x80 <= raw[index + 1] <= 0xBF:
            codepoint = ((byte & 0x1F) << 6) | (raw[index + 1] & 0x3F)
            width = 2
        elif (
            0xE0 <= byte <= 0xEF
            and index + 2 < size
            and 0x80 <= raw[index + 1] <= 0xBF
            and 0x80 <= raw[index + 2] <= 0xBF
        ):
            codepoint = ((byte & 0x0F) << 12) | ((raw[index + 1] & 0x3F) << 6) | (raw[index + 2] & 0x3F)
            width = 3
        elif (
            0xF0 <= byte <= 0xF7
            and index + 3 < size
            and 0x80 <= raw[index + 1] <= 0xBF
            and 0x80 <= raw[index + 2] <= 0xBF
            and 0x80 <= raw[index + 3] <= 0xBF
        ):
            codepoint = (
                ((byte & 0x07) << 18)
                | ((raw[index + 1] & 0x3F) << 12)
                | ((raw[index + 2] & 0x3F) << 6)
                | (raw[index + 3] & 0x3F)
            )
            width = 4
        else:
            return None
        if codepoint < 0x80 or (width == 2 and codepoint < 0x80):
            return None
        max_cp = max(max_cp, codepoint)
        index += width
        chars += 1
    if max_cp > 0xFFFF:
        unit = 4
    elif max_cp > 0xFF:
        unit = 2
    else:
        unit = 1
    return chars, unit, structural


def _json_budget(raw):
    """Bytes of raw + decoded UCS string + parsed tree if all were alive at once."""
    profile = _utf8_profile(raw)
    if profile is None:
        return None
    chars, unit, structural = profile
    decoded = chars * unit
    tree = decoded + structural * JSON_OBJECT_COST
    simultaneous = len(raw) + decoded + tree
    phased = max(len(raw) + decoded, decoded + tree)
    return simultaneous, phased


def _refuse_if_metadata_expands(raw, label):
    budget = _json_budget(raw)
    if budget is None:
        raise BackupError("ARCHIVE_METADATA_EXPANSION", "%s is not valid utf-8" % label)
    simultaneous, phased = budget
    estimate = max(simultaneous, phased)
    if estimate >= STREAM_MEMORY_LIMIT or len(raw) >= STREAM_MEMORY_LIMIT:
        raise BackupError(
            "ARCHIVE_METADATA_EXPANSION",
            "%s would expand to %d bytes, which is not strictly below %d"
            % (label, estimate, STREAM_MEMORY_LIMIT),
        )
    return estimate


def _refuse_deep_json(raw, label, code):
    depth = 0
    in_string = False
    escape = False
    for byte in raw:
        if in_string:
            if escape:
                escape = False
            elif byte == 0x5C:
                escape = True
            elif byte == 0x22:
                in_string = False
            continue
        if byte == 0x22:
            in_string = True
        elif byte in (0x7B, 0x5B):
            depth += 1
            if depth > JSON_NESTING_LIMIT:
                raise BackupError(code, "%s exceeds the JSON nesting limit" % label)
        elif byte in (0x7D, 0x5D):
            depth -= 1
            if depth < 0:
                raise BackupError(code, "%s has unbalanced JSON nesting" % label)


class _NeedMore(Exception):
    pass


def restore_member_collision_key(name):
    """NFC + casefold key shared by backup write, verify and restore admission."""
    import unicodedata
    return unicodedata.normalize("NFC", str(name)).casefold()


def assert_restore_member_names_unique(names, *, code, detail):
    """Refuse two names that restore would treat as the same path."""
    seen = {}
    for name in names:
        key = restore_member_collision_key(name)
        if key in seen:
            raise BackupError(code, detail % (name, seen[key]))
        # Keep only one string for names already in canonical form.
        seen[name if key == name else key] = name
    return seen


class _DeclaredMembers:
    """Sorted compact index so a large archive does not keep a name dict."""

    def __init__(self):
        self._names = []
        self._sizes = []
        self._modes = []
        self._digests = bytearray()
        self._verified = bytearray()
        self._frozen = False

    def add(self, name, size, mode, digest):
        if self._frozen:
            raise BackupError("ARCHIVE_INDEX_SCHEMA", "archive index is already frozen")
        self._names.append(name)
        self._sizes.append(size)
        # Consecutive files usually have the same mode. Share the immutable
        # integer without narrowing the range accepted by the index parser.
        self._modes.append(self._modes[-1] if self._modes and self._modes[-1] == mode else mode)
        self._digests.extend(digest)

    def freeze(self):
        if self._frozen:
            return
        count = len(self._names)
        order = sorted(range(count), key=self._names.__getitem__)
        previous = None
        for idx in order:
            name = self._names[idx]
            if previous is not None and name == previous:
                raise BackupError("ARCHIVE_INDEX_SCHEMA", "archive index repeats member %s" % name)
            previous = name
        # order[dest] is the original source slot. Pull each cycle into
        # place and mark it complete in order itself, avoiding an inverse
        # permutation and a second set of Python integers.
        for start in range(count):
            if order[start] == start:
                continue
            saved_name = self._names[start]
            saved_size = self._sizes[start]
            saved_mode = self._modes[start]
            saved_digest = self._digests[start * 32:start * 32 + 32]
            dest = start
            while order[dest] != start:
                src = order[dest]
                self._names[dest] = self._names[src]
                self._sizes[dest] = self._sizes[src]
                self._modes[dest] = self._modes[src]
                self._digests[dest * 32:dest * 32 + 32] = self._digests[src * 32:src * 32 + 32]
                order[dest] = dest
                dest = src
            self._names[dest] = saved_name
            self._sizes[dest] = saved_size
            self._modes[dest] = saved_mode
            self._digests[dest * 32:dest * 32 + 32] = saved_digest
            order[dest] = dest
        del order
        # Do not overlap the collision map with the sort workspace.
        assert_restore_member_names_unique(self._names, code="ARCHIVE_MEMBER_UNSAFE", detail="%s collides with %s")
        self._verified = bytearray(count)
        self._frozen = True

    def lookup(self, name):
        if not self._frozen:
            self.freeze()
        idx = bisect.bisect_left(self._names, name)
        if idx >= len(self._names) or self._names[idx] != name:
            return None
        return idx

    def check(self, idx, size, mode, digest):
        if self._verified[idx]:
            raise BackupError("ARCHIVE_MEMBER_MISMATCH", "duplicate member %s" % self._names[idx])
        if self._sizes[idx] != size or self._modes[idx] != mode:
            raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s does not match the index header" % self._names[idx])
        start = idx * 32
        if bytes(self._digests[start:start + 32]) != digest:
            raise BackupError("ARCHIVE_TAMPERED", "member %s does not match its recorded digest" % self._names[idx])
        self._verified[idx] = 1

    def missing_name(self):
        if not self._frozen:
            self.freeze()
        for idx, flag in enumerate(self._verified):
            if not flag:
                return self._names[idx]
        return None

    def row(self, idx):
        start = idx * 32
        return {
            "name": self._names[idx],
            "size": self._sizes[idx],
            "sha256": bytes(self._digests[start:start + 32]).hex(),
            "mode": self._modes[idx],
        }


class _MemberRecords:
    """Tar-order view over the frozen declared index."""

    def __init__(self, declared=None, order=None):
        self._declared = declared if declared is not None else _DeclaredMembers()
        from array import array
        # The bounded manifest cannot contain 2**32 entries.
        self._order = array("I", order or ())

    def append_slot(self, slot):
        self._order.append(slot)

    def __len__(self):
        return len(self._order)

    def _row(self, index):
        return self._declared.row(self._order[index])

    def __iter__(self):
        for index in range(len(self._order)):
            yield self._row(index)

    def __getitem__(self, key):
        if isinstance(key, slice):
            return [self._row(index) for index in range(*key.indices(len(self._order)))]
        if key < 0:
            key += len(self._order)
        return self._row(key)


class _Utf8Guard:
    def __init__(self):
        self.chars = 0
        self.structural = 0
        self.max_cp = 0
        self.in_string = False
        self.escape = False
        self.depth = 0
        self.pending = bytearray()
        self.invalid = False
        self.bytes = 0

    def feed(self, block):
        self.bytes += len(block)
        data = bytes(self.pending) + block
        self.pending = bytearray()
        index = 0
        size = len(data)
        while index < size:
            byte = data[index]
            if self.in_string:
                if self.escape:
                    self.escape = False
                elif byte == 0x5C:
                    self.escape = True
                elif byte == 0x22:
                    self.in_string = False
            elif byte == 0x22:
                self.in_string = True
            elif byte in (0x7B, 0x5B):
                self.structural += 1
                self.depth += 1
                if self.depth > JSON_NESTING_LIMIT:
                    raise BackupError("ARCHIVE_CORRUPT", "manifest.json exceeds the JSON nesting limit")
            elif byte in (0x7D, 0x5D):
                self.depth -= 1
                if self.depth < 0:
                    raise BackupError("ARCHIVE_CORRUPT", "manifest.json has unbalanced JSON nesting")
            elif byte == 0x2C and not self.in_string:
                self.structural += 1
            if byte < 0x80:
                self.max_cp = max(self.max_cp, byte)
                self.chars += 1
                index += 1
                continue
            need = 2 if 0xC0 <= byte <= 0xDF else 3 if 0xE0 <= byte <= 0xEF else 4 if 0xF0 <= byte <= 0xF7 else 0
            if need == 0:
                self.invalid = True
                return
            if index + need > size:
                self.pending = bytearray(data[index:])
                return
            chunk = data[index:index + need]
            try:
                codepoint = chunk.decode("utf-8")
            except UnicodeDecodeError:
                self.invalid = True
                return
            self.max_cp = max(self.max_cp, ord(codepoint))
            self.chars += 1
            index += need

    def finish(self, label):
        if self.pending or self.invalid or self.in_string or self.depth != 0:
            raise BackupError("ARCHIVE_METADATA_EXPANSION", "%s is not valid utf-8" % label)
        if self.max_cp > 0xFFFF:
            unit = 4
        elif self.max_cp > 0xFF:
            unit = 2
        else:
            unit = 1
        decoded = self.chars * unit
        tree = decoded + self.structural * JSON_OBJECT_COST
        simultaneous = self.bytes + decoded + tree
        phased = max(self.bytes + decoded, decoded + tree)
        estimate = max(simultaneous, phased)
        if estimate >= STREAM_MEMORY_LIMIT or self.bytes >= STREAM_MEMORY_LIMIT:
            raise BackupError(
                "ARCHIVE_METADATA_EXPANSION",
                "%s would expand to %d bytes, which is not strictly below %d"
                % (label, estimate, STREAM_MEMORY_LIMIT),
            )
        if self.bytes > ARCHIVE_INDEX_LIMIT:
            raise BackupError(
                "ARCHIVE_INDEX_TOO_LARGE",
                "archive index is %d bytes; the verifier refuses more than %d" % (self.bytes, ARCHIVE_INDEX_LIMIT),
            )
        return estimate

    def current_estimate(self):
        if self.max_cp > 0xFFFF:
            unit = 4
        elif self.max_cp > 0xFF:
            unit = 2
        else:
            unit = 1
        decoded = self.chars * unit
        tree = decoded + self.structural * JSON_OBJECT_COST
        simultaneous = self.bytes + decoded + tree
        phased = max(self.bytes + decoded, decoded + tree)
        return max(simultaneous, phased)

    def refuse_if_over_budget(self, label):
        """Refuse as soon as the streamed prefix cannot stay under the bound."""
        if self.bytes > ARCHIVE_INDEX_LIMIT:
            raise BackupError(
                "ARCHIVE_INDEX_TOO_LARGE",
                "archive index is %d bytes; the verifier refuses more than %d" % (self.bytes, ARCHIVE_INDEX_LIMIT),
            )
        estimate = self.current_estimate()
        if estimate >= STREAM_MEMORY_LIMIT or self.bytes >= STREAM_MEMORY_LIMIT:
            raise BackupError(
                "ARCHIVE_METADATA_EXPANSION",
                "%s would expand to %d bytes, which is not strictly below %d"
                % (label, estimate, STREAM_MEMORY_LIMIT),
            )
        return estimate


class _StreamingIndexParser:
    """Parse manifest.json from a rolling window; never keep the whole document."""

    START = 0
    KEY_OR_END = 1
    COLON = 2
    VALUE = 3
    MEMBERS_OPEN = 4
    MEMBERS = 5
    DONE = 6
    KEEP = ("schema", "bundle_kind", "created_at")
    IDENTITY_KEYS = ("pg_identity_sha256", "pg_identity_databases", "pg_identity_oids", "pg_identity_binding")

    def __init__(self):
        self.buf = bytearray()
        self.pos = 0
        self.fields = {}
        self.declared = _DeclaredMembers()
        self.saw_members = False
        self.in_extra = False
        self.done = False
        self.started = False
        self.phase = self.START
        self.current_key = None
        self.skip_mode = None
        self.skip_escape = False
        self.skip_in_string = False
        self.skip_depth = 0
        self.skip_opener = None
        self.skip_closer = None

    def feed(self, block):
        self.buf.extend(block)
        self._consume(final=False)
        if self.pos:
            del self.buf[:self.pos]
            self.pos = 0

    def finish(self):
        self._consume(final=True)
        if not self.done:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: truncated object")
        if not self.saw_members:
            self.declared = _DeclaredMembers()
            self.fields["members"] = []
        if self.fields.get("schema") != ARCHIVE_SCHEMA:
            raise BackupError("ARCHIVE_INDEX_SCHEMA", "unexpected archive index schema")
        self.declared.freeze()
        gc.collect()
        return self.fields, self.declared

    def _avail(self):
        return len(self.buf) - self.pos

    def _peek(self, final):
        self._skip_ws(final)
        if self.pos >= len(self.buf):
            if final:
                raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: truncated object")
            raise _NeedMore()
        return self.buf[self.pos]

    def _skip_ws(self, final):
        while self.pos < len(self.buf) and self.buf[self.pos] in (0x20, 0x09, 0x0D, 0x0A):
            self.pos += 1
        if self.pos >= len(self.buf) and not final:
            raise _NeedMore()

    def _consume(self, final):
        try:
            while True:
                if self.phase == self.START:
                    if self._peek(final) != 0x7B:
                        raise BackupError("ARCHIVE_INDEX_SCHEMA", "unexpected archive index schema")
                    self.pos += 1
                    self.started = True
                    self.phase = self.KEY_OR_END
                    continue
                if self.phase == self.DONE:
                    self._skip_ws(final)
                    if self.pos < len(self.buf):
                        raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: trailing data")
                    self.done = True
                    return
                if self.phase == self.KEY_OR_END:
                    char = self._peek(final)
                    if char == 0x7D:
                        self.pos += 1
                        if self.in_extra:
                            self.in_extra = False
                        else:
                            self.phase = self.DONE
                        continue
                    if char == 0x2C:
                        self.pos += 1
                        continue
                    self.current_key = self._read_string(final)
                    self.phase = self.COLON
                    continue
                if self.phase == self.COLON:
                    if self._peek(final) != 0x3A:
                        raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: expected ':'")
                    self.pos += 1
                    if not self.in_extra and self.current_key == "members":
                        self.phase = self.MEMBERS_OPEN
                    else:
                        self.phase = self.VALUE
                    continue
                if self.phase == self.VALUE:
                    if self.in_extra:
                        if self.current_key in self.IDENTITY_KEYS:
                            self.fields["extra"][self.current_key] = self._read_value(final)
                        else:
                            self._skip_value(final)
                    elif self.current_key == "extra":
                        if self._peek(final) != 0x7B or "extra" in self.fields:
                            raise BackupError("ARCHIVE_INDEX_SCHEMA", "invalid extra metadata")
                        self.pos += 1
                        self.fields["extra"] = {}
                        self.in_extra = True
                    elif self.current_key in self.KEEP:
                        self.fields[self.current_key] = self._read_value(final)
                    else:
                        self._skip_value(final)
                    self.current_key = None
                    self.phase = self.KEY_OR_END
                    continue
                if self.phase == self.MEMBERS_OPEN:
                    if self.saw_members:
                        raise BackupError("ARCHIVE_INDEX_SCHEMA", "archive index repeats members")
                    if self._peek(final) != 0x5B:
                        raise BackupError("ARCHIVE_INDEX_SCHEMA", "archive members index must be a list")
                    self.pos += 1
                    self.saw_members = True
                    self.phase = self.MEMBERS
                    continue
                if self.phase == self.MEMBERS:
                    char = self._peek(final)
                    if char == 0x5D:
                        self.pos += 1
                        self.phase = self.KEY_OR_END
                        continue
                    if char == 0x2C:
                        self.pos += 1
                        continue
                    name, size, mode, digest_bytes = self._read_member_entry(final)
                    self.declared.add(name, size, mode, digest_bytes)
                    continue
                raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: parser state")
        except _NeedMore:
            if final:
                raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: truncated object")
            return

    def _read_string(self, final):
        self._skip_ws(final)
        start = self.pos
        if self.pos >= len(self.buf):
            raise _NeedMore()
        if self.buf[self.pos] != 0x22:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: expected a string")
        self.pos += 1
        escape = False
        while self.pos < len(self.buf):
            byte = self.buf[self.pos]
            self.pos += 1
            if escape:
                escape = False
                continue
            if byte == 0x5C:
                escape = True
                continue
            if byte == 0x22:
                try:
                    return json.loads(bytes(self.buf[start:self.pos]).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: %s" % exc)
        self.pos = start
        raise _NeedMore()

    def _read_member_entry(self, final):
        """Read one members[] object without building a dict."""
        self._skip_ws(final)
        start = self.pos
        try:
            if self.pos >= len(self.buf):
                raise _NeedMore()
            if self.buf[self.pos] != 0x7B:
                raise BackupError("ARCHIVE_INDEX_SCHEMA", "archive index member entry is invalid")
            self.pos += 1
            name = None
            size = None
            mode = None
            digest = None
            while True:
                char = self._peek(final)
                if char == 0x7D:
                    self.pos += 1
                    break
                if char == 0x2C:
                    self.pos += 1
                    continue
                key = self._read_string(final)
                if self._peek(final) != 0x3A:
                    raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: expected ':'")
                self.pos += 1
                if key == "name":
                    name = self._read_string(final)
                elif key == "size":
                    size = self._read_value(final)
                elif key == "mode":
                    mode = self._read_value(final)
                elif key == "sha256":
                    digest = self._read_string(final)
                else:
                    self._skip_value(final)
            if not isinstance(name, str) or not name:
                raise BackupError("ARCHIVE_INDEX_SCHEMA", "archive index member entry is invalid")
            size = _require_index_int(size if size is not None else -1, name, "size")
            mode = _require_index_int(mode if mode is not None else -1, name, "mode")
            if not isinstance(digest, str) or len(digest) != 64:
                raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s sha256 is not a digest" % name)
            try:
                digest_bytes = bytes.fromhex(digest)
            except ValueError:
                raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s sha256 is not a digest" % name)
            if len(digest_bytes) != 32:
                raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s sha256 is not a digest" % name)
            return name, size, mode, digest_bytes
        except _NeedMore:
            # The entry is re-read from its start, so a partial skip must not resume.
            self.skip_mode = None
            self.skip_escape = False
            self.skip_in_string = False
            self.skip_depth = 0
            self.pos = start
            raise

    def _read_value(self, final):
        self._skip_ws(final)
        start = self.pos
        if self.pos >= len(self.buf):
            raise _NeedMore()
        char = self.buf[self.pos]
        if char == 0x22:
            return self._read_string(final)
        if char in (0x7B, 0x5B):
            self._retain_container(final)
            if self.pos - start > 2 * IDENTITY_MEMBER_LIMIT:
                raise BackupError("ARCHIVE_METADATA_EXPANSION", "retained index metadata exceeds the decoding budget")
            raw = bytes(self.buf[start:self.pos])
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: %s" % exc)
        while self.pos < len(self.buf) and self.buf[self.pos] not in (0x2C, 0x5D, 0x7D, 0x20, 0x09, 0x0D, 0x0A):
            self.pos += 1
        if self.pos == start:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: empty value")
        if self.pos >= len(self.buf) and not final:
            self.pos = start
            raise _NeedMore()
        try:
            return json.loads(bytes(self.buf[start:self.pos]).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: %s" % exc)

    def _skip_value(self, final):
        if self.skip_mode == "string":
            self._skip_string(final)
            return
        if self.skip_mode == "container":
            self._skip_container(final)
            return
        self._skip_ws(final)
        start = self.pos
        if self.pos >= len(self.buf):
            raise _NeedMore()
        char = self.buf[self.pos]
        if char == 0x22:
            self._skip_string(final)
            return
        if char in (0x7B, 0x5B):
            self._skip_container(final)
            return
        while self.pos < len(self.buf) and self.buf[self.pos] not in (0x2C, 0x5D, 0x7D, 0x20, 0x09, 0x0D, 0x0A):
            self.pos += 1
        if self.pos == start:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: empty value")
        if self.pos >= len(self.buf) and not final:
            self.pos = start
            raise _NeedMore()

    def _skip_string(self, final):
        """Advance past a JSON string without retaining its bytes across chunks."""
        if self.skip_mode != "string":
            self._skip_ws(final)
            if self.pos >= len(self.buf):
                raise _NeedMore()
            if self.buf[self.pos] != 0x22:
                raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: expected a string")
            self.pos += 1
            self.skip_mode = "string"
            self.skip_escape = False
        while self.pos < len(self.buf):
            byte = self.buf[self.pos]
            self.pos += 1
            if self.skip_escape:
                self.skip_escape = False
                continue
            if byte == 0x5C:
                self.skip_escape = True
                continue
            if byte == 0x22:
                self.skip_mode = None
                return
        if final:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: truncated object")
        raise _NeedMore()

    def _retain_container(self, final):
        """Advance across one container, keeping its bytes until it closes."""
        start = self.pos
        opener = self.buf[self.pos]
        closer = 0x7D if opener == 0x7B else 0x5D
        depth = 0
        in_string = False
        escape = False
        while self.pos < len(self.buf):
            if self.pos - start >= 2 * IDENTITY_MEMBER_LIMIT:
                raise BackupError("ARCHIVE_METADATA_EXPANSION", "retained metadata exceeds the decoding budget")
            byte = self.buf[self.pos]
            self.pos += 1
            if in_string:
                if escape:
                    escape = False
                elif byte == 0x5C:
                    escape = True
                elif byte == 0x22:
                    in_string = False
                continue
            if byte == 0x22:
                in_string = True
            elif byte == opener:
                depth += 1
            elif byte == closer:
                depth -= 1
                if depth == 0:
                    return
        self.pos = start
        raise _NeedMore()

    def _skip_container(self, final):
        """Advance past a JSON object or array without retaining its bytes across chunks."""
        if self.skip_mode != "container":
            if self.pos >= len(self.buf):
                raise _NeedMore()
            opener = self.buf[self.pos]
            self.skip_mode = "container"
            self.skip_opener = opener
            self.skip_closer = 0x7D if opener == 0x7B else 0x5D
            self.skip_depth = 0
            self.skip_in_string = False
            self.skip_escape = False
        while self.pos < len(self.buf):
            byte = self.buf[self.pos]
            self.pos += 1
            if self.skip_in_string:
                if self.skip_escape:
                    self.skip_escape = False
                elif byte == 0x5C:
                    self.skip_escape = True
                elif byte == 0x22:
                    self.skip_in_string = False
                continue
            if byte == 0x22:
                self.skip_in_string = True
            elif byte == self.skip_opener:
                self.skip_depth += 1
            elif byte == self.skip_closer:
                self.skip_depth -= 1
                if self.skip_depth == 0:
                    self.skip_mode = None
                    return
        if final:
            raise BackupError("ARCHIVE_CORRUPT", "manifest.json is unreadable: truncated object")
        raise _NeedMore()


def _loads_bounded(raw, label, *, corrupt_code):
    """Decode and parse JSON without holding bytes, str and tree over budget."""
    estimate = _refuse_if_metadata_expands(raw, label)
    _refuse_deep_json(raw, label, corrupt_code)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BackupError(corrupt_code, "%s is unreadable: %s" % (label, exc))
    del raw
    try:
        document = json.loads(text)
    except (json.JSONDecodeError, RecursionError, ValueError, MemoryError) as exc:
        raise BackupError(corrupt_code, "%s is unreadable: %s" % (label, exc))
    del text
    return document, estimate


class _HashingReader:
    """Hash every compressed byte read from one opened archive descriptor."""

    def __init__(self, raw):
        self._raw = raw
        self.digest = hashlib.sha256()
        self.bytes_read = 0

    def read(self, size=-1):
        if size is None or size < 0:
            raise BackupError("ARCHIVE_CHUNK_INVALID", "compressed reads must use a positive chunk")
        block = self._raw.read(size)
        if block:
            self.digest.update(block)
            self.bytes_read += len(block)
        return block


def _read_regular_bounded(path, limit, *, missing_code, unsafe_code, oversize_code):
    """Read at most `limit` bytes from an `O_NOFOLLOW` descriptor."""
    if os.path.islink(path):
        raise BackupError(unsafe_code, "refusing to follow a symlink: %s" % path)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise BackupError(missing_code, "no index anchor beside %s" % path)
    except OSError as exc:
        raise BackupError(unsafe_code, "cannot open %s: %s" % (path, exc))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise BackupError(unsafe_code, "not a regular file: %s" % path)
        if stat.S_IMODE(info.st_mode) != ARCHIVE_MODE:
            raise BackupError(unsafe_code, "index anchor must be 0600")
        if info.st_size > limit:
            raise BackupError(
                oversize_code,
                "refusing to read %d bytes from %s; limit is %d" % (info.st_size, path, limit),
            )
        buf = bytearray()
        remaining = info.st_size
        while remaining > 0:
            block = os.read(fd, min(remaining, 65536))
            if not block:
                break
            if len(buf) + len(block) > limit:
                raise BackupError(oversize_code, "read past the bound for %s" % path)
            buf.extend(block)
            remaining -= len(block)
        if len(buf) != info.st_size:
            raise BackupError(missing_code, "short read of %s" % path)
        return bytes(buf)
    finally:
        os.close(fd)


def _load_archive_anchor(path):
    anchor_path = archive_anchor_path(path)
    if os.path.islink(anchor_path):
        raise BackupError("ARCHIVE_ANCHOR_UNSAFE", "index anchor must not be a symlink")
    if not os.path.exists(anchor_path):
        raise BackupError("ARCHIVE_ANCHOR_MISSING", "no index anchor beside %s" % path)
    raw = _read_regular_bounded(
        anchor_path,
        ARCHIVE_ANCHOR_LIMIT,
        missing_code="ARCHIVE_ANCHOR_MISSING",
        unsafe_code="ARCHIVE_ANCHOR_UNSAFE",
        oversize_code="ARCHIVE_ANCHOR_TOO_LARGE",
    )
    try:
        anchor, _estimate = _loads_bounded(raw, "archive anchor", corrupt_code="ARCHIVE_ANCHOR_UNREADABLE")
    finally:
        del raw
    if not isinstance(anchor, dict) or anchor.get("schema") != ARCHIVE_ANCHOR_SCHEMA:
        raise BackupError("ARCHIVE_ANCHOR_SCHEMA", "unexpected index anchor schema")
    index_sha = anchor.get("index_sha256")
    archive_sha = anchor.get("archive_sha256")
    if not isinstance(index_sha, str) or len(index_sha) != 64:
        raise BackupError("ARCHIVE_ANCHOR_SCHEMA", "index anchor lacks index_sha256")
    if not isinstance(archive_sha, str) or len(archive_sha) != 64:
        raise BackupError("ARCHIVE_ANCHOR_SCHEMA", "index anchor lacks archive_sha256")
    return anchor


def _require_chunk(chunk):
    if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk <= 0 or chunk > STREAM_CHUNK:
        raise BackupError("ARCHIVE_CHUNK_INVALID", "chunk must be an integer from 1 to %d" % STREAM_CHUNK)
    return chunk


def _require_index_int(value, name, field):
    if isinstance(value, bool) or not isinstance(value, int):
        raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s %s is not an integer" % (name, field))
    return value


class _GzipPlainReader:
    """Inflate a gzip stream while keeping only a small decompressed window."""

    def __init__(self, source):
        self._source = source
        self._decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
        self._plain = bytearray()
        self._pending = b""
        self._source_eof = False
        self._finished = False

    def read_exact(self, size):
        if size < 0:
            raise BackupError("ARCHIVE_CHUNK_INVALID", "plain reads must use a non-negative size")
        while len(self._plain) < size and not self._finished:
            self._pump(size - len(self._plain))
        if len(self._plain) < size:
            raise BackupError("ARCHIVE_CORRUPT", "truncated tar stream")
        out = bytes(self._plain[:size])
        del self._plain[:size]
        return out

    def _pump(self, need):
        window = max(need, 65536)
        if self._pending:
            data = self._pending
            self._pending = b""
        elif self._decoder.unconsumed_tail:
            data = self._decoder.unconsumed_tail
        elif not self._source_eof:
            data = self._source.read(STREAM_VERIFY_CHUNK)
            if not data:
                self._source_eof = True
                data = b""
        elif self._decoder.eof:
            self._finished = True
            return
        else:
            data = b""
        try:
            produced = self._decoder.decompress(data, window)
        except zlib.error as exc:
            raise BackupError("ARCHIVE_CORRUPT", "cannot inflate backup archive: %s" % exc)
        self._plain.extend(produced)
        if self._decoder.unconsumed_tail:
            self._pending = self._decoder.unconsumed_tail
        if self._decoder.eof:
            if self._decoder.unused_data:
                self._pending = self._decoder.unused_data + self._pending
            # Trailing compressed bytes stay on the hashing reader and change the digest.
            self._finished = True
        elif self._source_eof and not produced and not self._decoder.unconsumed_tail and not data:
            try:
                tail = self._decoder.flush()
            except zlib.error as exc:
                raise BackupError("ARCHIVE_CORRUPT", "cannot inflate backup archive: %s" % exc)
            if len(tail) > window:
                raise BackupError("ARCHIVE_MEMORY_LIMIT", "gzip flush exceeded the stream window")
            self._plain.extend(tail)
            if not self._decoder.eof:
                raise BackupError("ARCHIVE_CORRUPT", "gzip stream ended before the decoder finished")
            self._finished = True

    def finish(self):
        """Require gzip decoder EOF; a missing trailer is ARCHIVE_CORRUPT."""
        guard = 0
        while not self._decoder.eof:
            before = (len(self._plain), self._pending, self._source_eof, bool(self._decoder.unconsumed_tail))
            self._pump(65536)
            after = (len(self._plain), self._pending, self._source_eof, bool(self._decoder.unconsumed_tail))
            guard += 1
            if before == after or guard > 1000000:
                break
        if not self._decoder.eof:
            raise BackupError("ARCHIVE_CORRUPT", "gzip stream ended before the decoder finished")
        self._finished = True

    def take_remaining_plain(self):
        leftover = bytes(self._plain)
        self._plain.clear()
        return leftover


def _tar_octal(field, label):
    text = field.split(b"\0", 1)[0].strip()
    if not text:
        return 0
    if text[:1] and text[0] & 0x80:
        raise BackupError("ARCHIVE_CORRUPT", "%s uses a base-256 tar field" % label)
    try:
        return int(text, 8)
    except ValueError:
        raise BackupError("ARCHIVE_CORRUPT", "%s is not an octal tar field" % label)


def _tar_text(field):
    raw = field.split(b"\0", 1)[0]
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BackupError("ARCHIVE_CORRUPT", "tar name is not utf-8")


def _parse_tar_header(block):
    if block == b"\0" * 512:
        return None
    stored = block[148:156]
    checksum = sum(block[:148]) + (32 * 8) + sum(block[156:])
    try:
        expected = int(stored.split(b"\0", 1)[0].strip() or b"0", 8)
    except ValueError:
        raise BackupError("ARCHIVE_CORRUPT", "tar header checksum is unreadable")
    if checksum != expected:
        raise BackupError("ARCHIVE_CORRUPT", "tar header checksum mismatch")
    name = _tar_text(block[0:100])
    magic = block[257:263]
    if magic.startswith(b"ustar"):
        prefix = _tar_text(block[345:500])
        if prefix:
            name = prefix + "/" + name
    return {
        "name": name,
        "mode": _tar_octal(block[100:108], "mode"),
        "size": _tar_octal(block[124:136], "size"),
        "mtime": _tar_octal(block[136:148], "mtime"),
        "type": block[156:157],
    }


def _parse_pax(payload):
    fields = {}
    offset = 0
    while offset < len(payload):
        space = payload.find(b" ", offset)
        if space < 0:
            raise BackupError("ARCHIVE_CORRUPT", "pax record is truncated")
        try:
            length = int(payload[offset:space])
        except ValueError:
            raise BackupError("ARCHIVE_CORRUPT", "pax record length is invalid")
        if length <= 0 or offset + length > len(payload):
            raise BackupError("ARCHIVE_CORRUPT", "pax record length is invalid")
        record = payload[offset:offset + length]
        body = record[space - offset + 1:]
        if not body.endswith(b"\n") or b"=" not in body:
            raise BackupError("ARCHIVE_CORRUPT", "pax record is malformed")
        key, _, value = body[:-1].partition(b"=")
        try:
            fields[key.decode("utf-8")] = value.decode("utf-8")
        except UnicodeDecodeError:
            raise BackupError("ARCHIVE_CORRUPT", "pax record is not utf-8")
        offset += length
    return fields


def _pax_exact_int(text, label):
    """Accept only a finite exact integer. Truncation and overflow are refusals."""
    raw = str(text).strip()
    if not raw:
        raise BackupError("ARCHIVE_CORRUPT", "pax %s is not numeric" % label)
    try:
        if raw.isdigit() or (raw.startswith("-") and raw[1:].isdigit()):
            return int(raw, 10)
        value = float(raw)
    except (ValueError, OverflowError):
        raise BackupError("ARCHIVE_CORRUPT", "pax %s is not numeric" % label)
    if not math.isfinite(value):
        raise BackupError("ARCHIVE_CORRUPT", "pax %s is not a finite number" % label)
    if value != int(value):
        raise BackupError("ARCHIVE_CORRUPT", "pax %s is not an exact integer" % label)
    return int(value)


def _unsafe_member_name(name):
    if "\x00" in name or name.startswith("/") or name.startswith("\\"):
        return True
    return ".." in name.replace("\\", "/").split("/")


def _iter_tar_members(plain, chunk):
    """Yield logical regular-file members, refusing oversized extension headers."""
    pending_name = None
    pending_size = None
    pending_mtime = None
    zeros = 0
    while True:
        block = plain.read_exact(512)
        header = _parse_tar_header(block)
        if header is None:
            zeros += 1
            if zeros >= 2:
                return
            continue
        zeros = 0
        kind = header["type"]
        size = header["size"]
        if size < 0:
            raise BackupError("ARCHIVE_MEMBER_MISMATCH", "negative size for %s" % header["name"])
        if kind in (b"x", b"g", b"L", b"K"):
            if size > TAR_EXTENSION_LIMIT:
                raise BackupError(
                    "ARCHIVE_EXTENSION_TOO_LARGE",
                    "tar extension header is %d bytes; limit is %d" % (size, TAR_EXTENSION_LIMIT),
                )
            payload = plain.read_exact(size) if size else b""
            pad = (512 - (size % 512)) % 512
            if pad:
                plain.read_exact(pad)
            if kind == b"L":
                pending_name = payload.split(b"\0", 1)[0].decode("utf-8")
            elif kind in (b"x", b"g"):
                fields = _parse_pax(payload)
                if "path" in fields:
                    pending_name = fields["path"]
                if "size" in fields:
                    pending_size = _pax_exact_int(fields["size"], "size")
                if "mtime" in fields:
                    pending_mtime = _pax_exact_int(fields["mtime"], "mtime")
            continue
        name = pending_name if pending_name is not None else header["name"]
        size = pending_size if pending_size is not None else size
        mtime = pending_mtime if pending_mtime is not None else header["mtime"]
        pending_name = None
        pending_size = None
        pending_mtime = None
        if _unsafe_member_name(name):
            raise BackupError("ARCHIVE_MEMBER_UNSAFE", "unsafe member path %r" % name)
        if kind not in (b"0", b"\0", b""):
            raise BackupError("ARCHIVE_MEMBER_TYPE", "unexpected member type for %s" % name)
        yield {"name": name, "mode": header["mode"], "size": size, "mtime": mtime, "reader": plain}
        # The caller must drain the payload before the next header is read.
        # Drain happens in verify_archive; leftover bytes are a caller bug.
        pad = (512 - (size % 512)) % 512
        # Payload drain is the caller's job. After the caller returns, skip padding
        # only if the caller left the stream positioned at the end of the payload.
        # verify_archive drains exactly `size` bytes, then this generator skips pad
        # on the next loop by reading it here after yield resumes.
        if pad:
            plain.read_exact(pad)


def _check_writer_header(member, *, expect_mode=None):
    if member["mtime"] != 0:
        raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s mtime is not the writer contract" % member["name"])
    if expect_mode is not None and member["mode"] != expect_mode:
        raise BackupError(
            "ARCHIVE_MEMBER_MISMATCH",
            "member %s mode is %o, expected %o" % (member["name"], member["mode"], expect_mode),
        )


def _identity_from_member(raw):
    document, estimate = _loads_bounded(raw, PG_IDENTITY_FILE, corrupt_code="PG_IDENTITY_UNREADABLE")
    if not isinstance(document, dict):
        raise BackupError("PG_IDENTITY_UNREADABLE", "pg-physical-identity.json is not an object")
    try:
        validate_pg_identity(document)
    except BackupError as exc:
        if exc.code == "PG_IDENTITY_BINDING_MISMATCH" or exc.message == "document binding flag disagrees with the databases":
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", exc.message) from exc
        raise
    databases = document.get("databases")
    if not isinstance(databases, dict):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "databases must be an object")
    for database, entry in databases.items():
        if not isinstance(entry, dict) or entry.get("datname") != database:
            found = entry.get("datname") if isinstance(entry, dict) else None
            raise BackupError(
                "PG_IDENTITY_METADATA_MISMATCH",
                "database key %r does not match datname %r" % (database, found),
            )
    return document, estimate


def verify_archive(archive_path, *, chunk=STREAM_VERIFY_CHUNK):
    """Verify every `.tar.gz` member header and its streaming SHA-256.

    Extension headers are bounded before their bodies are read. Payload bytes
    stream in caller-sized blocks that must stay within the 1 MiB chunk. The
    accounted working set stays strictly below 32 MiB over the bytes this
    verifier itself retains.
    """
    chunk = _require_chunk(chunk)
    if archive_path is None:
        raise BackupError("BACKUP_ARCHIVE_MISSING", "no archive path was supplied")
    path = Path(archive_path)
    if path.is_symlink():
        raise BackupError("UNSAFE_PATH", "archive path must not be a symlink")
    if not path.is_file():
        raise BackupError("BACKUP_ARCHIVE_MISSING", "no archive at %s" % archive_path)
    if mode_of(path) != ARCHIVE_MODE:
        raise BackupError("ARCHIVE_MODE_UNSAFE", "archive must be 0600, found %o" % mode_of(path))
    anchor = _load_archive_anchor(path)
    peak = 0
    index = None
    records = None
    declared_by_name = None
    identity_evidence = {}
    identity = None
    vault_marker = None
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        opened = os.fstat(fd)
        reader = _HashingReader(os.fdopen(fd, "rb", closefd=False))
        plain = _GzipPlainReader(reader)
        try:
            position = 0
            for member in _iter_tar_members(plain, chunk):
                name = member["name"]
                if position == 0:
                    if name != "manifest.json":
                        raise BackupError("ARCHIVE_INDEX_MISSING", "the archive index is not the first member")
                    _check_writer_header(member, expect_mode=ARCHIVE_MODE)
                    if member["size"] > ARCHIVE_INDEX_LIMIT:
                        raise BackupError("ARCHIVE_INDEX_TOO_LARGE", "archive index exceeds the shared limit")
                elif name == "manifest.json":
                    raise BackupError("ARCHIVE_INDEX_DUPLICATE", "the archive carries more than one manifest.json")
                else:
                    if index is None:
                        raise BackupError("ARCHIVE_INDEX_MISSING", "payload appeared before the archive index")
                    _check_writer_header(member)
                digest = hashlib.sha256()
                size = 0
                buffered = None
                index_parser = None
                index_guard = None
                if name == "manifest.json":
                    index_parser = _StreamingIndexParser()
                    index_guard = _Utf8Guard()
                elif name == PG_IDENTITY_FILE:
                    if member["size"] > IDENTITY_MEMBER_LIMIT:
                        raise BackupError("PG_IDENTITY_UNREADABLE", "pg-physical-identity.json exceeds the bound")
                    buffered = bytearray()
                elif name == VAULT_MARKER_MEMBER:
                    if member["size"] > VAULT_MARKER_LIMIT:
                        raise BackupError("ARCHIVE_MEMBER_MISMATCH", "vault marker exceeds the bound")
                    buffered = bytearray()
                remaining = member["size"]
                while remaining > 0:
                    want = min(chunk, remaining)
                    block = member["reader"].read_exact(want)
                    held = len(block)
                    if buffered is not None:
                        held += len(buffered)
                    peak = max(peak, held)
                    if peak >= STREAM_MEMORY_LIMIT:
                        raise BackupError("ARCHIVE_MEMORY_LIMIT", "verifier working set is not strictly below 32 MiB")
                    digest.update(block)
                    size += len(block)
                    remaining -= len(block)
                    if index_parser is not None:
                        index_guard.feed(block)
                        index_guard.refuse_if_over_budget("manifest.json")
                        index_parser.feed(block)
                    elif buffered is not None:
                        buffered.extend(block)
                if size != member["size"]:
                    raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s size does not match its header" % name)
                member_digest = digest.digest()
                member_sha = member_digest.hex()
                if name == "manifest.json":
                    if member_sha != anchor["index_sha256"]:
                        raise BackupError("ARCHIVE_INDEX_TAMPERED", "manifest.json does not match the sidecar index digest")
                    index_cost = index_guard.finish("manifest.json")
                    index, declared_by_name = index_parser.finish()
                    records = _MemberRecords(declared_by_name)
                    del index_parser
                    del index_guard
                    peak = max(peak, index_cost)
                    if peak >= STREAM_MEMORY_LIMIT:
                        raise BackupError("ARCHIVE_MEMORY_LIMIT", "verifier working set is not strictly below 32 MiB")
                    position += 1
                    continue
                slot = declared_by_name.lookup(name)
                if slot is None:
                    raise BackupError("ARCHIVE_MEMBER_MISMATCH", "member %s is not listed in the index" % name)
                declared_by_name.check(slot, size, member["mode"], member_digest)
                records.append_slot(slot)
                if name == PG_IDENTITY_FILE:
                    identity_raw = bytes(buffered)
                    buffered.clear()
                    identity, identity_cost = _identity_from_member(identity_raw)
                    identity_evidence = _check_identity_source_evidence(index, identity, identity_raw)
                    del identity_raw
                    peak = max(peak, identity_cost)
                elif name == VAULT_MARKER_MEMBER:
                    marker_raw = bytes(buffered)
                    buffered.clear()
                    try:
                        vault_marker = marker_raw.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise BackupError("VAULT_MARKER_UNREADABLE", "vault marker is not utf-8: %s" % exc)
                    del marker_raw
                position += 1
            plain.finish()
            padding = plain.take_remaining_plain()
            if padding.strip(b"\0"):
                raise BackupError("ARCHIVE_CORRUPT", "tar padding after the end-of-archive marker is not zero")
            while True:
                rest = reader.read(STREAM_VERIFY_CHUNK)
                if not rest:
                    break
        except BackupError:
            raise
        except (EOFError, OSError, UnicodeDecodeError, json.JSONDecodeError, zlib.error, RecursionError, OverflowError, ValueError) as exc:
            raise BackupError("ARCHIVE_CORRUPT", "cannot read backup archive: %s" % exc)
        finished = os.fstat(fd)
        if (finished.st_ino, finished.st_dev, finished.st_size, finished.st_mtime_ns) != (
            opened.st_ino, opened.st_dev, opened.st_size, opened.st_mtime_ns
        ):
            raise BackupError("ARCHIVE_REPLACED", "archive changed while it was being verified")
        try:
            current = os.lstat(path)
        except OSError:
            raise BackupError("ARCHIVE_REPLACED", "archive path disappeared during verification")
        if current.st_ino != opened.st_ino or current.st_dev != opened.st_dev:
            raise BackupError("ARCHIVE_REPLACED", "archive path no longer names the verified file")
        archive_sha = reader.digest.hexdigest()
    finally:
        os.close(fd)
    if index is None:
        raise BackupError("ARCHIVE_INDEX_MISSING", "the archive carries no manifest.json index")
    missing = declared_by_name.missing_name()
    if missing is not None:
        raise BackupError("ARCHIVE_MEMBER_MISMATCH", "index member %s is absent from the archive" % missing)
    if archive_sha != anchor["archive_sha256"]:
        raise BackupError("ARCHIVE_ANCHOR_MISMATCH", "archive digest does not match the sidecar anchor")
    peak = max(peak, chunk)
    if peak >= STREAM_MEMORY_LIMIT:
        raise BackupError("ARCHIVE_MEMORY_LIMIT", "verifier working set is not strictly below 32 MiB")
    return {
        "ok": True,
        "path": str(path),
        "sha256": archive_sha,
        "index_sha256": anchor["index_sha256"],
        "member_count": len(records),
        "members": records,
        "index": index,
        "bundle_kind": index.get("bundle_kind"),
        "peak_buffer": peak,
        "memory_limited": peak < STREAM_MEMORY_LIMIT,
        "identity": identity,
        "identity_evidence": identity_evidence,
        "vault_marker": vault_marker,
    }


def _check_identity_source_evidence(index, document, raw):
    """Require source identity evidence to agree with the archived document.

    The document binding flag is an `any()` aggregate. Each database keeps its
    own flag. Incomplete `pg_identity_*` evidence is legacy, not unbound.
    """
    extra = (index or {}).get("extra") or {}
    expected_sha = extra.get("pg_identity_sha256")
    expected_dbs = extra.get("pg_identity_databases")
    expected_oids = extra.get("pg_identity_oids")
    expected_binding = extra.get("pg_identity_binding")
    if expected_sha and hashlib.sha256(raw).hexdigest() != expected_sha:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "identity digest does not match the source evidence")
    databases = document.get("databases") or {}
    if expected_dbs is not None:
        if not isinstance(expected_dbs, (list, tuple)) or any(not isinstance(item, str) for item in expected_dbs):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "pg_identity_databases is not a database list")
        if sorted(databases) != list(expected_dbs):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "database membership does not match the source evidence")
    oids_incomplete = False
    if expected_oids is not None:
        if not isinstance(expected_oids, dict) or any(not isinstance(key, str) for key in expected_oids):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "pg_identity_oids is not a database oid map")
        foreign = sorted(key for key in expected_oids if key not in databases)
        if foreign:
            raise BackupError(
                "PG_IDENTITY_METADATA_MISMATCH",
                "pg_identity_oids names unknown database(s) %s" % ",".join(foreign),
            )
        for database, entry in databases.items():
            if database not in expected_oids:
                oids_incomplete = True
                continue
            recorded = expected_oids[database]
            if isinstance(recorded, bool) or not isinstance(recorded, int):
                raise BackupError(
                    "PG_IDENTITY_METADATA_MISMATCH",
                    "pg_identity_oids.%s is not an integer" % database,
                )
            if entry.get("oid") != recorded:
                raise BackupError(
                    "PG_IDENTITY_METADATA_MISMATCH",
                    "database %s oid does not match the source evidence" % database,
                )
    if expected_binding is not None:
        if not isinstance(expected_binding, bool):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "pg_identity_binding is not a boolean")
        if expected_binding != bool(document.get("has_mst2_physical_identity_binding")):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "physical identity binding does not match the source evidence")
    missing = [
        name for name, value in (
            ("pg_identity_sha256", expected_sha),
            ("pg_identity_databases", expected_dbs),
            ("pg_identity_oids", expected_oids),
            ("pg_identity_binding", expected_binding),
        ) if value in (None, "", {}, [])
    ]
    if oids_incomplete:
        missing.append("pg_identity_oids")
    return {"complete": not missing, "legacy": bool(missing), "missing": missing}


REBIND_PROBE_TIMEOUT = 15


REBIND_REQUIRED_FLAGS = (
    "--database-url-fd",
    "--target-server-address",
    "--target-server-port",
    "--expected-identity-json",
    "--mode",
)


TRIAL_IMAGE_PLACEHOLDER = "mega2-trial-image"


TRIAL_DSN_CONTAINER_PATH = "/tmp/dl115-trial.dsn"


REBIND_PROBE_PREFIX = "mega2-rebind-probe-"


_TRIAL_DSN_SCHEMES = ("postgres", "postgresql")


SQL_CATALOG_ORACLE_QUERIES = (
    "SELECT to_regclass('mst2_metadata_namespace')",
    "SELECT oid, datname FROM pg_catalog.pg_database WHERE datname = current_database()",
    "SELECT n.oid, n.nspname FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace WHERE c.oid = to_regclass('mst2_metadata_namespace')",
    "SELECT pg_get_functiondef(to_regprocedure('mst2_route_scope_valid(text)'))",
)


_SQL_NAMESPACE_ROW = (
    "SELECT database_oid, database_name, core_schema_oid, core_schema, server_address, server_port "
    "FROM %s.mst2_metadata_namespace WHERE singleton = 1"
)


def archive_integrity_classification(identity_document, evidence=None):
    """Offline tar verification cannot prove a physically bound archive restores.

    A missing identity document leaves the binding unknown. A present document
    with `has_mst2_physical_identity_binding` true is `ARCHIVE_INTEGRITY_ONLY`.
    """
    if identity_document is None:
        return {
            "classification": ARCHIVE_INTEGRITY_UNKNOWN,
            "rollback_proven": False,
            "detail": "identity document absent: physical binding is unknown",
        }
    if not isinstance(identity_document, dict):
        raise BackupError("PG_IDENTITY_UNREADABLE", "identity document is not an object")
    if evidence and evidence.get("legacy"):
        return {"classification": ARCHIVE_INTEGRITY_LEGACY, "rollback_proven": False,
                "detail": "incomplete source identity evidence"}
    bound = identity_document.get("has_mst2_physical_identity_binding") is True
    databases = identity_document.get("databases", {})
    if not isinstance(databases, dict):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "databases must be an object")
    if not bound:
        bound = any(
            isinstance(entry, dict) and entry.get("has_mst2_physical_identity_binding") is True
            for entry in databases.values()
        )
    if bound:
        return {
            "classification": ARCHIVE_INTEGRITY_ONLY,
            "rollback_proven": False,
            "detail": "physical identity binding present: only archive integrity was verified",
        }
    return {
        "classification": "ARCHIVE_INTEGRITY",
        "rollback_proven": False,
        "detail": "no physical identity binding: the archive itself verified",
    }


# DL46_STREAM_CORE_END
def verify_command(options, out=None, err=None):
    """Offline `backup verify`: stream every member, classify, print the verdict."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        archive = options.get("archive")
        if not archive:
            raise BackupError("BACKUP_ARCHIVE_MISSING", "backup verify requires an archive path")
        record = verify_archive(archive)
        assert_bundle_kind(record)
        verdict = archive_integrity_classification(record.get("identity"), record["identity_evidence"])
        if options.get("trial_restore"):
            if options.get("dry_run"):
                raise BackupError("TRIAL_DRY_RUN_FORBIDDEN")
            if verdict["classification"] == ARCHIVE_INTEGRITY_ONLY:
                drivers = options.get("drivers") or site_drivers()
                trial = prove_bound_trial(dict(options, drivers=drivers), record,
                                          drivers["docker"], options.get("target_server_address"))
            else:
                trial = run_trial_restore(options, record)
            verdict.update(trial)
    except BackupError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    payload = {
        "archive": str(archive),
        "sha256": record["sha256"],
        "members": record["member_count"],
        "peak_buffer": record["peak_buffer"],
        "memory_limited": record["memory_limited"],
        "bundle_kind": record["bundle_kind"],
    }
    payload.update(verdict)
    print(json.dumps(payload, sort_keys=True), file=out)
    return 0


_DOCKER_ABSENCE_MARKERS = (
    "no such container",
    "no such volume",
    "no such object",
)


def _docker_text_is_absence(out, err):
    """True only for a definitive not-found. Transport failures are not absence."""
    text = ("%s\n%s" % (out or "", err or "")).lower()
    if "daemon" in text and (
        "unavailable" in text
        or "connection refused" in text
        or "cannot connect" in text
        or "is the docker daemon running" in text
    ):
        return False
    return any(marker in text for marker in _DOCKER_ABSENCE_MARKERS)


def _parse_inspect(out):
    try:
        payload = json.loads(out)
    except (TypeError, json.JSONDecodeError, RecursionError) as exc:
        raise BackupError("TRIAL_DOCKER_UNAVAILABLE", "docker inspect returned malformed output: %s" % exc)
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    if not isinstance(payload, dict):
        raise BackupError("TRIAL_DOCKER_UNAVAILABLE", "docker inspect did not return an object")
    return payload


def _inspect_labels(record):
    labels = record.get("Labels")
    if isinstance(labels, dict):
        return labels
    config = record.get("Config")
    if isinstance(config, dict) and isinstance(config.get("Labels"), dict):
        return config["Labels"]
    return {}


def _docker_probe(docker, kind, ref):
    argv = ["inspect", ref] if kind == "container" else ["volume", "inspect", ref]
    rc, out, err = docker.run(argv)
    if rc == 0:
        return _parse_inspect(out)
    if _docker_text_is_absence(out, err):
        return None
    raise BackupError(
        "TRIAL_DOCKER_UNAVAILABLE",
        "docker %s inspect failed for %s: %s" % (kind, ref, (err or out or "").strip()),
    )


def _require_trial_absent(docker, kind, name):
    if _docker_probe(docker, kind, name) is not None:
        raise BackupError("TRIAL_NAME_COLLISION", "trial %s already exists: %s" % (kind, name))


def _owned_by_run(record, run_id):
    return _inspect_labels(record).get(TRIAL_RUN_LABEL) == run_id


def _live_surface_digest(docker, services):
    """Digest of live containers plus the live data volume inspect record.

    Trial restore must not call the backup consistency digest: a daemon
    failure there is BACKUP_CONSISTENCY_VIOLATED, while this core reports
    TRIAL_DOCKER_UNAVAILABLE.
    """
    records = {}
    for name in list(services or ()):
        rc, out, err = docker.run(["inspect", name])
        if rc != 0:
            raise BackupError(
                "TRIAL_DOCKER_UNAVAILABLE",
                "cannot inspect live container %s: %s" % (name, (err or out or "").strip()),
            )
        records[name] = out
    rc, out, err = docker.run(["volume", "inspect", LIVE_DATA_VOLUME])
    if rc != 0 and not _docker_text_is_absence(out, err):
        raise BackupError(
            "TRIAL_DOCKER_UNAVAILABLE",
            "cannot inspect live volume %s: %s" % (LIVE_DATA_VOLUME, (err or out or "").strip()),
        )
    payload = {
        "containers": records,
        "volumes": {LIVE_DATA_VOLUME: out if rc == 0 else ""},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _require_trial_data_mount(record, volume, mount="/var/lib/mega2"):
    """The trial container may have only the fresh volume at `mount`."""
    mounts = record.get("Mounts")
    if not isinstance(mounts, list) or len(mounts) != 1 or not isinstance(mounts[0], dict):
        raise BackupError("TRIAL_MOUNT_MISMATCH", "trial container must have exactly one data mount")
    item = mounts[0]
    destination = item.get("Destination") or item.get("Target")
    name = item.get("Name")
    if destination != mount or item.get("Type") != "volume" or name != volume:
        raise BackupError("TRIAL_MOUNT_MISMATCH", "trial container is not mounted on the fresh trial volume")
    if item.get("RW") is False:
        raise BackupError("TRIAL_MOUNT_MISMATCH", "trial data mount must be writable")
    if name == LIVE_DATA_VOLUME or item.get("Source") == LIVE_DATA_VOLUME:
        raise BackupError("TRIAL_LIVE_VOLUME", "trial restore must not mount the live data volume")


def _resolve_live_services(docker, live_services):
    """Use the caller list, or resolve the live container names from the driver."""
    if live_services is not None:
        return tuple(live_services)
    rc, out, err = docker.run(["ps", "-a", "--format", "{{.Names}}"])
    if rc != 0:
        raise BackupError(
            "TRIAL_DOCKER_UNAVAILABLE",
            "cannot list live containers: %s" % ((err or out or "").strip()),
        )
    names = []
    for line in (out or "").splitlines():
        name = line.strip().lstrip("/")
        if name:
            names.append(name)
    return tuple(names)


class _SignalFence:
    """Defer SIGINT, SIGTERM and SIGHUP until owned trial resources are cleaned."""

    def __init__(self):
        self.pending = []
        self._previous = {}

    def __enter__(self):
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                self._previous[signum] = signal.signal(signum, self._capture)
            except (ValueError, OSError):
                continue
        return self

    def _capture(self, signum, _frame):
        if signum not in self.pending:
            self.pending.append(signum)

    def __exit__(self, _exc_type, _exc, _tb):
        for signum, previous in self._previous.items():
            try:
                signal.signal(signum, previous)
            except (ValueError, OSError):
                continue
        return False


class _TrialSignal(Exception):
    def __init__(self, signum):
        super().__init__("trial interrupted by signal %s" % signum)
        self.signum = signum


def _raise_if_signaled(fence):
    if not fence.pending:
        return
    signum = fence.pending[0]
    if signum == signal.SIGINT:
        raise KeyboardInterrupt("operator cancelled")
    raise _TrialSignal(signum)


def _docker_call(docker, argv, interrupted):
    """Run one docker command, retrying a single KeyboardInterrupt once."""
    for _attempt in (1, 2):
        try:
            return docker.run(argv)
        except KeyboardInterrupt:
            if signal.SIGINT not in interrupted:
                interrupted.append(signal.SIGINT)
            if _attempt == 2:
                return None
    return None


def _confirm_absent(docker, kind, ref, interrupted):
    argv = ["inspect", ref] if kind == "container" else ["volume", "inspect", ref]
    probed = _docker_call(docker, argv, interrupted)
    if probed is None:
        return False
    rc, out, err = probed
    if rc != 0 and _docker_text_is_absence(out, err):
        return True
    return False


def _cleanup_owned(docker, kind, name, ident, run_id, removed, residue, interrupted):
    for _attempt in (1, 2):
        try:
            probe_ref = ident if kind == "container" and ident else name
            record = _docker_probe(docker, kind, probe_ref)
            if record is None and kind == "container" and ident:
                record = _docker_probe(docker, kind, name)
        except KeyboardInterrupt:
            if signal.SIGINT not in interrupted:
                interrupted.append(signal.SIGINT)
            continue
        except BackupError as exc:
            residue.append("%s:%s:%s" % (kind, name, exc.code))
            return
        if record is None:
            return
        if not _owned_by_run(record, run_id):
            residue.append("%s:%s:not-owned" % (kind, name))
            return
        if kind == "container":
            ident = record.get("Id") or record.get("ID") or ""
            if not ident:
                residue.append("container:%s:no-id" % name)
                return
            argv = ["rm", "-f", "-v", ident]
            probe_ref = ident
        else:
            argv = ["volume", "rm", "-f", name]
            probe_ref = name
        removed_call = _docker_call(docker, argv, interrupted)
        if removed_call is None:
            continue
        if _confirm_absent(docker, kind, probe_ref, interrupted):
            removed.append(name)
            return
    residue.append("%s:%s" % (kind, name))


def _cleanup_work(work_child, residue, interrupted):
    if work_child is None:
        return
    path = Path(work_child)
    for _attempt in (1, 2):
        try:
            if path.is_symlink():
                residue.append("work:%s:symlink" % path)
                return
            if path.exists():
                shutil.rmtree(path)
            if path.exists():
                residue.append("work:%s" % path)
            return
        except KeyboardInterrupt:
            if signal.SIGINT not in interrupted:
                interrupted.append(signal.SIGINT)
            continue
        except OSError as exc:
            residue.append("work:%s:%s" % (path, exc))
            return
    if path.exists():
        residue.append("work:%s" % path)


def _trial_cleanup(docker, owned, work_child, run_id):
    """Remove only resources this run labeled, then require confirmed absence."""
    removed = []
    residue = []
    interrupted = []
    for kind, name, ident in reversed(owned):
        _cleanup_owned(docker, kind, name, ident, run_id, removed, residue, interrupted)
    _cleanup_work(work_child, residue, interrupted)
    return removed, residue, interrupted


def _propagate_trial_interrupt(failure, interrupted):
    if isinstance(failure, KeyboardInterrupt) or signal.SIGINT in interrupted:
        if failure is not None and not isinstance(failure, KeyboardInterrupt):
            raise KeyboardInterrupt("trial cleanup was interrupted") from failure
        raise KeyboardInterrupt("operator cancelled")
    if isinstance(failure, _TrialSignal):
        raise SystemExit(128 + int(failure.signum))
    for signum in interrupted:
        raise SystemExit(128 + int(signum))
    if failure is not None:
        raise failure


TRIAL_CONTENT_SQL = (
    "SELECT ((SELECT count(*) FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') + "
    "(SELECT count(*) FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'))::text"
)


TRIAL_ROLE_LIMIT = 256


TRIAL_READY_ATTEMPTS = 120


class TrialContainerPg:
    """The disposable PostgreSQL of an unbound trial, reached through `docker exec`."""

    def __init__(self, docker, container):
        self.docker = docker
        self.container = str(container)

    def _exec(self, *argv, **kwargs):
        flags = ["-i"] if kwargs else []
        return _docker_run(self.docker, ["exec"] + flags + [self.container] + list(argv), **kwargs)

    def wait_ready(self):
        # The image's setup server listens on the socket only, so ask over TCP.
        detail = ""
        for _attempt in range(TRIAL_READY_ATTEMPTS):
            rc, out, err = self._exec("pg_isready", "-h", "127.0.0.1", "-U", "postgres")
            if rc == 0:
                return True
            detail = (err or out or "").strip()
            time.sleep(READY_SLEEP_SECONDS)
        raise BackupError("TRIAL_START_FAILED", "the trial PostgreSQL did not become ready: %s" % detail)

    def scalars(self, database, sql):
        rc, out, err = self._exec("psql", "-X", "-U", "postgres", "-d", database, "-tAc", sql)
        if rc != 0:
            raise BackupError("TRIAL_DATABASE_UNREADABLE", "cannot read %s: %s" % (database, (err or "").strip()))
        return [line for line in (out or "").splitlines() if line]

    def exists(self, database):
        names = self.scalars("postgres", "SELECT datname FROM pg_catalog.pg_database")
        return database in names

    def create(self, database):
        rc, _out, err = self._exec("createdb", "-U", "postgres", "-T", "template0", "--", database)
        if rc != 0:
            raise BackupError("TRIAL_DATABASE_LOAD_FAILED", "cannot create %s: %s" % (database, (err or "").strip()))

    def drop(self, database):
        raise BackupError("TRIAL_CLEANUP_FAILED", "the disposable trial server is removed as a whole")

    def load(self, database, dump, custom):
        """Load one dump. Owners and grantees it names are created on demand."""
        if custom:
            argv = ["pg_restore", "-U", "postgres", "-d", database, "--exit-on-error", "--single-transaction"]
        else:
            argv = ["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "--single-transaction",
                    "-U", "postgres", "-d", database, "-o", "/dev/null"]
        for _attempt in range(TRIAL_ROLE_LIMIT):
            with open(dump, "rb") as handle:
                rc, _out, err = self._exec(*argv, input=handle)
            if rc == 0:
                return
            missing = re.search(r'role "((?:[^"]|"")+)" does not exist', err or "")
            if missing is None:
                break
            rc, _out, err = self._exec("createuser", "-U", "postgres", "--no-login", "--", missing.group(1).replace('""', '"'))
            if rc != 0:
                break
        raise BackupError("TRIAL_DATABASE_LOAD_FAILED", "loading %s failed: %s" % (database, (err or "").strip()[-2000:]))


class TrialServerPg:
    """The independently provisioned PostgreSQL server of a bound trial."""

    def __init__(self, database_url):
        self.pg = live_pg_from_url(database_url)
        self.created = {}

    def _oid(self, database):
        rows = self.pg.query("SELECT oid::bigint AS oid FROM pg_catalog.pg_database WHERE datname = %s", (database,))
        return rows[0]["oid"] if rows else None

    def scalars(self, database, sql):
        return [line for line in self.pg._clone(database)._run(sql + ";\n").splitlines() if line]

    def exists(self, database):
        return bool(self.pg.query("SELECT datname FROM pg_catalog.pg_database WHERE datname = %s", (database,)))

    def create(self, database):
        self.pg.execute("CREATE DATABASE %s TEMPLATE template0" % quote_pg_ident(database), ())
        self.created[database] = None
        self.created[database] = self._oid(database)

    def drop(self, database):
        """Drop only the database this trial created, identified by its OID."""
        current = self._oid(database)
        if current is None:
            return
        if self.created.get(database) is None or current != self.created[database]:
            raise BackupError("TRIAL_CLEANUP_FAILED", "%s is not the database this trial created" % database)
        self.pg.execute("DROP DATABASE IF EXISTS %s WITH (FORCE)" % quote_pg_ident(database), ())

    def load(self, database, dump, custom):
        run_dump_loader(self.pg._clone(database), database, dump, custom, code="TRIAL_DATABASE_LOAD_FAILED")


def load_trial_databases(server, snapshot, databases, work, created):
    """Load every archived dump into an empty trial database.

    A target that already holds objects is refused before anything is written,
    so what is read afterwards can only come from this archive. A database is
    appended to `created` only after its CREATE succeeded: a failed CREATE may
    mean that another trial owns the name, so it is reported and never dropped.
    """
    recorded = {item["name"]: item for item in snapshot.get("members") or ()}
    missing = [name for name in databases if managed_export_name(name) not in recorded]
    if missing:
        raise BackupError("TRIAL_DATABASE_DUMP_MISSING", "the archive has no dump for %s" % ",".join(missing))
    present = {name: server.exists(name) for name in databases}
    for database in databases:
        if present[database] and server.scalars(database, TRIAL_CONTENT_SQL) != ["0"]:
            raise BackupError("TRIAL_TARGET_NOT_EMPTY", "trial database %s already holds objects" % database)
    loaded = {}
    dump = Path(work) / "trial-dump"
    for database in databases:
        if not present[database]:
            try:
                server.create(database)
            except Exception as exc:
                raise BackupError(
                    "TRIAL_DATABASE_LOAD_FAILED",
                    "cannot create trial database %s; a database of that name was left in place: %s" % (database, exc),
                ) from exc
            created.append(database)
        name = managed_export_name(database)
        digest = extract_archive_member(snapshot["path"], name, dump)
        try:
            if digest != recorded[name]["sha256"]:
                raise BackupError("ARCHIVE_REPLACED", "the dump of %s changed after verification" % database)
            with open(dump, "rb") as handle:
                custom = handle.read(5) == b"PGDMP"
            server.load(database, dump, custom)
        finally:
            dump.unlink()
        if server.scalars(database, TRIAL_CONTENT_SQL) == ["0"]:
            raise BackupError("TRIAL_DATABASE_LOAD_FAILED", "the dump of %s created no objects" % database)
        loaded[database] = digest
    return loaded


def extract_archive_member(archive_path, name, dest):
    """Stream one member into a new private file and return its sha256."""
    digest = hashlib.sha256()
    with tarfile.open(archive_path, "r:gz") as archive, archive.extractfile(name) as source:
        handle = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL, ARCHIVE_MODE)
        with os.fdopen(handle, "wb") as out:
            for block in iter(lambda: source.read(STREAM_CHUNK), b""):
                digest.update(block)
                out.write(block)
    return digest.hexdigest()


def require_loaded_vault(server, snapshot, databases, expected):
    """The loaded rows must reproduce the source digest, and the unseal key must be archived."""
    try:
        observed = read_vault_state(server.scalars, databases)
    except BackupError as exc:
        raise BackupError("VAULT_UNREADABLE", "the loaded Vault rows cannot be read: %s" % exc) from exc
    if observed != expected:
        raise BackupError("VAULT_UNREADABLE", "the loaded Vault rows do not match the state recorded at backup time")
    keys = [item["name"] for item in snapshot.get("members") or () if item["name"].split("/")[-1] == VAULT_KEY_NAME]
    for name in keys:
        with tarfile.open(snapshot["path"], "r:gz") as archive, archive.extractfile(name) as source:
            try:
                document = json.loads(source.read(VAULT_KEY_LIMIT + 1).decode("utf-8"))
            except ValueError:
                continue
        if isinstance(document, dict) and document.get("secret_shares"):
            return observed
    raise BackupError("VAULT_UNREADABLE", "the archive holds no usable %s, so its Vault cannot be unsealed" % VAULT_KEY_NAME)


VAULT_KEY_LIMIT = 1024 * 1024


def trial_restore(docker, *, work_root, archive=None, image=None, vault_probe=None, interrupt=None, token=None,
                  live_services=None):
    """Unbound trial restore core.

    Every archived dump is loaded into a pinned, network-less PostgreSQL on a
    fresh volume, and the Vault rows are read back from it. Cleanup covers the
    whole trial, including a create that fails after the resource exists.
    """
    if archive is None:
        raise BackupError("TRIAL_ARCHIVE_REQUIRED", "trial restore requires a verified unbound archive")
    record = verify_archive(archive)
    assert_bundle_kind(record)
    if record.get("identity") is None:
        raise BackupError("TRIAL_IDENTITY_UNKNOWN", "trial restore requires a known unbound identity document")
    verdict = archive_integrity_classification(record.get("identity"))
    if verdict["classification"] == ARCHIVE_INTEGRITY_ONLY:
        raise BackupError("TRIAL_BOUND_ARCHIVE", "DL-46 trial restore accepts only an unbound archive")
    if verdict["classification"] != "ARCHIVE_INTEGRITY":
        raise BackupError("TRIAL_IDENTITY_UNKNOWN", "trial restore requires a known unbound identity document")
    marker = record.get("vault_marker")
    if not isinstance(marker, str) or marker == "":
        raise BackupError("VAULT_VALUE_ABSENT", "the unbound archive carries no known Vault value")
    if not marker.startswith(VAULT_STATE_PREFIX):
        raise BackupError("VAULT_VALUE_ABSENT", "the archived Vault marker does not describe any stored Vault state")
    expected = marker
    databases = sorted(record["identity"].get("databases") or {})
    if not databases:
        raise BackupError("TRIAL_IDENTITY_UNKNOWN", "the archive identity names no database")
    image = require_pinned_images({"postgres": image} if image else None, service="postgres")["postgres"]
    root = Path(work_root)
    if root.is_symlink():
        raise BackupError("UNSAFE_PATH", "trial work root must not be a symlink")
    if root.exists():
        if not root.is_dir():
            raise BackupError("UNSAFE_PATH", "trial work root is not a directory")
        preserved_mode = mode_of(root)
    else:
        root.mkdir(parents=True, exist_ok=False)
        os.chmod(root, PRIVATE_DIR_MODE)
        preserved_mode = mode_of(root)
    token = token or secrets.token_hex(8)
    run_id = token
    volume = "dltest-trial-%s-data" % token
    container = "dltest-trial-%s-core" % token
    if volume == LIVE_DATA_VOLUME:
        raise BackupError("TRIAL_LIVE_VOLUME", "trial restore must not mount the live data volume")
    child = root / ("dltest-trial-%s" % token)
    if child.exists() or child.is_symlink():
        raise BackupError("TRIAL_NAME_COLLISION", "trial work directory already exists: %s" % child)
    live_services = _resolve_live_services(docker, live_services)
    before = _live_surface_digest(docker, live_services)
    _require_trial_absent(docker, "volume", volume)
    _require_trial_absent(docker, "container", container)
    os.mkdir(child, PRIVATE_DIR_MODE)
    owned = []
    result = {
        "work_root": str(child),
        "volume": volume,
        "container": container,
        "vault_readable": False,
        "vault_value": None,
        "rollback_proven": False,
        "live_digest_before": before,
        "live_digest_after": None,
        "live_untouched": False,
        "removed": [],
        "archive_sha256": record["sha256"],
        "run_id": run_id,
    }
    failure = None
    label = "%s=%s" % (TRIAL_RUN_LABEL, run_id)
    with _SignalFence() as fence:
        try:
            owned.append(("volume", volume, volume))
            rc, out, err = docker.run(["volume", "create", "--label", label, volume])
            _raise_if_signaled(fence)
            if rc != 0:
                raise BackupError("TRIAL_VOLUME_FAILED", "cannot create the trial volume: %s" % (err or "").strip())
            volume_record = _docker_probe(docker, "volume", volume)
            _raise_if_signaled(fence)
            if volume_record is None or not _owned_by_run(volume_record, run_id):
                raise BackupError("TRIAL_NAME_COLLISION", "refusing to adopt volume %s" % volume)
            argv = [
                "run", "-d", "--pull", "never", "--name", container, "--label", label, "--network", "none",
                "-v", "%s:%s" % (volume, PG_DATA_MOUNT),
                "-e", "POSTGRES_HOST_AUTH_METHOD=trust",
                image,
            ]
            if LIVE_DATA_VOLUME in argv or any(LIVE_DATA_VOLUME in str(part) for part in argv):
                raise BackupError("TRIAL_LIVE_VOLUME", "trial restore must not mount the live data volume")
            owned.append(("container", container, None))
            rc, out, err = docker.run(argv)
            _raise_if_signaled(fence)
            container_record = _docker_probe(docker, "container", container)
            _raise_if_signaled(fence)
            if container_record is not None and _owned_by_run(container_record, run_id):
                container_id = container_record.get("Id") or container_record.get("ID")
                if container_id:
                    owned[-1] = ("container", container, container_id)
            if rc != 0:
                raise BackupError("TRIAL_START_FAILED", "cannot start the trial stack: %s" % (err or "").strip())
            if container_record is None or not _owned_by_run(container_record, run_id):
                raise BackupError("TRIAL_NAME_COLLISION", "refusing to adopt container %s" % container)
            container_id = container_record.get("Id") or container_record.get("ID")
            if not container_id:
                raise BackupError("TRIAL_DOCKER_UNAVAILABLE", "trial container %s has no id" % container)
            _require_trial_data_mount(container_record, volume, PG_DATA_MOUNT)
            server = TrialContainerPg(docker, container_id)
            server.wait_ready()
            _raise_if_signaled(fence)
            snapshot = _snapshot_verified_archive(record, child)
            result["databases"] = load_trial_databases(server, snapshot, databases, child, [])
            _raise_if_signaled(fence)
            require_loaded_vault(server, snapshot, databases, expected)
            if vault_probe is not None:
                probe_rc, probe_out = vault_probe(container_id)
                if probe_rc != 0 or probe_out != expected:
                    raise BackupError("VAULT_UNREADABLE", "restored Vault value is absent, sealed or unreadable")
            _raise_if_signaled(fence)
            result["vault_readable"] = True
            result["vault_value"] = expected
            if interrupt is not None:
                interrupt()
        except BaseException as exc:
            failure = exc
        for signum in fence.pending:
            if failure is None:
                if signum == signal.SIGINT:
                    failure = KeyboardInterrupt("operator cancelled")
                else:
                    failure = _TrialSignal(signum)
        removed, residue, interrupted = _trial_cleanup(docker, owned, child, run_id)
        for signum in fence.pending:
            if signum not in interrupted:
                interrupted.append(signum)
    result["removed"] = removed
    try:
        after = _live_surface_digest(docker, live_services)
    except BackupError as exc:
        after = None
        residue.append("live-digest:%s" % exc.code)
    result["live_digest_after"] = after
    result["live_untouched"] = after is not None and before == after
    if after is not None and before != after and failure is None and not residue:
        failure = BackupError("TRIAL_LIVE_CHANGED", "live data changed during the trial restore")
    if mode_of(root) != preserved_mode:
        residue.append("work-root-mode")
    if residue:
        cleanup_error = BackupError(
            "TRIAL_CLEANUP_FAILED",
            "trial cleanup left residue: %s" % ",".join(residue),
        )
        if failure is None:
            raise cleanup_error
        raise cleanup_error from failure
    _propagate_trial_interrupt(failure, interrupted)
    return result



ARCHIVE_INTEGRITY_LEGACY = "ARCHIVE_INTEGRITY_LEGACY"


def _identity_bytes_from_spec(spec):
    if spec.get("path"):
        return Path(spec["path"]).read_bytes()
    data = spec.get("data")
    if isinstance(data, str):
        return data.encode("utf-8")
    if isinstance(data, (bytes, bytearray)):
        return bytes(data)
    return b""


def _identity_extra_from_members(members, records, extra):
    """Record source identity evidence for both in-memory and path members."""
    extra_map = dict(extra or {})
    for spec, record in zip(members, records):
        if record["name"] != PG_IDENTITY_FILE:
            continue
        extra_map["pg_identity_sha256"] = record["sha256"]
        try:
            document = json.loads(_identity_bytes_from_spec(spec).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, OSError):
            document = None
        if isinstance(document, dict) and isinstance(document.get("databases"), dict):
            databases = document["databases"]
            extra_map["pg_identity_databases"] = sorted(databases)
            extra_map["pg_identity_oids"] = {
                name: (entry or {}).get("oid") if isinstance(entry, dict) else None
                for name, entry in databases.items()
            }
            extra_map["pg_identity_binding"] = bool(document.get("has_mst2_physical_identity_binding"))
    return extra_map


_FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|MERGE|ALTER|DROP|TRUNCATE|CREATE|GRANT|REVOKE|COPY)\b|pg_restore|--clean|psql\s+-f",
    re.I,
)


_PINNED_IMAGE = re.compile(r"^(?:[A-Za-z0-9._/-]+@)?sha256:[0-9a-f]{64}$")


def split_target_server(address, port=None):
    text = str(address or "").strip()
    if not text:
        raise BackupError("MISSING_VALUE", "--trial-restore of a bound archive needs --target-server-address")
    host = text
    parsed_port = None if port in (None, "") else str(port)
    if text.startswith("[") and "]" in text:
        host, _, rest = text[1:].partition("]")
        if rest.startswith(":") and parsed_port is None:
            parsed_port = rest[1:]
    elif text.count(":") == 1:
        host, parsed_port_from_addr = text.split(":", 1)
        if parsed_port is None:
            parsed_port = parsed_port_from_addr
    if parsed_port is None:
        parsed_port = "5432"
    if not host or not str(parsed_port).isdigit():
        raise BackupError("MISSING_VALUE", "--target-server-address needs host:port")
    return host, str(parsed_port)


def _dsn_endpoint(dsn):
    """(host, port) of one postgres URL. A keyword DSN cannot prove isolation."""
    text = str(dsn or "").strip()
    if not text:
        raise BackupError("MISSING_VALUE", "bound trial restore needs a trial database URL on fd 3")
    if "://" not in text:
        raise BackupError(
            "TRIAL_TARGET_NOT_ISOLATED",
            "the trial database URL must be a postgres URL so its endpoint can be compared",
        )
    parts = urllib.parse.urlsplit(text)
    if parts.scheme not in _TRIAL_DSN_SCHEMES:
        raise BackupError("TRIAL_TARGET_NOT_ISOLATED", "the trial database URL is not a postgres URL")
    host = str(parts.hostname or "").strip().lower()
    if not host:
        raise BackupError("TRIAL_TARGET_NOT_ISOLATED", "the trial database URL carries no host")
    try:
        port = int(parts.port or 5432)
    except ValueError as exc:
        raise BackupError("TRIAL_TARGET_NOT_ISOLATED", "the trial database URL carries an invalid port") from exc
    return host, port


def _source_endpoints(drivers, observed_addresses=()):
    """Every endpoint and address that belongs to the live source instance."""
    drivers = drivers or {}
    endpoints = set()
    candidates = [drivers.get("pg_dsn"), drivers.get("database_url"), os.environ.get("MEGA_BACKUP_PG_DSN")]
    pg = drivers.get("pg")
    for attr in ("dsn", "url"):
        value = getattr(pg, attr, None)
        if value:
            candidates.append(value)
    for candidate in candidates:
        if not candidate:
            continue
        try:
            endpoints.add(_dsn_endpoint(candidate))
        except BackupError:
            continue
    addresses = set()
    for address in observed_addresses or ():
        text = str(address or "").strip().lower()
        if not text:
            continue
        host, _, port = text.partition(":")
        addresses.add(host)
        if port.isdigit():
            endpoints.add((host, int(port)))
    return endpoints, addresses


def trial_target_endpoint(drivers, *, observed_addresses=()):
    """AC5: the bound trial needs its own independently provisioned PostgreSQL.

    The trial database URL is mandatory (no fallback to the backup DSN) and must
    not be the live source endpoint or the address the archive catalogue names as
    its own server.
    """
    drivers = drivers or {}
    url = str(drivers.get("trial_database_url") or "").strip()
    endpoint = _dsn_endpoint(url)
    endpoints, addresses = _source_endpoints(drivers, observed_addresses)
    if endpoint in endpoints or endpoint[0] in addresses:
        raise BackupError(
            "TRIAL_TARGET_NOT_ISOLATED",
            "the trial database URL %s:%d resolves to the live source instance" % endpoint,
        )
    return {"url": url, "host": endpoint[0], "port": endpoint[1]}


def trial_image_id(drivers, *, required=False):
    drivers = drivers or {}
    image = drivers.get("trial_image") or drivers.get("image_id") or ""
    image = str(image).strip()
    if not image or image == TRIAL_IMAGE_PLACEHOLDER:
        if required:
            raise BackupError(
                "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
                "bound trial restore requires a pinned trial image id",
            )
        return TRIAL_IMAGE_PLACEHOLDER
    if required and not _PINNED_IMAGE.match(image) and not drivers.get("allow_unpinned_trial_image"):
        raise BackupError("TRIAL_IMAGE_NOT_FIXED", "trial image must be a sha256 digest pin")
    return image


def assert_trial_command_safe(argv):
    parts = [str(part) for part in argv]
    joined = " ".join(parts)
    if "catalog-restore" in parts or "catalog-restore" in joined:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "catalog-restore is not a frozen trial command")
    if "psql" in parts and "-f" in parts:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "direct SQL file execution is forbidden")
    if _FORBIDDEN_SQL.search(joined):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "backup verify refuses direct catalogue SQL")
    if "psql" in parts and "-c" in parts:
        sql = parts[parts.index("-c") + 1] if parts.index("-c") + 1 < len(parts) else ""
        if not _oracle_sql_allowed(sql):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle rejected an unknown catalogue query")
    return True


def _oracle_sql_allowed(sql):
    text = " ".join(str(sql or "").split())
    if text in SQL_CATALOG_ORACLE_QUERIES:
        return True
    return bool(re.fullmatch(
        r"SELECT database_oid, database_name, core_schema_oid, core_schema, server_address, server_port "
        r"FROM \"?[A-Za-z_][A-Za-z0-9_]*\"?\.mst2_metadata_namespace WHERE singleton = 1",
        text,
    ))


def _remove_probe_container(docker, name, *, cause):
    """Verified removal of the probe container; a missing container is success."""
    try:
        _docker_run(docker, ["rm", "-f", str(name)])
    except BackupError:
        pass
    try:
        record = _docker_probe(docker, "container", str(name))
    except BackupError as exc:
        raise BackupError(
            "TRIAL_CLEANUP_FAILED",
            "cannot verify removal of the rebind probe container %s: %s" % (name, exc.message),
        ) from cause
    if record is not None:
        raise BackupError(
            "TRIAL_CLEANUP_FAILED",
            "rebind probe container %s survived cleanup" % name,
        ) from cause
    return True


def probe_rebind_primitive(docker, image_id, *, timeout=REBIND_PROBE_TIMEOUT, run_id=None):
    """Probe the target trial image offline with an owned container identity."""
    probe_name = "%s%s" % (REBIND_PROBE_PREFIX, secrets.token_hex(6))
    label = "%s=%s" % (TRIAL_RUN_LABEL, str(run_id or probe_name))
    argv = [
        "run", "--name", probe_name, "--label", label, "--rm", "--pull", "never", "--network", "none",
        "--entrypoint", "mega2", str(image_id), "service", "rebind-storage-identity", "--help",
    ]
    assert_trial_command_safe(argv)
    try:
        rc, out, err = _docker_run(docker, argv, timeout=timeout)
    except BaseException as exc:
        # A timed-out client does not prove the daemon-side container exited.
        _remove_probe_container(docker, probe_name, cause=exc)
        if isinstance(exc, BackupError) and exc.code in ("BACKUP_DOCKER_TIMEOUT", "BACKUP_DOCKER_FAILED"):
            raise BackupError(
                "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
                "the rebind capability probe could not be completed: %s" % exc.message,
            ) from exc
        raise
    text = "%s\n%s" % (out or "", err or "")
    missing = [flag for flag in REBIND_REQUIRED_FLAGS if flag not in text]
    if rc != 0 or "rebind-storage-identity" not in text or missing:
        raise BackupError(
            "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
            "target image does not provide the DEP-DL-07 rebind primitive",
        )
    return {
        "argv": ["docker"] + argv,
        "supported": True,
        "image_id": str(image_id),
        "flags": list(REBIND_REQUIRED_FLAGS),
        "probe_container": probe_name,
    }


def _parse_rebind_document(rc, out, err):
    if rc == 22:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebind reported a physical identity mismatch")
    if rc == 23:
        raise BackupError("REBIND_PRECONDITION_FAILED", "rebind precondition failed")
    if rc != 0:
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind refused: %s" % (err or "").strip())
    text = (out or "").strip()
    if not text:
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind returned an empty summary")
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind returned malformed JSON")
    if not isinstance(document, dict):
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind summary is not a JSON object")
    return document


def _oid_token_present(text, oid):
    if oid is None:
        return False
    return re.search(r"(?<![0-9])%s(?![0-9])" % re.escape(str(int(oid))), str(text or "")) is not None


def _as_oracle_oid(value):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def install_trial_dsn(docker, container_id, work_child, database_url):
    if not database_url:
        raise BackupError("MISSING_VALUE", "bound trial restore needs a trial database URL on fd 3")
    path = Path(work_child) / "trial.dsn"
    path.write_text(str(database_url).rstrip("\n") + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    argv = ["cp", str(path), "%s:%s" % (container_id, TRIAL_DSN_CONTAINER_PATH)]
    rc, out, err = _docker_run(docker, argv)
    if rc != 0:
        raise BackupError("IDENTITY_REBIND_FAILED", "cannot install the trial database URL: %s" % (err or "").strip())
    return TRIAL_DSN_CONTAINER_PATH


def rebind_storage_identity(
    docker,
    identity_document,
    *,
    target_server_address,
    target_server_port,
    container,
    database_url_fd=3,
    mode="rebind",
):
    """Run the audited primitive inside the isolated trial container."""
    if mode not in ("rebind", "verify-only"):
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind mode must be rebind or verify-only")
    if not container:
        raise BackupError("TRIAL_SCOPE", "rebind is limited to the isolated trial stack")
    host, port = split_target_server(target_server_address, target_server_port)
    expected = json.dumps(identity_document, sort_keys=True, separators=(",", ":"))
    inner = " ".join([
        "exec 3<%s;" % TRIAL_DSN_CONTAINER_PATH,
        "exec mega2 service rebind-storage-identity",
        "--database-url-fd", str(database_url_fd),
        "--target-server-address", shlex.quote(host),
        "--target-server-port", shlex.quote(str(port)),
        "--expected-identity-json", shlex.quote(expected),
        "--mode", shlex.quote(mode),
    ])
    argv = ["exec", str(container), "sh", "-c", inner]
    assert_trial_command_safe(argv)
    rc, out, err = _docker_run(docker, argv)
    document = _parse_rebind_document(rc, out, err)
    return {
        "argv": argv,
        "target_server_address": host,
        "target_server_port": str(port),
        "container": container,
        "mode": mode,
        "document": document,
    }


def _oracle_sql_kind(sql):
    """Classify one frozen oracle query. `pg_namespace` SQL also names `to_regclass`."""
    text = str(sql or "")
    if "pg_get_functiondef" in text:
        return "functiondef"
    if "pg_namespace" in text:
        return "namespace"
    if "pg_database" in text:
        return "database"
    if "to_regclass" in text:
        return "regclass"
    if "mst2_metadata_namespace" in text and "FROM" in text:
        return "row"
    return None


def _parse_oracle_text_row(sql, text):
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    kind = _oracle_sql_kind(sql)
    if kind == "regclass":
        return {"namespace": line or None}
    if kind == "database":
        oid, _, datname = line.partition("|")
        return {"oid": _as_oracle_oid(oid), "datname": datname or None}
    if kind == "namespace":
        oid, _, nspname = line.partition("|")
        return {"oid": _as_oracle_oid(oid), "nspname": nspname or None}
    if kind == "functiondef":
        return {"functiondef": text}
    if kind == "row":
        parts = line.split("|")
        while len(parts) < 6:
            parts.append("")
        return {
            "database_oid": _as_oracle_oid(parts[0]),
            "database_name": parts[1] or None,
            "core_schema_oid": _as_oracle_oid(parts[2]),
            "core_schema": parts[3] or None,
            "server_address": parts[4] or None,
            "server_port": _as_oracle_oid(parts[5]) if parts[5] else None,
        }
    raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "unknown SQL Catalog Oracle row")


class TrialSqlCatalog:
    """SQL Catalog Oracle bound to the one trial database URL.

    The host PostgreSQL client opens the same URL the trial container received on
    fd 3, so the oracle reads exactly the database the primitive rewrites.
    """

    def __init__(self, database_url):
        self.database_url = str(database_url)

    def query(self, sql, params=(), database=None):
        kind = _oracle_sql_kind(sql)
        if kind is None:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "unknown SQL Catalog Oracle query")
        rows = _DsnPg(self.database_url, database).query(sql, params)
        row = rows[0] if rows else None
        if row is None and kind == "namespace":
            # The join has no row exactly when the relation is absent. The caller
            # still refuses this for a database the archive records as bound.
            return [{"oid": None, "nspname": None}]
        if row is None:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle returned no catalogue row")
        if kind == "functiondef":
            return [{"functiondef": row.get("pg_get_functiondef")}]
        values = "|".join("" if value is None else str(value) for value in row.values())
        return [_parse_oracle_text_row(sql, values)]


def _catalog_query(catalog, sql, database=None):
    if catalog is None or not hasattr(catalog, "query"):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle is not available")
    try:
        rows = catalog.query(sql, (), database=database)
    except TypeError:
        rows = catalog.query(sql, ())
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle returned no catalogue row")
    return rows[0]


def read_sql_catalog_oracle(catalog, database):
    """Read the frozen SQL Catalog Oracle queries from one trial database."""
    observed = {}
    for sql in SQL_CATALOG_ORACLE_QUERIES:
        observed[sql] = _catalog_query(catalog, sql, database)
    namespace = observed[SQL_CATALOG_ORACLE_QUERIES[0]].get("namespace")
    database_row = observed[SQL_CATALOG_ORACLE_QUERIES[1]]
    schema = observed[SQL_CATALOG_ORACLE_QUERIES[2]]
    functiondef = observed[SQL_CATALOG_ORACLE_QUERIES[3]].get("functiondef")
    nspname = schema.get("nspname")
    if bool(namespace) != bool(nspname):
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH", "the namespace relation of %s has no readable schema" % database,
        )
    namespace_row = {}
    if namespace and nspname:
        quoted = '"%s"' % str(nspname).replace('"', "")
        namespace_row = _catalog_query(catalog, _SQL_NAMESPACE_ROW % quoted, database)
    return {
        "database": database,
        "namespace": namespace,
        "database_oid": database_row.get("oid"),
        "datname": database_row.get("datname"),
        "namespace_oid": schema.get("oid"),
        "nspname": nspname,
        "functiondef": functiondef,
        "namespace_database_oid": namespace_row.get("database_oid"),
        "namespace_database_name": namespace_row.get("database_name"),
        "core_schema_oid": namespace_row.get("core_schema_oid"),
        "core_schema": namespace_row.get("core_schema"),
        "server_address": namespace_row.get("server_address"),
        "server_port": namespace_row.get("server_port"),
        "queries": list(SQL_CATALOG_ORACLE_QUERIES),
    }


def compare_trial_archive_origin(identity, observed):
    """AC4: the restored trial database must still carry the archived binding row.

    Before any rebind, a bound archive database must expose its namespace table
    under the archived database name with the archived `database_oid` still
    recorded. An unbound archive database must expose neither the namespace nor
    `mst2_route_scope_valid(text)`.
    """
    identity = identity or {}
    database = observed.get("database") or observed.get("datname")
    entry = (identity.get("databases") or {}).get(database) or {}
    functiondef = str(observed.get("functiondef") or "").strip()
    if not bool(entry.get("has_mst2_physical_identity_binding")):
        if observed.get("namespace") or functiondef:
            raise BackupError(
                "PG_IDENTITY_METADATA_MISMATCH",
                "archive marks %s unbound but the trial catalogue carries a binding" % database,
            )
        return True
    if not observed.get("namespace"):
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "restored trial database %s does not carry mst2_metadata_namespace" % database,
        )
    archived_name = entry.get("datname") or database
    if observed.get("namespace_database_name") not in (None, database, archived_name):
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "restored trial database name does not match the archive identity",
        )
    archived_oid = _as_oracle_oid(entry.get("oid"))
    recorded = _as_oracle_oid(observed.get("namespace_database_oid"))
    if archived_oid is None or recorded is None or recorded != archived_oid:
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "restored catalogue does not name the archived database oid",
        )
    return True


def compare_sql_catalog_oracle(identity, observed, *, rebound=False, target_address=None, target_port=None):
    """Compare one database catalogue with the archive identity evidence."""
    identity = identity or {}
    database = observed.get("database") or observed.get("datname")
    entry = (identity.get("databases") or {}).get(database) or {}
    bound = bool(entry.get("has_mst2_physical_identity_binding"))
    namespace = observed.get("namespace")
    functiondef = str(observed.get("functiondef") or "")
    if bound and not namespace:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "bound archive catalogue has no mst2_metadata_namespace")
    if (not bound) and namespace:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "catalogue binding disagrees with the archive identity")
    if (not bound) and functiondef.strip():
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "catalogue binding disagrees with the archive identity: unbound database defines the function",
        )
    if observed.get("datname") != (entry.get("datname") or database):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "catalogue datname does not match the archive identity")
    if not bound:
        return True
    nspname = observed.get("nspname")
    namespace_oid = _as_oracle_oid(observed.get("namespace_oid"))
    if not nspname or namespace_oid is None:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "catalogue namespace oid is missing")
    core_oid = _as_oracle_oid(observed.get("core_schema_oid"))
    if core_oid is None:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "catalogue core schema oid is missing")
    if core_oid != namespace_oid:
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "stored core_schema_oid is not the live owning schema oid",
        )
    live_oid = _as_oracle_oid(observed.get("database_oid"))
    recorded_oid = _as_oracle_oid(observed.get("namespace_database_oid"))
    if live_oid is None or recorded_oid is None or live_oid != recorded_oid:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "namespace database oid does not match the live database oid")
    if observed.get("namespace_database_name") not in (None, database, entry.get("datname")):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "namespace database name does not match the archive identity")
    signature = re.search(
        r"(?<![A-Za-z0-9_])%s\.mst2_route_scope_valid\s*\(\s*text\s*\)" % re.escape(str(nspname)),
        functiondef,
    )
    if signature is None:
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "catalogue function definition is not %s.mst2_route_scope_valid(text)" % nspname,
        )
    if not _oid_token_present(functiondef, core_oid):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebound catalogue function does not name the core schema oid")
    if rebound:
        address = str(observed.get("server_address") or "").strip()
        if not address or (str(target_address or "").strip() and address != str(target_address)):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebound catalogue address does not match the target")
        port = _as_oracle_oid(observed.get("server_port"))
        wanted_port = _as_oracle_oid(target_port)
        if port is None or (wanted_port is not None and port != wanted_port):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebound catalogue port does not match the target")
    return True


def _oracle_fingerprint(observed):
    return (
        observed.get("database_oid"),
        observed.get("namespace_database_oid"),
        observed.get("core_schema_oid"),
        observed.get("namespace_oid"),
        observed.get("nspname"),
        observed.get("server_address"),
        observed.get("server_port"),
        observed.get("functiondef"),
        observed.get("namespace"),
    )


def _owned_work_root(drivers):
    supplied = (drivers or {}).get("work_root")
    if supplied:
        return Path(supplied), False
    root = Path(os.environ.get("TMPDIR") or "/tmp") / ("dltest-trial-root-%s" % secrets.token_hex(4))
    root.mkdir(mode=0o700)
    return root, True


def _cleanup_owned_work_root(root, owned):
    if not owned or root is None:
        return
    path = Path(root)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        raise BackupError("TRIAL_CLEANUP_FAILED", "internal trial work root was not removed")


def _trial_needs_rebind(record):
    identity = record.get("identity")
    evidence = record.get("identity_evidence") or {}
    verdict = archive_integrity_classification(identity, evidence)
    if verdict["classification"] == ARCHIVE_INTEGRITY_ONLY:
        return True
    if verdict["classification"] == ARCHIVE_INTEGRITY_LEGACY:
        return True
    return False


def run_trial_restore(options, record):
    """Bound or unbound `--trial-restore` on an isolated stack."""
    if options.get("dry_run"):
        raise BackupError(
            "TRIAL_DRY_RUN_FORBIDDEN",
            "backup verify --dry-run --trial-restore is refused before any trial resource is created",
        )
    identity = record.get("identity")
    evidence = record.get("identity_evidence") or {}
    verdict = archive_integrity_classification(identity, evidence)
    if identity is None or verdict["classification"] == ARCHIVE_INTEGRITY_UNKNOWN:
        raise BackupError("TRIAL_IDENTITY_UNKNOWN", "trial restore requires a known identity document")
    if verdict["classification"] == ARCHIVE_INTEGRITY_LEGACY:
        raise BackupError("ARCHIVE_INTEGRITY_LEGACY", "trial restore refuses incomplete identity evidence")
    drivers = options.get("drivers") or {}
    docker = drivers.get("docker")
    if docker is None:
        drivers = site_drivers() if not drivers else drivers
        docker = drivers.get("docker")
    if docker is None:
        raise BackupError("BACKUP_DRIVERS_REQUIRED", "trial restore needs a docker driver")
    address = options.get("target_server_address")
    port = options.get("target_server_port")
    if _trial_needs_rebind(record):
        return prove_bound_trial(dict(options, drivers=drivers), record, docker, address)
    live_services = drivers.get("live_services")
    image = load_trial_images(options, service="postgres")["postgres"]
    work, owned_root = _owned_work_root(drivers)
    failure = None
    trial = None
    try:
        trial = trial_restore(
            docker,
            work_root=work,
            archive=record["path"],
            image=image,
            live_services=live_services,
        )
    except BaseException as exc:
        failure = exc
    _cleanup_owned_work_root(work, owned_root)
    if failure is not None:
        raise failure
    if trial is not None and not trial.get("live_untouched"):
        raise BackupError("TRIAL_LIVE_CHANGED", "live data changed during the trial restore")
    result = {
        "trial_restore": True,
        "rollback_proven": False,
        "trial_removed": trial.get("removed"),
        "trial_container": trial.get("container"),
        "trial_container_id": trial.get("container_id"),
        "trial_volume": trial.get("volume"),
        "trial_databases": sorted(trial.get("databases") or {}),
        "classification": verdict["classification"],
        "live_untouched": trial.get("live_untouched"),
    }
    return result



def _site_trial_images():
    raw = os.environ.get("DL_TRIAL_IMAGES")
    if not raw:
        return None
    try:
        images = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    return images


_IMAGE_DIGEST = re.compile(r"^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$")


_LOCAL_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")


_TRIAL_SKIP_MEMBERS = frozenset({"manifest.json", PG_IDENTITY_FILE, VAULT_MARKER_MEMBER})


_TRIAL_B64_CHUNK = STREAM_CHUNK - (STREAM_CHUNK % 3)


TRIAL_HEALTH_POLL_ATTEMPTS = 20


TRIAL_HEALTH_POLL_INTERVAL = 0.25


TRIAL_DATA_MOUNT = "/var/lib/mega2"


TRIAL_NETWORK_MODE = "bridge"


def load_trial_images(options, service="mega2"):
    """Pinned trial images come from drivers, DL_TRIAL_IMAGES, or a pinned trial_image.

    A bound trial runs `mega2`; an unbound one runs only `postgres`. The same
    document may name both, and each trial takes just its own image.
    """
    drivers = (options or {}).get("drivers") or {}
    images = drivers.get("images")
    if images is None:
        images = (options or {}).get("images")
    if images is None:
        raw = os.environ.get("DL_TRIAL_IMAGES")
        if raw:
            try:
                images = json.loads(raw)
            except json.JSONDecodeError:
                raise BackupError("TRIAL_IMAGES_MISSING", "DL_TRIAL_IMAGES is not valid JSON")
    if images is None:
        trial = str(drivers.get("trial_image") or "").strip()
        if service == "mega2" and trial and trial != TRIAL_IMAGE_PLACEHOLDER and _PINNED_IMAGE.match(trial):
            images = {"mega2": trial}
        else:
            raise BackupError(
                "TRIAL_IMAGES_MISSING",
                "trial restore needs a digest-pinned %s image in DL_TRIAL_IMAGES" % service,
            )
    if not isinstance(images, dict):
        raise BackupError("TRIAL_IMAGES_MISSING", "DL_TRIAL_IMAGES must be a JSON object of service images")
    other = "postgres" if service == "mega2" else "mega2"
    return require_pinned_images({key: value for key, value in images.items() if key != other}, service=service)


def require_pinned_images(images, service="mega2"):
    """Trial images must be digest-pinned scalars, not comment suffixes."""
    if not images:
        raise BackupError("TRIAL_IMAGES_MISSING", "no fixed images recorded for the trial stack")
    if not isinstance(images, dict):
        raise BackupError("TRIAL_IMAGES_MISSING", "trial images must be a map of service to image")
    pinned = {}
    for service, image in sorted(images.items()):
        text = str(image or "").strip()
        if "#" in text or not (_IMAGE_DIGEST.match(text) or _LOCAL_IMAGE_ID.match(text)):
            raise BackupError("TRIAL_IMAGE_NOT_FIXED", "%s is not pinned to a digest: %r" % (service, image))
        pinned[str(service)] = text
    if service not in pinned:
        raise BackupError("TRIAL_IMAGES_MISSING", "trial images must pin the %s service" % service)
    if set(pinned) != {service}:
        raise BackupError("TRIAL_IMAGES_MISSING", "the isolated trial stack accepts only the %s service image" % service)
    return pinned


def bound_trial_image(options, pinned):
    """The capability probe and the Compose start use the same validated pin."""
    drivers = (options or {}).get("drivers") or {}
    override = drivers.get("trial_image")
    image_id = pinned["mega2"]
    if override not in (None, "") and str(override) != image_id:
        raise BackupError("TRIAL_IMAGE_NOT_FIXED", "trial_image override does not match the pinned mega2 digest")
    return image_id


def render_trial_compose(images, *, project, volume, network, container, run_id=None):
    """Isolated compose: digest pins, pull never, reachable bridge network."""
    pinned = require_pinned_images(images)
    if not str(project).startswith("dltest-trial-"):
        raise BackupError("TRIAL_SCOPE", "trial compose project must use the dltest-trial- prefix")
    if not str(container).startswith("dltest-trial-"):
        raise BackupError("TRIAL_SCOPE", "trial container must use the dltest-trial- prefix")
    lines = ["name: %s" % project, "services:"]
    for service, image in pinned.items():
        lines.extend([
            "  %s:" % service,
            "    image: \"%s\"" % image,
            "    pull_policy: never",
            "    network_mode: %s" % TRIAL_NETWORK_MODE,
        ])
        if service == "mega2":
            lines.append("    container_name: %s" % container)
        if run_id:
            lines.extend([
                "    labels:",
                "      %s: \"%s\"" % (TRIAL_RUN_LABEL, run_id),
            ])
        lines.extend([
            "    volumes:",
            "      - %s:/var/lib/mega2" % volume,
        ])
    lines.extend([
        "networks:",
        "  %s:" % network,
        "    name: %s" % network,
        "volumes:",
        "  %s:" % volume,
        "    name: %s" % volume,
    ])
    if run_id:
        lines.extend([
            "    labels:",
            "      %s: \"%s\"" % (TRIAL_RUN_LABEL, run_id),
        ])
    lines.append("")
    return "\n".join(lines)


def _yaml_scalar(line):
    text = line.split("#", 1)[0].strip()
    if ":" not in text:
        return None, None
    key, value = text.split(":", 1)
    value = value.strip().strip("\"'")
    return key.strip(), value


def verify_trial_compose(compose_file, images, *, project, container):
    """The started file must pin every service image as a YAML scalar."""
    pinned = require_pinned_images(images)
    path = Path(compose_file)
    if not path.is_file():
        raise BackupError("TRIAL_COMPOSE_MISSING", "no trial compose file at %s" % path)
    text = path.read_text(encoding="utf-8")
    services = {}
    current = None
    in_services = False
    for raw in text.splitlines():
        if raw.startswith("services:"):
            in_services = True
            continue
        if in_services and raw and not raw.startswith(" ") and not raw.startswith("\t"):
            in_services = False
            current = None
        if not in_services:
            continue
        if raw.startswith("  ") and not raw.startswith("    ") and raw.strip().endswith(":"):
            current = raw.strip()[:-1]
            services[current] = {}
            continue
        if current is None:
            continue
        key, value = _yaml_scalar(raw)
        if key in ("image", "pull_policy", "network_mode", "container_name") and value is not None:
            services[current][key] = value
    if sorted(services) != sorted(pinned):
        raise BackupError("TRIAL_IMAGE_NOT_FIXED", "trial compose services do not match the pinned image map")
    for service, image in pinned.items():
        entry = services.get(service) or {}
        if entry.get("image") != image:
            raise BackupError("TRIAL_IMAGE_NOT_FIXED", "compose does not start the pinned image for %s" % service)
        if entry.get("pull_policy") != "never" or entry.get("network_mode") != TRIAL_NETWORK_MODE:
            raise BackupError(
                "TRIAL_PULL_POLICY",
                "trial compose must use pull never on a network that can reach the trial PostgreSQL",
            )
        if service == "mega2" and entry.get("container_name") != container:
            raise BackupError("TRIAL_SCOPE", "trial compose container_name does not match the owned container")
    if "build:" in text:
        raise BackupError("TRIAL_PULL_POLICY", "trial compose must not build")
    if ("name: %s" % project) not in text:
        raise BackupError("TRIAL_SCOPE", "trial compose project does not match %s" % project)
    if LIVE_DATA_VOLUME in text:
        raise BackupError("TRIAL_LIVE_VOLUME", "trial restore must not mount the live data volume")
    if "network_mode: none" in text or "internal: true" in text:
        raise BackupError(
            "TRIAL_PULL_POLICY",
            "trial compose must stay on a reachable network so the fd-3 rebind can open the trial database",
        )
    return text


def trial_stack_argv(images, *, project, compose_file, container, pull="never"):
    if pull != "never":
        raise BackupError("TRIAL_PULL_POLICY", "the trial stack must start with --pull never")
    verify_trial_compose(compose_file, images, project=project, container=container)
    return ["compose", "-p", project, "-f", str(compose_file), "up", "-d", "--pull", pull]


def resolve_trial_container(docker, *, project, compose_file, expected, run_id=None):
    """Resolve the Compose service container and bind the Compose id to the inspected id."""
    argv = ["compose", "-p", project, "-f", str(compose_file), "ps", "-q", "mega2"]
    rc, out, err = _docker_run(docker, argv)
    reported = (out or "").strip().splitlines()[0].strip() if (out or "").strip() else ""
    if rc != 0 or not reported:
        raise BackupError("TRIAL_CONTAINER_MISSING", "compose did not report the trial mega2 container")
    record = _docker_probe(docker, "container", expected)
    if record is None:
        raise BackupError("TRIAL_CONTAINER_MISSING", "trial container %s is not the Compose service" % expected)
    ident = str(record.get("Id") or record.get("ID") or "")
    name = str(record.get("Name") or "").lstrip("/")
    if reported not in {expected, ident, name}:
        named = _docker_probe(docker, "container", reported)
        if named is None:
            raise BackupError("TRIAL_CONTAINER_MISSING", "compose container %s is not %s" % (reported, expected))
        named_ident = str(named.get("Id") or named.get("ID") or "")
        if named_ident != ident:
            raise BackupError("TRIAL_CONTAINER_MISSING", "compose container %s is not %s" % (reported, expected))
    if run_id is not None and not _owned_by_run(record, run_id):
        raise BackupError("TRIAL_NAME_COLLISION", "refusing to adopt container %s" % expected)
    if not ident:
        raise BackupError("TRIAL_DOCKER_UNAVAILABLE", "trial container %s has no id" % expected)
    return ident


def _trial_mount_targets(record):
    targets = []
    mounts = record.get("Mounts")
    if isinstance(mounts, list):
        for item in mounts:
            if isinstance(item, dict):
                targets.append((
                    str(item.get("Name") or item.get("Source") or ""),
                    str(item.get("Destination") or item.get("Target") or ""),
                ))
    return targets


def require_trial_running(docker, container, *, volume=None, run_id=None,
                          attempts=TRIAL_HEALTH_POLL_ATTEMPTS, sleep=time.sleep):
    """Each start must leave the owned trial container running, healthy and mounted."""
    limit = max(1, int(attempts))
    record = None
    for attempt in range(limit):
        record = _docker_probe(docker, "container", container)
        if record is None:
            raise BackupError("TRIAL_START_FAILED", "trial container %s is not present after start" % container)
        state = record.get("State")
        if not isinstance(state, dict) or state.get("Running") is not True:
            raise BackupError("TRIAL_START_FAILED", "trial container %s is not running" % container)
        if "Health" in state and state.get("Health") is not None:
            block = state.get("Health")
            if not isinstance(block, dict):
                raise BackupError("TRIAL_START_FAILED", "trial container %s health evidence is malformed" % container)
            health = block.get("Status")
            if health not in (None, "", "healthy", "starting"):
                raise BackupError("TRIAL_START_FAILED", "trial container %s is not healthy" % container)
            if health == "starting":
                if attempt + 1 >= limit:
                    raise BackupError("TRIAL_START_FAILED", "trial container %s is not healthy" % container)
                sleep(TRIAL_HEALTH_POLL_INTERVAL)
                continue
        break
    if run_id is not None and not _owned_by_run(record, run_id):
        raise BackupError("TRIAL_NAME_COLLISION", "refusing to adopt container %s" % container)
    mounts = _trial_mount_targets(record)
    sources = [source for source, _destination in mounts]
    if LIVE_DATA_VOLUME in sources:
        raise BackupError("TRIAL_LIVE_VOLUME", "trial restore must not mount the live data volume")
    if volume is not None:
        if volume not in sources:
            raise BackupError("TRIAL_MOUNT_MISMATCH", "trial container is not mounted on the fresh trial volume")
        if TRIAL_DATA_MOUNT not in [destination for source, destination in mounts if source == volume]:
            raise BackupError("TRIAL_MOUNT_MISMATCH", "trial volume is not mounted at %s" % TRIAL_DATA_MOUNT)
        if len(mounts) != 1:
            raise BackupError("TRIAL_MOUNT_MISMATCH", "trial container must have exactly one data mount")
    return record


def _json_object(raw, code, message):
    try:
        document = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        raise BackupError(code, message)
    if not isinstance(document, dict):
        raise BackupError(code, message)
    return document


def _typed_database_entry(entry, name, *, require_binding):
    if not isinstance(entry, dict):
        raise BackupError("IDENTITY_READBACK_FAILED", "identity %s entry is not an object" % name)
    if "datname" not in entry or not isinstance(entry.get("datname"), str) or not entry.get("datname"):
        raise BackupError("IDENTITY_READBACK_FAILED", "identity datname is missing")
    if "oid" not in entry and "database_oid" not in entry:
        raise BackupError("IDENTITY_READBACK_FAILED", "identity oid is missing or not an integer")
    oid = entry.get("oid", entry.get("database_oid"))
    system_identifier = entry.get("system_identifier")
    flag = entry.get("has_mst2_physical_identity_binding")
    if not isinstance(oid, int) or isinstance(oid, bool):
        raise BackupError("IDENTITY_READBACK_FAILED", "identity oid is missing or not an integer")
    if not isinstance(system_identifier, str) or not system_identifier:
        raise BackupError("IDENTITY_READBACK_FAILED", "identity system_identifier is missing")
    if not isinstance(flag, bool):
        raise BackupError("IDENTITY_READBACK_FAILED", "identity binding flag is missing or not a boolean")
    if require_binding and flag is not True:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "identity binding flag is missing or false")
    return {
        "oid": oid,
        "system_identifier": system_identifier,
        "datname": entry.get("datname"),
        "has_mst2_physical_identity_binding": flag,
    }


def typed_identity_view(document, *, require_binding=True, expected_databases=None):
    """Typed identity for every database named by the archive.

    Required fields must be present. Integer 1 is not a boolean, a missing
    datname is not reconstructed, and unexpected database keys fail closed.
    """
    if not isinstance(document, dict):
        raise BackupError("IDENTITY_READBACK_FAILED", "identity readback is not an object")
    expected = list(expected_databases or ())
    databases = document.get("databases") if "databases" in document else None
    views = {}
    if databases is not None:
        if not isinstance(databases, dict):
            raise BackupError("IDENTITY_READBACK_FAILED", "identity databases evidence is not an object")
        names = expected or sorted(databases)
        if not names:
            raise BackupError("IDENTITY_READBACK_FAILED", "identity databases evidence is empty")
        if expected and sorted(databases) != sorted(expected):
            raise BackupError("IDENTITY_READBACK_FAILED", "identity readback does not cover every archive database")
        for name in names:
            if name not in databases or databases.get(name) is None:
                raise BackupError("IDENTITY_READBACK_FAILED", "identity readback is missing database %s" % name)
            entry = dict(databases.get(name) or {})
            if entry.get("system_identifier") in (None, ""):
                entry["system_identifier"] = document.get("system_identifier")
            bound = entry.get("has_mst2_physical_identity_binding")
            views[name] = _typed_database_entry(
                entry, name, require_binding=require_binding and bound is True,
            )
    else:
        if expected and len(expected) > 1:
            raise BackupError("IDENTITY_READBACK_FAILED", "identity readback does not cover every archive database")
        name = expected[0] if expected else document.get("datname")
        if not name:
            raise BackupError("IDENTITY_READBACK_FAILED", "identity datname is missing")
        entry = {
            "oid": document.get("oid"),
            "system_identifier": document.get("system_identifier"),
            "datname": document.get("datname"),
            "has_mst2_physical_identity_binding": document.get("has_mst2_physical_identity_binding"),
        }
        views[name] = _typed_database_entry(entry, name, require_binding=require_binding)
    primary = views.get("mega2") or next(iter(views.values()))
    result = dict(primary)
    result["databases"] = views
    return result


def compare_archive_identity(archive_identity, observed):
    """Compare every archive database. A missing or forged database fails closed."""
    if not isinstance(archive_identity, dict):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "archive identity is not an object")
    expected_names = sorted((archive_identity.get("databases") or {}))
    if not expected_names:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "archive identity names no database")
    expected = typed_identity_view(archive_identity, require_binding=False, expected_databases=expected_names)
    seen = typed_identity_view(observed, require_binding=False, expected_databases=expected_names)
    for name in expected_names:
        left = expected["databases"][name]
        right = seen["databases"].get(name)
        if right is None:
            raise BackupError("IDENTITY_READBACK_FAILED", "identity readback is missing database %s" % name)
        for field in ("system_identifier", "datname", "has_mst2_physical_identity_binding"):
            if left[field] != right[field]:
                raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebound %s does not match the archive" % field)
        archive_entry = (archive_identity.get("databases") or {}).get(name) or {}
        if archive_entry.get("system_identifier") not in (None, "", left["system_identifier"]):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebound system_identifier does not match the archive")
    return seen


def _type_sensitive_equal(left, right):
    return json.dumps(left, sort_keys=True, separators=(",", ":")) == json.dumps(
        right, sort_keys=True, separators=(",", ":")
    )


def _b64_encode_file(src, dest):
    with open(src, "rb") as incoming, open(dest, "wb") as outgoing:
        while True:
            block = incoming.read(_TRIAL_B64_CHUNK)
            if not block:
                break
            outgoing.write(base64.b64encode(block))
    os.chmod(dest, ARCHIVE_MODE)


def _trial_volume_write_file(docker, container, name, path):
    argv = ["exec", "-i", str(container), "volume-write", str(name)]
    with open(path, "rb") as handle:
        rc, out, err = _docker_run(docker, argv, input=handle)
    if rc != 0:
        raise BackupError("TRIAL_ARCHIVE_RESTORE_FAILED", "cannot write %s onto the trial volume" % name)
    return True


def _trial_volume_write_text(docker, container, name, value):
    raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
    encoded = base64.b64encode(raw).decode("ascii")
    argv = ["exec", "-i", str(container), "volume-write", str(name)]
    rc, out, err = _docker_run(docker, argv, input=encoded)
    if rc != 0:
        raise BackupError("TRIAL_ARCHIVE_RESTORE_FAILED", "cannot write %s onto the trial volume" % name)
    return encoded


def _trial_volume_read(docker, container, name):
    argv = ["exec", str(container), "volume-read", str(name)]
    rc, out, err = _docker_run(docker, argv)
    if rc != 0:
        raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "trial volume is missing %s" % name)
    if out is None:
        raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "trial volume read of %s returned no bytes" % name)
    if isinstance(out, bytes):
        out = out.decode("ascii", "strict")
    return str(out).rstrip("\r\n")


def _decode_volume_bytes(raw, name):
    text = raw if isinstance(raw, str) else (raw or b"").decode("ascii", "strict")
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except (ValueError, TypeError, UnicodeEncodeError):
        raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "trial volume readback of %s is malformed" % name)


def persist_trial_rebind(docker, *, container, document):
    payload = json.dumps(document, sort_keys=True, separators=(",", ":"))
    _trial_volume_write_text(docker, container, "rebind-writeback.json", payload)
    return payload


def read_trial_rebind(docker, *, container, expected_databases=None):
    try:
        raw = _trial_volume_read(docker, container, "rebind-writeback.json")
    except BackupError:
        raise BackupError("IDENTITY_WRITEBACK_MISSING", "restarted trial stack did not return the writeback")
    decoded = _decode_volume_bytes(raw, "rebind-writeback.json")
    if not decoded.strip():
        raise BackupError("IDENTITY_WRITEBACK_MISSING", "restarted trial stack did not return the writeback")
    try:
        text = decoded.decode("utf-8")
    except UnicodeDecodeError:
        raise BackupError("IDENTITY_WRITEBACK_MISSING", "restarted trial stack returned a malformed writeback")
    document = _json_object(text, "IDENTITY_WRITEBACK_MISSING", "restarted trial stack returned a malformed writeback")
    if "rebind" not in document or "identity" not in document:
        raise BackupError("IDENTITY_WRITEBACK_MISSING", "persisted writeback has no rebind field")
    typed_identity_view(document.get("identity") or {}, require_binding=False, expected_databases=expected_databases)
    typed_identity_view(document.get("rebind") or {}, require_binding=False, expected_databases=expected_databases)
    return document


def _snapshot_verified_archive(record, private):
    source = Path(record.get("path") or "")
    if not source.is_file():
        raise BackupError("ARCHIVE_REPLACED", "the verified archive path is missing")
    dest = Path(private) / "verified-archive.tar.gz"
    shutil.copyfile(source, dest)
    os.chmod(dest, ARCHIVE_MODE)
    sidecar = archive_anchor_path(source)
    if not sidecar.is_file():
        raise BackupError("ARCHIVE_REPLACED", "the verified archive sidecar is missing")
    shutil.copyfile(sidecar, archive_anchor_path(dest))
    os.chmod(archive_anchor_path(dest), ARCHIVE_MODE)
    snapshot = verify_archive(dest)
    if snapshot.get("sha256") != record.get("sha256"):
        raise BackupError("ARCHIVE_REPLACED", "archive digest changed after verification")
    expected = {(item["name"], item["size"], item["sha256"]) for item in record.get("members") or []}
    observed = {(item["name"], item["size"], item["sha256"]) for item in snapshot.get("members") or []}
    if expected != observed:
        raise BackupError("ARCHIVE_REPLACED", "archive member evidence changed after verification")
    if (snapshot.get("identity") or {}) != (record.get("identity") or {}):
        raise BackupError("ARCHIVE_REPLACED", "archive identity changed after verification")
    return snapshot


def _safe_member_name(name):
    text = str(name or "")
    if not text or text.startswith("/") or ".." in Path(text).parts:
        raise BackupError("TRIAL_ARCHIVE_RESTORE_FAILED", "archive member name is unsafe: %s" % name)
    return text


def restore_archive_into_trial(docker, record, *, container, work):
    """Restore the verified snapshot and Vault marker before rebind."""
    marker = record.get("vault_marker")
    if not marker:
        raise BackupError("VAULT_VALUE_ABSENT", "the bound archive carries no known Vault value")
    expected = marker.decode("utf-8") if isinstance(marker, (bytes, bytearray)) else str(marker)
    rc, out, err = _docker_run(docker, ["exec", str(container), "vault", "write", expected])
    if rc != 0:
        raise BackupError("VAULT_RESTORE_FAILED", "cannot restore the known Vault value")
    probe_rc, probe_out, probe_err = _docker_run(docker, ["exec", str(container), "vault", "read"])
    if probe_rc != 0 or probe_out != expected or "sealed" in str(probe_out):
        raise BackupError("VAULT_VALUE_ABSENT", "restored Vault value is absent, sealed or unreadable")
    digest = record.get("sha256")
    if not digest:
        raise BackupError("ARCHIVE_REPLACED", "verified archive digest is missing")
    _trial_volume_write_text(docker, container, "archive-sha256", digest)
    digest_back = _decode_volume_bytes(_trial_volume_read(docker, container, "archive-sha256"), "archive-sha256")
    if digest_back.decode("utf-8") != digest:
        raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "trial volume archive digest does not match the verified snapshot")
    expected_members = {
        item["name"]: item
        for item in (record.get("members") or [])
        if item.get("name") not in _TRIAL_SKIP_MEMBERS
    }
    restored = {}
    scratch = Path(work) / "member-bytes"
    encoded_path = Path(work) / "member-b64"
    with tarfile.open(record.get("path"), "r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.name in _TRIAL_SKIP_MEMBERS:
                continue
            name = _safe_member_name(member.name)
            extracted = archive.extractfile(member)
            digest_member = hashlib.sha256()
            size = 0
            with open(scratch, "wb") as handle:
                while True:
                    block = extracted.read(STREAM_CHUNK) if extracted is not None else b""
                    if not block:
                        break
                    digest_member.update(block)
                    size += len(block)
                    handle.write(block)
            os.chmod(scratch, ARCHIVE_MODE)
            member_sha = digest_member.hexdigest()
            declared = expected_members.get(name)
            if declared is None or declared.get("size") != size or declared.get("sha256") != member_sha:
                raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "archive member %s does not match the verified snapshot" % name)
            _b64_encode_file(scratch, encoded_path)
            key = "member:%s" % name
            _trial_volume_write_file(docker, container, key, encoded_path)
            readback = _decode_volume_bytes(_trial_volume_read(docker, container, key), key)
            if len(readback) != size or hashlib.sha256(readback).hexdigest() != member_sha:
                raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "trial volume member %s does not match the archive" % name)
            restored[name] = {"size": size, "sha256": member_sha}
    if set(restored) != set(expected_members):
        raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "trial restore did not write every verified data member")
    if scratch.exists():
        scratch.unlink()
    if encoded_path.exists():
        encoded_path.unlink()
    return {"vault_value": expected, "archive_sha256": digest, "members": restored}


def restore_archive_readback(docker, container, restored):
    expected = restored["vault_value"] if isinstance(restored, dict) else restored
    rc, out, err = _docker_run(docker, ["exec", str(container), "vault", "read"])
    if rc != 0 or out != expected:
        raise BackupError("VAULT_VALUE_ABSENT", "archive Vault value is absent after restart")
    if isinstance(restored, dict):
        digest = _decode_volume_bytes(_trial_volume_read(docker, container, "archive-sha256"), "archive-sha256")
        if digest.decode("utf-8") != restored.get("archive_sha256"):
            raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "archive digest did not survive the trial restart")
        for name, meta in sorted((restored.get("members") or {}).items()):
            key = "member:%s" % name
            payload = _decode_volume_bytes(_trial_volume_read(docker, container, key), key)
            if len(payload) != meta["size"] or hashlib.sha256(payload).hexdigest() != meta["sha256"]:
                raise BackupError("TRIAL_ARCHIVE_READBACK_FAILED", "archive member %s did not survive the trial restart" % name)
    return out


def _compose_down(docker, *, project, compose_file):
    return _docker_run(docker, ["compose", "-p", project, "-f", str(compose_file), "down", "-v"])


def _restart_trial(docker, *, project, compose_file):
    rc, out, err = _docker_run(docker, ["compose", "-p", project, "-f", str(compose_file), "restart"])
    if rc != 0:
        raise BackupError("TRIAL_RESTART_FAILED", "isolated trial stack restart failed")
    return rc


def _confirm_trial_absent(docker, kind, name, residue):
    try:
        if kind == "network":
            rc, out, err = _docker_run(docker, ["network", "inspect", name])
            if rc == 0:
                residue.append("network:%s" % name)
                return
            text = ("%s\n%s" % (out or "", err or "")).lower()
            if _docker_text_is_absence(out, err) or "no such network" in text:
                return
            residue.append("network:%s:indeterminate" % name)
            return
        record = _docker_probe(docker, kind, name)
    except BackupError as exc:
        residue.append("%s:%s:%s" % (kind, name, exc.code))
        return
    except OSError as exc:
        residue.append("%s:%s:%s" % (kind, name, exc))
        return
    if record is not None:
        residue.append("%s:%s" % (kind, name))


def _require_catalog_oid(observed, oid):
    database_oid = observed.get("database_oid")
    if not isinstance(database_oid, int) or isinstance(database_oid, bool) or database_oid != oid:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle oid does not match the rebound identity")
    functiondef = str(observed.get("functiondef") or "")
    core_oid = _as_oracle_oid(observed.get("core_schema_oid"))
    if core_oid is None or not _oid_token_present(functiondef, core_oid):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle function does not name the core schema oid")
    if oid is not None and core_oid != oid and _oid_token_present(functiondef, oid) and not _oid_token_present(functiondef, core_oid):
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "database OID must not be accepted as a substitute for the core schema OID",
        )


def _require_network_absent(docker, name):
    rc, out, err = _docker_run(docker, ["network", "inspect", name])
    if rc == 0:
        raise BackupError("TRIAL_NAME_COLLISION", "trial network already exists: %s" % name)
    text = ("%s\n%s" % (out or "", err or "")).lower()
    if _docker_text_is_absence(out, err) or "no such network" in text:
        return
    raise BackupError("TRIAL_DOCKER_UNAVAILABLE", "cannot inspect trial network %s: %s" % (name, (err or out or "").strip()))


def _allocate_private_dir(work, project):
    last = None
    for attempt in range(16):
        suffix = secrets.token_hex(4)
        candidate = Path(work) / ("%s-%s" % (project, suffix))
        if attempt:
            candidate = Path(work) / ("%s-%s-%d" % (project, suffix, attempt))
        try:
            os.mkdir(str(candidate), PRIVATE_DIR_MODE)
        except FileExistsError as exc:
            last = exc
            continue
        except OSError as exc:
            raise BackupError("UNSAFE_PATH", "cannot create the private trial directory: %s" % exc)
        return candidate
    raise BackupError("TRIAL_NAME_COLLISION", "cannot allocate a private trial directory: %s" % last)


def _read_catalogs(catalog, identity):
    databases = sorted((identity or {}).get("databases") or {})
    if not databases:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "archive identity names no database")
    return {name: read_sql_catalog_oracle(catalog, name) for name in databases}


def _compare_catalogs(identity, observed, *, rebound, host, port):
    for name, row in observed.items():
        compare_sql_catalog_oracle(
            identity or {},
            row,
            rebound=rebound and bool(((identity or {}).get("databases") or {}).get(name, {}).get("has_mst2_physical_identity_binding")),
            target_address=host,
            target_port=port,
        )


def _require_rebind_wrote(identity, before, after):
    """A no-op primitive cannot prove rollback, even when it reports rebound."""
    for name, entry in sorted(((identity or {}).get("databases") or {}).items()):
        if not entry.get("has_mst2_physical_identity_binding"):
            continue
        if _oracle_fingerprint(before[name]) == _oracle_fingerprint(after[name]):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "catalogue was unchanged after rebind")


def _owned_trial_resource(docker, kind, name, run_id):
    if kind == "network":
        rc, out, err = _docker_run(docker, ["network", "inspect", name])
        if rc != 0:
            return None
        return True
    record = _docker_probe(docker, kind, name)
    if record is None:
        return None
    return _owned_by_run(record, run_id)


def _remove_owned_trial_container(docker, name, run_id, residue, interrupted):
    try:
        record = _docker_probe(docker, "container", name)
    except BackupError as exc:
        residue.append("container:%s:%s" % (name, exc.code))
        return
    if record is None:
        return
    if not _owned_by_run(record, run_id):
        return
    ident = record.get("Id") or record.get("ID") or name
    removed_call = _docker_call(docker, ["rm", "-f", "-v", str(ident)], interrupted)
    if removed_call is None:
        residue.append("container:%s" % name)
        return
    if not _confirm_absent(docker, "container", ident, interrupted):
        if not _confirm_absent(docker, "container", name, interrupted):
            residue.append("container:%s" % name)


def _remove_owned_trial_volume(docker, name, run_id, residue, interrupted):
    try:
        record = _docker_probe(docker, "volume", name)
    except BackupError as exc:
        residue.append("volume:%s:%s" % (name, exc.code))
        return
    if record is None:
        return
    if not _owned_by_run(record, run_id):
        return
    removed_call = _docker_call(docker, ["volume", "rm", "-f", name], interrupted)
    if removed_call is None or not _confirm_absent(docker, "volume", name, interrupted):
        residue.append("volume:%s" % name)


def prove_bound_trial(options, record, docker, address):
    """Restore the archive, rebind, start twice, and prove the persisted readback."""
    drivers = options.get("drivers") or {}
    identity = record.get("identity")
    evidence = record.get("identity_evidence") or {}
    verdict = archive_integrity_classification(identity, evidence)
    if identity is None or verdict["classification"] == ARCHIVE_INTEGRITY_UNKNOWN:
        raise BackupError("TRIAL_IDENTITY_UNKNOWN", "trial restore requires a known identity document")
    if verdict["classification"] == ARCHIVE_INTEGRITY_LEGACY:
        raise BackupError("ARCHIVE_INTEGRITY_LEGACY", "trial restore refuses incomplete identity evidence")
    if verdict["classification"] != ARCHIVE_INTEGRITY_ONLY:
        raise BackupError("TRIAL_BOUND_ARCHIVE", "bound trial proof requires a physically bound archive")
    if not address:
        raise BackupError("MISSING_VALUE", "--trial-restore of a bound archive needs --target-server-address")
    # AC5: prove the independently provisioned trial endpoint before any docker call.
    trial_target = trial_target_endpoint(drivers)
    trial_image = drivers.get("trial_image")
    if trial_image == TRIAL_IMAGE_PLACEHOLDER:
        raise BackupError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "bound trial restore requires a pinned trial image id")
    pinned = load_trial_images(options)
    image_id = bound_trial_image(options, pinned)
    probe_rebind_primitive(docker, image_id)
    database_url = trial_target["url"]
    expected_databases = sorted((identity or {}).get("databases") or {})
    if not expected_databases:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "bound trial restore requires archive identity")
    typed_identity_view(identity, require_binding=False, expected_databases=expected_databases)
    token = secrets.token_hex(6)
    run_id = token
    project = "dltest-trial-%s" % token
    volume = "%s-data" % project
    container = "%s-mega2" % project
    network = "%s-net" % project
    work, owned_root = _owned_work_root(drivers)
    work = Path(work)
    if work.is_symlink():
        raise BackupError("UNSAFE_PATH", "trial work root must not be a symlink")
    if not work.exists():
        work.mkdir(parents=True, exist_ok=False)
        os.chmod(work, PRIVATE_DIR_MODE)
    live_services = drivers.get("live_services")
    check_live = drivers.get("check_live_volume", True) is not False
    private = None
    compose_file = None
    failure = None
    proof = None
    started = False
    residue = []
    interrupted = []
    before = None
    resolved = None
    trial_databases = []
    with _SignalFence() as fence:
        try:
            if check_live:
                live_services = _resolve_live_services(docker, live_services)
                before = _live_surface_digest(docker, live_services)
            _require_trial_absent(docker, "container", container)
            _require_trial_absent(docker, "volume", volume)
            _require_network_absent(docker, network)
            _raise_if_signaled(fence)
            private = _allocate_private_dir(work, project)
            snapshot = _snapshot_verified_archive(record, private)
            compose_file = private / "trial-compose.yml"
            compose_file.write_text(
                render_trial_compose(
                    pinned, project=project, volume=volume, network=network, container=container, run_id=run_id
                ),
                encoding="utf-8",
            )
            os.chmod(compose_file, 0o600)
            up = trial_stack_argv(pinned, project=project, compose_file=compose_file, container=container, pull="never")
            started = True
            rc, out, err = _docker_run(docker, up)
            _raise_if_signaled(fence)
            if rc != 0:
                raise BackupError("TRIAL_START_FAILED", "trial stack did not start: %s" % (err or "").strip())
            resolved = resolve_trial_container(
                docker, project=project, compose_file=compose_file, expected=container, run_id=run_id
            )
            _raise_if_signaled(fence)
            require_trial_running(docker, resolved, volume=volume, run_id=run_id)
            _raise_if_signaled(fence)
            volume_record = _docker_probe(docker, "volume", volume)
            if volume_record is None or not _owned_by_run(volume_record, run_id):
                raise BackupError("TRIAL_NAME_COLLISION", "refusing to adopt volume %s" % volume)
            catalog = drivers.get("catalog")
            if catalog is None:
                catalog = TrialSqlCatalog(database_url)
            bound_url = getattr(catalog, "database_url", None)
            if bound_url is not None and str(bound_url) != database_url:
                raise BackupError(
                    "TRIAL_TARGET_NOT_ISOLATED",
                    "the SQL Catalog Oracle is not bound to the trial database URL",
                )
            host, port = split_target_server(address, options.get("target_server_port"))
            server = drivers.get("trial_server") or TrialServerPg(database_url)
            loaded = load_trial_databases(server, snapshot, expected_databases, private, trial_databases)
            _raise_if_signaled(fence)
            expected_vault = snapshot.get("vault_marker")
            if not str(expected_vault or "").startswith(VAULT_STATE_PREFIX):
                raise BackupError("VAULT_VALUE_ABSENT", "the bound archive carries no known Vault value")
            require_loaded_vault(server, snapshot, expected_databases, expected_vault)
            before_catalog = _read_catalogs(catalog, identity)
            trial_target_endpoint(drivers, observed_addresses=[
                before_catalog[name].get("server_address") for name in expected_databases
            ])
            for name in expected_databases:
                compare_trial_archive_origin(identity or {}, before_catalog[name])
            install_trial_dsn(docker, resolved, private, database_url)
            restored = restore_archive_into_trial(docker, snapshot, container=resolved, work=private)
            _raise_if_signaled(fence)
            rebind = rebind_storage_identity(
                docker, identity, target_server_address=host, target_server_port=port, container=resolved, mode="rebind"
            )
            _raise_if_signaled(fence)
            summary = rebind.get("document") or {}
            if summary.get("rebound") is not True:
                raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebind returned no proof of a rebound catalogue")
            rebound_view = compare_archive_identity(identity, summary)
            observed = _read_catalogs(catalog, identity)
            _require_rebind_wrote(identity, before_catalog, observed)
            _compare_catalogs(identity, observed, rebound=True, host=host, port=port)
            for name in expected_databases:
                entry = (identity.get("databases") or {}).get(name) or {}
                if entry.get("has_mst2_physical_identity_binding"):
                    _require_catalog_oid(observed[name], rebound_view["databases"][name]["oid"])
            _restart_trial(docker, project=project, compose_file=compose_file)
            _raise_if_signaled(fence)
            require_trial_running(docker, resolved, volume=volume, run_id=run_id)
            _raise_if_signaled(fence)
            restore_archive_readback(docker, resolved, restored)
            observed_first = _read_catalogs(catalog, identity)
            _compare_catalogs(identity, observed_first, rebound=True, host=host, port=port)
            first_doc = rebind_storage_identity(
                docker, identity, target_server_address=host, target_server_port=port, container=resolved, mode="verify-only"
            )["document"]
            _raise_if_signaled(fence)
            first = compare_archive_identity(identity, first_doc)
            for name in expected_databases:
                if first["databases"][name]["oid"] != rebound_view["databases"][name]["oid"]:
                    raise BackupError("IDENTITY_READBACK_DRIFT", "the first start after rebind does not match the rebound identity")
                entry = (identity.get("databases") or {}).get(name) or {}
                if entry.get("has_mst2_physical_identity_binding"):
                    _require_catalog_oid(observed_first[name], first["databases"][name]["oid"])
            persisted = {"identity": first, "rebind": rebound_view}
            persist_trial_rebind(docker, container=resolved, document=persisted)
            _raise_if_signaled(fence)
            _restart_trial(docker, project=project, compose_file=compose_file)
            _raise_if_signaled(fence)
            require_trial_running(docker, resolved, volume=volume, run_id=run_id)
            _raise_if_signaled(fence)
            durable = read_trial_rebind(docker, container=resolved, expected_databases=expected_databases)
            durable_identity = typed_identity_view(
                durable.get("identity") or {}, require_binding=False, expected_databases=expected_databases,
            )
            durable_rebind = typed_identity_view(
                durable.get("rebind") or {}, require_binding=False, expected_databases=expected_databases,
            )
            if not _type_sensitive_equal(durable_rebind, rebound_view) or not _type_sensitive_equal(durable_identity, first):
                raise BackupError("IDENTITY_WRITEBACK_MISSING", "restarted stack writeback does not match the rebind readback")
            second_doc = rebind_storage_identity(
                docker, identity, target_server_address=host, target_server_port=port, container=resolved, mode="verify-only"
            )["document"]
            _raise_if_signaled(fence)
            second = compare_archive_identity(identity, second_doc)
            if not _type_sensitive_equal(second, first):
                raise BackupError("IDENTITY_READBACK_DRIFT", "the second start readback differs from the first")
            observed_second = _read_catalogs(catalog, identity)
            _compare_catalogs(identity, observed_second, rebound=True, host=host, port=port)
            for name in expected_databases:
                entry = (identity.get("databases") or {}).get(name) or {}
                if entry.get("has_mst2_physical_identity_binding"):
                    _require_catalog_oid(observed_second[name], second["databases"][name]["oid"])
            vault_again = restore_archive_readback(docker, resolved, restored)
            if vault_again != restored["vault_value"]:
                raise BackupError("VAULT_VALUE_ABSENT", "archive Vault value did not survive the trial restart")
            require_loaded_vault(server, snapshot, expected_databases, expected_vault)
            proof = {
                "trial_restore": True,
                "classification": ARCHIVE_INTEGRITY_ONLY,
                "rollback_proven": True,
                "persisted": True,
                "rebind": rebind,
                "first_readback": first,
                "second_readback": second,
                "writeback": durable,
                "catalog_oracle": observed_second,
                "trial_container": container,
                "trial_container_id": resolved,
                "trial_volume": volume,
                "trial_project": project,
                "vault_value": restored["vault_value"],
                "archive_sha256": restored["archive_sha256"],
                "loaded_databases": loaded,
                "live_untouched": True,
            }
        except BaseException as exc:
            failure = exc
        for database in reversed(trial_databases):
            try:
                server.drop(database)
            except Exception as exc:
                residue.append("trial-database:%s:%s" % (database, exc))
        if started and compose_file is not None:
            container_owned = None
            volume_owned = None
            try:
                container_owned = _owned_trial_resource(docker, "container", container, run_id)
                volume_owned = _owned_trial_resource(docker, "volume", volume, run_id)
            except BaseException as exc:
                residue.append("ownership:%s" % exc)
            foreign = container_owned is False or volume_owned is False
            if foreign and failure is None:
                failure = BackupError(
                    "TRIAL_NAME_COLLISION",
                    "refusing to adopt an unowned trial resource",
                )
            if foreign:
                # Preserve the foreign object. Clean each independently owned sibling.
                if container_owned is True:
                    _remove_owned_trial_container(docker, container, run_id, residue, interrupted)
                if volume_owned is True and container_owned is not False:
                    _remove_owned_trial_volume(docker, volume, run_id, residue, interrupted)
            else:
                down = None
                for _attempt in (1, 2):
                    try:
                        down = _compose_down(docker, project=project, compose_file=compose_file)
                        break
                    except KeyboardInterrupt:
                        if signal.SIGINT not in interrupted:
                            interrupted.append(signal.SIGINT)
                        if _attempt == 2:
                            down = None
                    except BaseException as exc:
                        residue.append("compose-down:%s" % exc)
                        down = None
                        break
                if down is None and not any(str(item).startswith("compose-down:") for item in residue):
                    residue.append("compose-down:interrupted")
                elif down is not None and down[0] != 0:
                    residue.append("compose-down")
                if down is None or (down is not None and down[0] != 0):
                    if container_owned is True:
                        _remove_owned_trial_container(docker, container, run_id, residue, interrupted)
                    if volume_owned is True:
                        _remove_owned_trial_volume(docker, volume, run_id, residue, interrupted)
                for kind, name in (("container", container), ("volume", volume), ("network", network)):
                    try:
                        _confirm_trial_absent(docker, kind, name, residue)
                    except BaseException as exc:
                        residue.append("%s:%s:%s" % (kind, name, exc))
        if private is not None:
            try:
                _cleanup_work(private, residue, interrupted)
            except BaseException as exc:
                residue.append("work:%s" % exc)
        try:
            _cleanup_owned_work_root(work, owned_root)
        except BaseException:
            residue.append("work-root")
        after = None
        if check_live:
            try:
                after = _live_surface_digest(docker, live_services)
            except BaseException as exc:
                residue.append("live-digest:%s" % getattr(exc, "code", exc))
        # Collect signals after the final live inspection, while the fence still holds them.
        for signum in fence.pending:
            if signum not in interrupted:
                interrupted.append(signum)
    if residue:
        cleanup_error = BackupError("TRIAL_CLEANUP_FAILED", "trial cleanup left residue: %s" % ",".join(str(item) for item in residue))
        if failure is None:
            raise cleanup_error
        raise cleanup_error from failure
    if before is not None and after is not None and before != after and failure is None:
        failure = BackupError("TRIAL_LIVE_CHANGED", "live data changed during the trial restore")
    if failure is not None and interrupted:
        _propagate_trial_interrupt(failure, interrupted)
    if failure is not None:
        raise failure
    if interrupted:
        _propagate_trial_interrupt(None, interrupted)
    if proof is None:
        raise BackupError("IDENTITY_REBIND_FAILED", "bound trial restore produced no proof")
    proof["trial_removed"] = [container, volume, network]
    proof["live_untouched"] = (not check_live) or (before is not None and before == after)
    return proof



# `pg_trigger` and `pg_class` only describe the connected database, so the row is
# tied to `current_database()`: a read on the wrong connection returns no row
# instead of a false "unbound" answer. The names are the objects created by
# `src/jupiter/storage/qualified_metadata_family.sql` and the storage-routes
# migration.
PHYSICAL_IDENTITY_SQL = (
    "SELECT d.datname, d.oid::bigint AS oid, "
    "(SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    " WHERE c.relname = 'mst2_metadata_family_identity' AND c.relkind = 'r' "
    " AND t.tgname = 'mst2_metadata_identity_immutable' AND NOT t.tgisinternal) AS binding_triggers, "
    "(SELECT count(*) FROM pg_class c "
    " WHERE c.relname = 'mst2_metadata_namespace' AND c.relkind = 'r') AS metadata_namespaces "
    "FROM pg_database d WHERE d.datname = %s AND d.datname = current_database()"
)


def restart_was_running(docker, fence_state):
    """Restart only the services whose snapshot recorded `running == True`."""
    started = []
    left_stopped = []
    for name in _present_services(fence_state):
        snapshot = fence_state["services"][name]
        if snapshot.get("was_running"):
            rc, out, err = docker.run(["start", name])
            if rc != 0:
                raise BackupError("BACKUP_RESTART_FAILED", "docker start failed for %s: %s" % (name, err.strip()))
            started.append(name)
        else:
            left_stopped.append(name)
    return {"started": started, "left_stopped": left_stopped}


def restart_after_backup(docker, fence_state):
    """A successful backup hands the site back exactly as it was found."""
    policies = restore_restart_policies(docker, fence_state)
    restarted = restart_was_running(docker, fence_state)
    return {
        "restart_policies": policies,
        "started": restarted["started"],
        "left_stopped": restarted["left_stopped"],
    }


def cleanup_backup_artifacts(docker, authority_root, fence_state, tx_id):
    """Remove the fence state, the fixed rollback file and every rollback tag."""
    removed = {"rollback_tags": [], "rollback_compose": False, "fence_state": False}
    for name, tag in sorted((fence_state.get("rollback_tags") or {}).items()):
        rc, out, err = docker.run(["image", "rm", tag])
        if rc != 0:
            raise BackupError("ROLLBACK_TAG_CLEANUP_FAILED", "cannot drop rollback tag %s: %s" % (tag, err.strip()))
        removed["rollback_tags"].append(tag)
    path = rollback_compose_path(authority_root, tx_id)
    if path.exists():
        path.unlink()
        removed["rollback_compose"] = True
    fence = fence_state_path(authority_root)
    if fence.exists():
        fence.unlink()
        removed["fence_state"] = True
    return removed


def collect_residue(docker, authority_root, tx_id, rollback_tags=()):
    """Count leftovers: fence state, fixed rollback file and rollback tags."""
    residue = {
        "fence_state": int(fence_state_path(authority_root).exists()),
        "rollback_compose": int(rollback_compose_path(authority_root, tx_id).exists()),
        "rollback_tag": 0,
    }
    for tag in rollback_tags:
        rc, out, err = docker.run(["image", "inspect", tag])
        if rc == 0:
            residue["rollback_tag"] += 1
    return residue


def residue_total(residue):
    return sum(int(value) for value in residue.values())


def _recover_after_failure(docker, authority_root, fence_state, tx_id, pg, archive_path):
    notes = {"archive_removed": False, "restored": [], "recovery": None, "restarted": None}
    lock_state = fence_state.get("external_pg_lock_state") or {}
    if lock_state:
        aborted = abort_export(archive_path, pg, lock_state)
        notes["archive_removed"] = aborted["archive_removed"]
        notes["restored"] = aborted["order"]
    elif Path(archive_path).exists():
        notes["archive_removed"] = delete_partial_archive(archive_path)
    if rollback_compose_path(authority_root, tx_id).is_file():
        notes["recovery"] = recover_backup_failure(docker, authority_root, fence_state, tx_id)
        notes["restarted"] = restart_was_running(docker, fence_state)
    notes["cleanup"] = cleanup_backup_artifacts(docker, authority_root, fence_state, tx_id)
    return notes


def _json_expansion_bytes(raw):
    """Conservative resident cost of parsing `raw` as JSON objects and arrays."""
    structural = raw.count(b"{") + raw.count(b"[") + raw.count(b",")
    return len(raw) + structural * JSON_OBJECT_COST


def _docker_absent(docker, argv):
    rc, out, err = docker.run(argv)
    return rc != 0


def _snapshot_matches(record, archive):
    """Refuse a path, digest or identity swap between verification and trial."""
    path = record.get("path") or archive
    if archive is not None and str(archive) != str(path):
        raise BackupError("ARCHIVE_REPLACED", "trial restore path does not match the verified snapshot")
    fresh = verify_archive(path)
    if fresh.get("sha256") != record.get("sha256"):
        raise BackupError("ARCHIVE_REPLACED", "archive digest changed after verification")
    if fresh.get("identity") != record.get("identity"):
        raise BackupError("ARCHIVE_REPLACED", "archive identity changed after verification")
    if fresh.get("vault_marker") != record.get("vault_marker"):
        raise BackupError("ARCHIVE_REPLACED", "archive vault marker changed after verification")
    return fresh


REBIND_PRIMITIVE = ("mega2", "service", "rebind-storage-identity")


TRIAL_IMAGE_DEFAULT = "mega2-trial-image"


_SQL_BYPASS = re.compile(
    r"(?is)(?:\b(?:update|insert|delete|truncate)\b|\balter\s+table\b|\bdrop\s+trigger\b|\bpg_restore\b)"
)


_VAULT_DATA_COMMANDS = {("vault", "write"), ("vault", "read")}


class LocalCommandRunner:
    """Runs one argv and returns `(rc, stdout, stderr)`."""

    def run(self, argv, timeout=None):
        try:
            proc = subprocess.run(
                [str(part) for part in argv],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            return 127, "", str(exc)
        except subprocess.TimeoutExpired as exc:
            return 124, exc.stdout or "", "timed out"
        return proc.returncode, proc.stdout, proc.stderr


class DockerCLI:
    """Docker driver that prefixes the `docker` binary."""

    def __init__(self, runner=None):
        self.runner = runner or LocalCommandRunner()
        self.calls = []

    def run(self, argv, timeout=None):
        full = ["docker"] + [str(part) for part in argv]
        self.calls.append(full)
        try:
            return self.runner.run(full, timeout=timeout)
        except TypeError:
            return self.runner.run(full)


def _command_parts(command):
    if isinstance(command, (list, tuple)):
        return [str(part) for part in command]
    return str(command).split()


def _sql_scan_text(command):
    """Scan executable structure. Vault marker payload strings are not commands."""
    parts = _command_parts(command)
    if len(parts) >= 4 and parts[0] == "exec" and (parts[2], parts[3]) in _VAULT_DATA_COMMANDS:
        parts = parts[:4]
    elif len(parts) >= 5 and parts[0] == "docker" and parts[1] == "exec" and (parts[3], parts[4]) in _VAULT_DATA_COMMANDS:
        parts = parts[:5]
    return " ".join(parts)


def identity_sql_bypass_commands(commands):
    """Commands that would rewrite the metadata catalogue directly."""
    offending = []
    for command in commands:
        text = _sql_scan_text(command)
        normalized = re.sub(r"\s+", " ", text).strip()
        if _SQL_BYPASS.search(normalized) or re.search(r"(?is)\bpg_restore\b.*--clean", normalized):
            offending.append(normalized)
    return offending


def assert_no_identity_sql_bypass(commands):
    """Every `backup verify` path refuses hand-written SQL that edits the catalogue."""
    offending = identity_sql_bypass_commands(commands)
    if offending:
        raise BackupError("IDENTITY_SQL_BYPASS_FORBIDDEN", "direct catalogue SQL is forbidden")
    return len(commands)


def verify_identity_document(document, observed, *, allow_target_oid_shift=False):
    """Refuse a forged identity. A trial target may change OID after restore."""
    validate_pg_identity(document)
    validate_pg_identity(observed)
    if document.get("system_identifier") != observed.get("system_identifier"):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "system identifier does not match the source evidence")
    if bool(document.get("has_mst2_physical_identity_binding")) != bool(observed.get("has_mst2_physical_identity_binding")):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "physical identity binding flag does not match the source evidence")
    seen_databases = observed.get("databases") or {}
    if sorted(document.get("databases") or {}) != sorted(seen_databases):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "database membership does not match the source evidence")
    for database, entry in sorted(document["databases"].items()):
        seen = seen_databases.get(database) or {}
        if entry.get("datname") != database or seen.get("datname") != database:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "datname does not match database %s" % database)
        fields = [
            "system_identifier",
            "mst2_metadata_namespace",
            "mst2_metadata_family_identity",
            "has_mst2_physical_identity_binding",
        ]
        if not allow_target_oid_shift:
            fields.append("oid")
        for field in fields:
            if entry.get(field) != seen.get(field):
                raise BackupError(
                    "PG_IDENTITY_METADATA_MISMATCH",
                    "%s.%s is %r in the archive and %r in the source evidence" % (database, field, entry.get(field), seen.get(field)),
                )
    return True


class DockerCatalog:
    """SQL Catalog Oracle backed by the isolated trial container."""

    def __init__(self, docker, container):
        self.docker = docker
        self.container = container

    def restore(self, identity):
        payload = json.dumps(identity or {}, sort_keys=True)
        argv = ["exec", self.container, "catalog-restore", payload]
        assert_trial_command_safe(argv)
        rc, out, err = self.docker.run(argv)
        if rc != 0:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "trial catalogue restore failed")
        return True

    def query(self, sql, params=()):
        argv = ["exec", self.container, "psql", "-At", "-c", str(sql)]
        rc, out, err = self.docker.run(argv)
        if rc != 0:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle query failed")
        text = (out or "").strip()
        if not text:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle returned no catalogue row")
        try:
            row = json.loads(text)
        except json.JSONDecodeError:
            row = {"value": text}
        if not isinstance(row, dict):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle row is not an object")
        return [row]


class MemoryCatalog:
    """In-process SQL Catalog Oracle used when a trial driver injects catalogue state."""

    def __init__(self, state=None):
        self.state = dict(state or {})
        self.queries = []

    def restore(self, identity):
        entry = ((identity or {}).get("databases") or {}).get("mega2") or {}
        bound = bool((identity or {}).get("has_mst2_physical_identity_binding"))
        self.state = {
            "namespace": "mst2_metadata_namespace" if bound or entry.get("mst2_metadata_namespace") else None,
            "database_oid": entry.get("oid"),
            "datname": entry.get("datname") or "mega2",
            "namespace_oid": entry.get("oid"),
            "functiondef": "mst2_route_scope_valid core_oid=%s" % entry.get("oid"),
            "binding": bound,
            "system_identifier": (identity or {}).get("system_identifier"),
        }
        return dict(self.state)

    def query(self, sql, params=()):
        self.queries.append(sql)
        text = str(sql)
        if "to_regclass('mst2_metadata_namespace')" in text:
            return [{"namespace": self.state.get("namespace")}]
        if "pg_database" in text:
            return [{"oid": self.state.get("database_oid"), "datname": self.state.get("datname")}]
        if "pg_namespace" in text:
            name = "mst2_metadata_namespace" if self.state.get("namespace") else None
            return [{"oid": self.state.get("namespace_oid"), "nspname": name}]
        if "pg_get_functiondef" in text:
            return [{"functiondef": self.state.get("functiondef")}]
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "SQL Catalog Oracle rejected an unknown catalogue query")


def restore_trial_catalog(catalog, identity):
    """Restore catalogue state into the isolated trial stack before rebind."""
    if catalog is None:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "trial restore requires a SQL Catalog Oracle")
    if hasattr(catalog, "restore"):
        catalog.restore(identity)
        return
    raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "trial catalogue cannot be restored")


def _trial_volume_write(docker, container, name, value):
    argv = ["exec", container, "volume-write", str(name), str(value)]
    assert_trial_command_safe(argv)
    rc, out, err = docker.run(argv)
    if rc != 0:
        raise BackupError("TRIAL_ARCHIVE_RESTORE_FAILED", "cannot write %s onto the trial volume" % name)
    return value


def tempfile_work_root():
    root = Path(os.environ.get("TMPDIR") or "/tmp") / ("dltest-trial-root-%s" % secrets.token_hex(4))
    root.mkdir(mode=0o700)
    return root


def verify_entry(argv, *, out=None, err=None):
    """Opened `backup verify` entry, including `--trial-restore`."""
    return cli(argv, out=out, err=err)


IDENTITY_TARGET_KINDS = ("gc06_stub", "sql_catalog_oracle")


IDENTITY_SQL_MARKERS = (
    "PSQL",
    "UPDATE ",
    "INSERT INTO",
    "DELETE FROM",
    "ALTER TABLE",
    "DROP TRIGGER",
    "TRUNCATE ",
    "PG_CATALOG.PG_",
    "MST2_METADATA",
)


def identity_rebind_capability(target):
    """A target proves the DEP-DL-07 primitive exists; nothing else may stand in."""
    target = target or {}
    if target.get("kind") not in IDENTITY_TARGET_KINDS:
        return False
    return bool(target.get("depends_on_dl07")) and bool(target.get("server_address"))


WRITEBACK_NAME = "identity-writeback.json"


def start_trial_stack(runner, images, *, project, compose_file, pull="never"):
    argv = trial_stack_argv(images, project=project, compose_file=compose_file, pull=pull)
    rc, out, err = runner.run(argv)
    if rc != 0:
        raise BackupError("TRIAL_START_FAILED", "trial stack did not start: %s" % err.strip())
    return {"argv": argv, "pull": pull, "services": sorted(images)}


def readback_identity(runner, *, container):
    """Read the storage identity the trial stack reports for its own volume."""
    rc, out, err = runner.run(["mega2", "service", "identity-readback", "--container", container])
    if rc != 0:
        raise BackupError("IDENTITY_READBACK_FAILED", "readback failed for %s: %s" % (container, err.strip()))
    return json.loads(out)


def writeback_path(work_root):
    return Path(work_root) / WRITEBACK_NAME


def persist_writeback(work_root, document):
    """Write the rebind writeback into the trial volume's state file."""
    path = writeback_path(work_root)
    write_private_file(path, json.dumps(document, indent=2, sort_keys=True) + "\n")
    return path


def writeback_persisted(work_root, expected):
    """The writeback is durable: the file still holds the same document."""
    path = writeback_path(work_root)
    if not path.is_file():
        return False
    current = json.loads(path.read_text(encoding="utf-8"))
    return current == json.loads(json.dumps(expected))


RESTORE_OP = "restore"


RESTORE_FENCE_SCHEMA = "mega2.restore-fence-state.v1"


RESTORE_FENCE_STATE_NAME = "restore-fence-state.json"


RESTORE_CLI_OPEN = True


PROMOTABLE_DIR = "promotable"


RESTORE_ARCHIVE_UNSAFE = "RESTORE_ARCHIVE_UNSAFE"


RESTORE_ARCHIVE_MISSING = "RESTORE_ARCHIVE_MISSING"


RESTORE_CONFIRM_DESTROY_REQUIRED = "RESTORE_CONFIRM_DESTROY_REQUIRED"


RESTORE_EXISTING_DATA_REQUIRED = "RESTORE_EXISTING_DATA_REQUIRED"


RESTORE_BARRIER_FIELDS = ("running", "restart_policy", "status")


UNSAFE_MEMBER_CLASSES = ("absolute", "link", "duplicate", "bomb", "tamper")


# One cap for the writer, `backup verify` and `restore`.
ARCHIVE_INDEX_MAX_BYTES = ARCHIVE_INDEX_LIMIT


PROVENANCE_AUTHORITY_MAX_BYTES = 4 * 1024 * 1024


UNRELATED_DB_PROBE_SQL = (
    "SELECT TRUE AS ok, (current_database() = %s) AS matched, "
    "(current_setting('transaction_read_only') = 'on') AS readonly"
)


RESTORE_PG_CHECKS = (
    (
        "createrole",
        "SELECT rolcreaterole AS ok FROM pg_roles WHERE rolname = current_user",
        "EXTERNAL_PG_NO_CREATEROLE",
        "ok",
    ),
    (
        "signal_backend",
        "SELECT pg_has_role(current_user, 'pg_signal_backend', 'MEMBER') AS ok",
        "EXTERNAL_PG_NO_SIGNAL_BACKEND",
        "ok",
    ),
)


def restore_cli_open():
    """Whether the `restore` CLI entry is open in this snapshot."""
    return bool(RESTORE_CLI_OPEN)


def _independent_restore_project(authority_root, project=None):
    """Expected restore project from target configuration, never from the manifest."""
    if project is not None and str(project) != "":
        return str(project)
    if authority_root:
        root = Path(authority_root)
        if root.name and root.parent.name == "secrets":
            return root.name
    env_project = os.environ.get("MEGA2_PROJECT") or os.environ.get("PROJECT")
    if env_project:
        return env_project
    return "mega2"


def write_authority_gate(manifest_path, op, *, authority_root=None, project=None, docker=None):
    """Operation-indexed write authority, read-only, for any operation.

    `inspect_local_write_authority(manifest, op, read_only=True)` decides
    whether the deployment is in a write-disabled state; a refusal raises the
    reported code before any container, file or database is touched.
    """
    manifest = _manifest_module()
    try:
        _check_local_state(manifest, manifest_path, op, authority_root, project)
        info = manifest.inspect_local_write_authority(
            manifest_path, op, read_only=True, authority_root=authority_root, project=project,
            docker=ManifestDockerAdapter(docker) if docker is not None else None
        )
    except Exception as exc:
        code = getattr(exc, "code", None)
        if code:
            raise BackupError(code, getattr(exc, "message", None) or str(exc))
        raise
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise BackupError(
            error.get("code") or "WRITE_AUTHORITY_REFUSED",
            error.get("message") or "write authority refused the %s operation" % op,
        )
    return info


def restore_preflight_gate(manifest_path, authority_root=None, project=None, *, docker=None):
    """Canonical restore (1): the `restore` write-authority inspection."""
    expected = _independent_restore_project(authority_root, project)
    return write_authority_gate(
        manifest_path, RESTORE_OP, authority_root=authority_root, project=expected, docker=docker
    )


def _drive_prefix(name):
    return len(name) >= 2 and name[1] == ":" and name[0].isalpha()


def _tar_member_kind(member):
    if member.issym():
        return "symlink"
    if member.islnk():
        return "hardlink"
    if member.isdir():
        return "dir"
    if member.isfile():
        return "file"
    return "other"


def _archive_unsafe(reason, name, detail=""):
    raise BackupError(
        RESTORE_ARCHIVE_UNSAFE,
        "%s member %s%s" % (reason, name, (": " + detail) if detail else ""),
    )


def _member_name_is_canonical(name):
    """A restore member name is already the path extraction would create."""
    if not name or "\\" in name or name.startswith("./") or name.endswith("/"):
        return False
    return all(part not in ("", ".") for part in name.split("/"))


def _archive_identity(stat_result):
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        getattr(stat_result, "st_mtime_ns", int(stat_result.st_mtime * 1000000000)),
        stat.S_IMODE(stat_result.st_mode),
    )


def _fd_sha256(fd, *, chunk=STREAM_CHUNK):
    digest = hashlib.sha256()
    peak = 0
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        block = os.read(fd, chunk)
        if not block:
            break
        peak = max(peak, len(block))
        digest.update(block)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest(), peak


def _archive_free_bytes(path):
    target = path.parent if path.parent.exists() else path
    return int(shutil.disk_usage(target).free)


def archive_preflight(archive_path, *, chunk=STREAM_CHUNK):
    """Streaming archive admission preflight; every malicious member refuses.

    The archive is opened once with `O_NOFOLLOW`. Mode, scan and digest all
    use that descriptor, and the inode is rechecked before the report is
    returned, so a path swap cannot mix one archive's digest with another's
    index. Member names must already be canonical. A declared member size
    larger than the free space on the archive filesystem is refused; a
    legitimate member larger than 32 MiB is admitted when it fits.
    """
    path = Path(archive_path)
    if path.is_symlink():
        _archive_unsafe("absolute", path.name, "the archive path itself is a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError:
        raise BackupError(RESTORE_ARCHIVE_MISSING, "no restore archive at %s" % archive_path)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise BackupError(RESTORE_ARCHIVE_MISSING, "no restore archive at %s" % archive_path)
        if hasattr(os, "set_blocking"):
            os.set_blocking(fd, True)
        if stat.S_IMODE(opened.st_mode) != ARCHIVE_MODE:
            raise BackupError(
                "ARCHIVE_MODE_UNSAFE",
                "restore archive must be 0600, found %o" % stat.S_IMODE(opened.st_mode),
            )
        identity = _archive_identity(opened)
        archive_size = max(opened.st_size, 1)
        free_bytes = _archive_free_bytes(path)
        peak = 0
        payload_bytes = 0
        index = None
        seen = set()
        records = []
        provenance_payloads = {}
        _refuse_unbounded_tar_headers(fd, free_bytes)
        scan_fd = os.dup(fd)
        try:
            with os.fdopen(scan_fd, "rb") as handle:
                with tarfile.open(fileobj=handle, mode="r:gz") as archive:
                    for member in archive:
                        name = member.name
                        if "\x00" in name:
                            _archive_unsafe("unsafe path", name, "NUL byte in member name")
                        if name.startswith("/") or name.startswith("\\") or _drive_prefix(name):
                            _archive_unsafe("absolute path", name)
                        if ".." in name.replace("\\", "/").split("/"):
                            _archive_unsafe("path traversal", name)
                        if not _member_name_is_canonical(name):
                            _archive_unsafe("non-canonical path", name)
                        key = restore_member_collision_key(name)
                        if key in seen:
                            _archive_unsafe("duplicate name", name)
                        seen.add(key)
                        kind = _tar_member_kind(member)
                        if kind in ("symlink", "hardlink"):
                            _archive_unsafe("out-of-bounds link", name, "a restore archive never carries links")
                        if kind != "file":
                            _archive_unsafe("member type", name, "unexpected %s member" % kind)
                        if member.size < 0:
                            _archive_unsafe("compression bomb", name, "declared size %s" % member.size)
                        authority_member = PROVENANCE_DIR + "/" + AUTHORITY_ARTIFACT
                        retain_limit = None
                        if name == "manifest.json":
                            retain_limit = ARCHIVE_INDEX_MAX_BYTES
                        elif name == authority_member:
                            retain_limit = PROVENANCE_AUTHORITY_MAX_BYTES
                        if name == "manifest.json" and member.size > ARCHIVE_INDEX_MAX_BYTES:
                            raise BackupError("ARCHIVE_INDEX_TOO_LARGE", "archive index exceeds %d bytes" % ARCHIVE_INDEX_MAX_BYTES)
                        if name == authority_member and member.size > PROVENANCE_AUTHORITY_MAX_BYTES:
                            _archive_unsafe(
                                "provenance bound",
                                name,
                                "authority document exceeds %d bytes" % PROVENANCE_AUTHORITY_MAX_BYTES,
                            )
                        if member.size > free_bytes:
                            _archive_unsafe(
                                "compression bomb",
                                name,
                                "declared size %s exceeds available space" % member.size,
                            )
                        extracted = archive.extractfile(member)
                        digest = hashlib.sha256()
                        size = 0
                        buffered = bytearray() if retain_limit is not None else None
                        while True:
                            block = extracted.read(chunk)
                            if not block:
                                break
                            peak = max(peak, len(block))
                            size += len(block)
                            payload_bytes += len(block)
                            if retain_limit is not None and size > retain_limit:
                                if name == "manifest.json":
                                    raise BackupError("ARCHIVE_INDEX_TOO_LARGE", "archive index exceeds %d bytes" % ARCHIVE_INDEX_MAX_BYTES)
                                _archive_unsafe(
                                    "provenance bound",
                                    name,
                                    "authority document exceeds %d bytes" % retain_limit,
                                )
                            if size > free_bytes or payload_bytes > free_bytes:
                                _archive_unsafe(
                                    "compression bomb",
                                    name,
                                    "streamed size exceeds available space",
                                )
                            digest.update(block)
                            if buffered is not None:
                                buffered.extend(block)
                                peak = max(peak, len(buffered))
                        if size != member.size:
                            _archive_unsafe(
                                "compression bomb",
                                name,
                                "streamed %d of %d declared bytes" % (size, member.size),
                            )
                        if name == "manifest.json":
                            index = json.loads(bytes(buffered).decode("utf-8"))
                            continue
                        if name == authority_member:
                            provenance_payloads[name] = bytes(buffered)
                        records.append({
                            "name": name,
                            "size": size,
                            "sha256": digest.hexdigest(),
                            "mode": member.mode,
                        })
        except BackupError:
            raise
        except (tarfile.TarError, EOFError, OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
            _archive_unsafe("corrupt archive", path.name, str(exc))
        if index is None:
            raise BackupError("ARCHIVE_INDEX_MISSING", "the archive carries no manifest.json index")
        if not isinstance(index, dict) or index.get("schema") != ARCHIVE_SCHEMA:
            raise BackupError("ARCHIVE_INDEX_SCHEMA", "unexpected archive index schema")
        declared = index.get("members") or []
        if not isinstance(declared, list):
            raise BackupError("ARCHIVE_INDEX_SCHEMA", "unexpected archive members index")
        if len(declared) != len(records):
            _archive_unsafe(
                "member mismatch",
                "manifest.json",
                "index lists %d members, the archive holds %d" % (len(declared), len(records)),
            )
        for wanted, actual in zip(declared, records):
            if not isinstance(wanted, dict):
                _archive_unsafe("member mismatch", actual["name"], "header does not match the archive index")
            try:
                wanted_size = int(wanted.get("size", -1))
                wanted_mode = int(wanted.get("mode", -1))
            except (TypeError, ValueError, OverflowError):
                _archive_unsafe("member mismatch", actual["name"], "header does not match the archive index")
            if wanted.get("name") != actual["name"] or wanted_size != actual["size"]:
                _archive_unsafe("member mismatch", actual["name"], "header does not match the archive index")
            if wanted_mode != int(actual["mode"]):
                _archive_unsafe("member mismatch", actual["name"], "member mode does not match the archive index")
            if wanted.get("sha256") != actual["sha256"]:
                _archive_unsafe("sha256 tamper", actual["name"], "digest does not match the archive index")
        digest, peak_file = _fd_sha256(fd, chunk=chunk)
        finished = os.fstat(fd)
        if _archive_identity(finished) != identity:
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive changed while it was read")
        try:
            current = os.lstat(path)
        except OSError:
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive path changed while it was read")
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive path was replaced while it was read")
        return {
            "ok": True,
            "path": str(path),
            "sha256": digest,
            "size": archive_size,
            "member_count": len(records),
            "members": records,
            "index": index,
            "bundle_kind": index.get("bundle_kind"),
            "peak_buffer": max(peak, peak_file),
            "accepted_unsafe": {name: 0 for name in UNSAFE_MEMBER_CLASSES},
            "provenance_payloads": provenance_payloads,
            "identity": {
                "dev": opened.st_dev,
                "ino": opened.st_ino,
                "size": opened.st_size,
            },
        }
    finally:
        os.close(fd)


def refused_acceptance(cases):
    """Summed acceptance over malicious archives: one that refuses admits nothing.

    Each case is an archive path carrying one malicious member class. A case
    that raises `RESTORE_ARCHIVE_UNSAFE` contributed zero accepted members; any
    other outcome counts as accepted, so a clean refusal sum is always 0.
    """
    accepted = 0
    for probe in cases:
        try:
            archive_preflight(probe)
        except BackupError as exc:
            if exc.code == RESTORE_ARCHIVE_UNSAFE:
                continue
            raise
        accepted += 1
    return accepted


def _embedded_authority(preflight):
    payload = (preflight.get("provenance_payloads") or {}).get(PROVENANCE_DIR + "/" + AUTHORITY_ARTIFACT)
    if not payload:
        return None
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def archive_provenance(archive_path, preflight=None, live_manifest=None):
    """Read the embedded manifest strictly as `provenance-only` provenance.

    The embedded document is never executed, adopted or merged into the live
    deployment manifest: no flag, hook, path or authority anchor is ever taken
    from it. The returned record keeps `classification="provenance-only"` and
    `adopted=False` so no caller can mistake it for the target manifest.
    A conflicting embedded deployment id or generation is reported and still
    not adopted.
    """
    preflight = preflight or archive_preflight(archive_path)
    index = preflight["index"]
    provenance_members = sorted(
        member["name"]
        for member in preflight["members"]
        if member["name"].startswith(PROVENANCE_DIR + "/")
    )
    embedded = _embedded_authority(preflight)
    conflict = False
    if isinstance(live_manifest, dict) and isinstance(embedded, dict):
        for key in ("deployment_id", "generation"):
            if key in embedded and key in live_manifest and embedded.get(key) != live_manifest.get(key):
                conflict = True
    return {
        "classification": PROVENANCE_ONLY,
        "adopted": False,
        "source": "archive-embedded-manifest",
        "archive": preflight["path"],
        "archive_sha256": preflight["sha256"],
        "bundle_kind": index.get("bundle_kind"),
        "member_count": len(index.get("members") or ()),
        "provenance_members": provenance_members,
        "document": index,
        "embedded_authority": embedded,
        "conflict": conflict,
    }


def has_existing_data(*roots):
    """True when any target root already holds data the restore would destroy."""
    for root in roots:
        if root is None:
            continue
        path = Path(root)
        if path.is_symlink():
            return True
        if path.is_dir():
            if any(path.iterdir()):
                return True
        elif path.exists() and path.stat().st_size > 0:
            return True
    return False


def assert_confirm_destroy(existing, *, confirm_destroy, assume_yes=False):
    """Existing data demands the explicit `--confirm-destroy`; `--yes` never suffices."""
    if confirm_destroy is not True and confirm_destroy is not False:
        raise BackupError(
            RESTORE_CONFIRM_DESTROY_REQUIRED,
            "confirm_destroy must be the literal boolean True or False",
        )
    if existing and confirm_destroy is not True:
        raise BackupError(
            RESTORE_CONFIRM_DESTROY_REQUIRED,
            "existing data requires the explicit --confirm-destroy flag; --yes alone never destroys data",
        )
    return {
        "existing": bool(existing),
        "confirm_destroy": confirm_destroy is True,
        "assume_yes": bool(assume_yes),
    }


def _close_owned_client(client):
    closer = getattr(client, "close", None)
    if callable(closer):
        closer()


def _probe_row_flag(row, column):
    if not isinstance(row, dict) or column not in row:
        return False
    return row.get(column) is True


def assert_unrelated_database_isolated(pg, name):
    """Database `B` must be catalog-visible and accept a real read-only connection."""
    rows = pg.query("SELECT datname FROM pg_database WHERE datname = %s", (name,))
    if not rows or len(rows) != 1 or (rows[0] or {}).get("datname") != name:
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
            "unrelated database %s on the same instance is not reachable" % name,
        )
    connector = getattr(pg, "connect_readonly", None)
    if connector is None:
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
            "unrelated database %s has no read-only connection" % name,
        )
    client = None
    owned = False
    try:
        try:
            client = connector(name)
        except Exception as exc:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s refused a read-only connection: %s" % (name, exc),
            )
        if client is None or client is False:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s refused a read-only connection" % name,
            )
        owned = True
        connected = getattr(client, "database", None)
        if connected is not None and connected != name:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s was probed through a connection to %s" % (name, connected),
            )
        probe = getattr(client, "query", None)
        if not callable(probe):
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s has no read-only query" % name,
            )
        try:
            rows = probe(UNRELATED_DB_PROBE_SQL, (name,))
        except Exception as exc:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s refused a read-only query: %s" % (name, exc),
            )
        if not isinstance(rows, (list, tuple)) or not rows or not isinstance(rows[0], dict):
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s returned an unusable probe row" % name,
            )
        row = rows[0]
        if not _probe_row_flag(row, "ok") or not _probe_row_flag(row, "matched") or not _probe_row_flag(row, "readonly"):
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s did not answer the read-only probe" % name,
            )
        return {"database": name, "catalog": True, "healthy": True, "readonly": True}
    finally:
        if owned:
            _close_owned_client(client)


def _capability_is_true(rows, column):
    if not rows or not isinstance(rows[0], dict) or column not in rows[0]:
        return False
    return rows[0].get(column) is True


def _direct_control_connect(pg, maintenance_db):
    connector = getattr(pg, "control_connect", None)
    if connector is None:
        raise BackupError(
            "EXTERNAL_PG_CONTROL_UNREACHABLE",
            "the driver cannot open a direct control connection",
        )
    try:
        result = connector(maintenance_db)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(
            "EXTERNAL_PG_CONTROL_UNREACHABLE",
            "direct control connection to %s failed: %s" % (maintenance_db, exc),
        )
    if result is not True:
        raise BackupError(
            "EXTERNAL_PG_CONTROL_UNREACHABLE",
            "direct control connection to %s did not succeed" % maintenance_db,
        )
    return True


def restore_external_pg_preflight(pg, managed_dbs, managed_roles, maintenance_db, *, unrelated_db=None):
    """Canonical restore (5)-(8): `CREATEROLE`, `pg_signal_backend`, control link, DB `B`.

    Capability columns must be the boolean `True`. The control check opens a
    direct connection to the maintenance database; a working query session is
    not enough. Database `B` is required, must lie outside the managed scope,
    and must accept a read-only connection.
    """
    managed_dbs = list(managed_dbs)
    managed_roles = list(managed_roles)
    if not maintenance_db:
        raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", "maintenance database is required")
    if maintenance_db in managed_dbs:
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "managed databases include the maintenance database")
    if not unrelated_db:
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
            "external restore admission requires an unrelated database B",
        )
    if unrelated_db in managed_dbs or unrelated_db == maintenance_db:
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
            "database %s is managed and cannot serve as the isolation probe" % unrelated_db,
        )
    checks = []
    for name, sql, code, column in RESTORE_PG_CHECKS:
        rows = pg.query(sql, ())
        ok = _capability_is_true(rows, column)
        checks.append({"name": name, "sql": sql, "ok": ok, "code": None if ok else code, "rows": rows})
        if not ok:
            raise BackupError(code, "external PG preflight refused: %s" % name)
    _direct_control_connect(pg, maintenance_db)
    checks.append({
        "name": "control_connect",
        "sql": None,
        "ok": True,
        "code": None,
        "rows": [],
        "maintenance_db": maintenance_db,
    })
    try:
        shared = pg.query(SHARED_ROLE_SQL, (managed_roles, managed_dbs))
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(
            "EXTERNAL_PG_SHARED_ROLE",
            "shared-role catalog query failed: %s" % exc,
        )
    if not isinstance(shared, (list, tuple)):
        raise BackupError("EXTERNAL_PG_SHARED_ROLE", "shared-role catalog returned no row set")
    if shared:
        raise BackupError("EXTERNAL_PG_SHARED_ROLE", "a managed role is shared outside the project")
    checks.append({"name": "non_shared_roles", "sql": SHARED_ROLE_SQL, "ok": True, "code": None, "rows": shared})
    try:
        sessions = pg.query(ROLE_SESSION_SQL, (managed_roles, managed_dbs, managed_roles))
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(
            "EXTERNAL_PG_ROLE_SESSION_OUTSIDE",
            "managed-role session query failed: %s" % exc,
        )
    if not isinstance(sessions, (list, tuple)):
        raise BackupError(
            "EXTERNAL_PG_ROLE_SESSION_OUTSIDE",
            "managed-role session query returned no row set",
        )
    if sessions:
        raise BackupError(
            "EXTERNAL_PG_ROLE_SESSION_OUTSIDE",
            "a managed role holds a session outside the managed databases",
        )
    checks.append({"name": "role_sessions", "sql": ROLE_SESSION_SQL, "ok": True, "code": None, "rows": sessions})
    isolation = assert_unrelated_database_isolated(pg, unrelated_db)
    checks.append({
        "name": "unrelated_database",
        "sql": "SELECT datname FROM pg_database WHERE datname = %s",
        "ok": True,
        "code": None,
        "rows": [],
    })
    return {
        "ok": True,
        "checks": checks,
        "maintenance_db": maintenance_db,
        "managed_roles": managed_roles,
        "unrelated_db": isolation,
    }


def _usable_target_roots(target_roots):
    if target_roots is None:
        return None
    if not isinstance(target_roots, (list, tuple)):
        raise BackupError(
            RESTORE_EXISTING_DATA_REQUIRED,
            "target_roots must be a non-empty sequence of usable paths",
        )
    usable = []
    for root in target_roots:
        if root is None or root is False or str(root) == "":
            continue
        usable.append(root)
    if not usable:
        raise BackupError(
            RESTORE_EXISTING_DATA_REQUIRED,
            "target_roots is empty or unusable; admission never assumes the target is empty",
        )
    return usable


def _resolve_existing_data(existing_data, target_roots):
    roots = _usable_target_roots(target_roots)
    rooted = has_existing_data(*tuple(roots)) if roots is not None else None
    if existing_data is None and rooted is None:
        raise BackupError(
            RESTORE_EXISTING_DATA_REQUIRED,
            "restore admission requires existing_data or the target roots",
        )
    if existing_data is not None and existing_data is not True and existing_data is not False:
        raise BackupError(
            RESTORE_EXISTING_DATA_REQUIRED,
            "existing_data must be an explicit boolean",
        )
    flagged = existing_data is True
    return bool(flagged or rooted)


def _load_live_manifest(manifest_path):
    if isinstance(manifest_path, dict):
        return manifest_path
    path = Path(manifest_path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


def restore_admission(
    manifest_path,
    *,
    docker=None,
    authority_root,
    archive_path,
    existing_data=None,
    target_roots=None,
    confirm_destroy=False,
    assume_yes=False,
    pg=None,
    managed_dbs=(),
    managed_roles=(),
    maintenance_db=None,
    unrelated_db=None,
    project=None,
):
    """Canonical restore (1)-(3): read-only admission before any disk write.

    (1) the operation-indexed write authority, (2) the archive admission
    preflight and its `provenance-only` reading, (3) the explicit
    `--confirm-destroy` gate, plus the four external-PG capabilities when a
    driver is handed in. `existing_data` or `target_roots` is required.
    Nothing here writes: the report carries `committed=False` and an empty
    `writes` list.
    """
    authority = restore_preflight_gate(manifest_path, authority_root=authority_root, project=project, docker=docker)
    archive = archive_preflight(archive_path)
    assert_bundle_kind({"index": archive["index"]}, BUNDLE_KIND_BACKUP)
    existing = _resolve_existing_data(existing_data, target_roots)
    confirm = assert_confirm_destroy(
        existing, confirm_destroy=confirm_destroy, assume_yes=assume_yes
    )
    provenance = archive_provenance(
        archive_path,
        preflight=archive,
        live_manifest=_load_live_manifest(manifest_path),
    )
    report = {
        "ok": True,
        "authority": authority,
        "op": RESTORE_OP,
        "project": _independent_restore_project(authority_root, project),
        "authority_root": str(authority_root),
        "archive": {
            "path": archive["path"],
            "sha256": archive["sha256"],
            "member_count": archive["member_count"],
            "peak_buffer": archive["peak_buffer"],
            "accepted_unsafe": dict(archive["accepted_unsafe"]),
            "identity": dict(archive["identity"]),
        },
        "confirm": confirm,
        "provenance": provenance,
        "external_pg": None,
        "committed": False,
        "writes": [],
    }
    if pg is not None:
        report["external_pg"] = restore_external_pg_preflight(
            pg,
            managed_dbs,
            managed_roles,
            maintenance_db,
            unrelated_db=unrelated_db,
        )
    return report


def parse_restore_args(argv):
    """Parse the `restore` command line into its options dictionary."""
    options = {
        "confirm_destroy": False,
        "assume_yes": False,
        "non_interactive": False,
        "provenance_only": False,
        "target_server_address": None,
        "archive": None,
    }
    pending = [str(item) for item in argv]
    while pending:
        token = pending.pop(0)
        if token == RESTORE_OP:
            continue
        if token == "--non-interactive":
            options["non_interactive"] = True
            continue
        if token == "--yes":
            options["assume_yes"] = True
            continue
        if token == "--confirm-destroy":
            options["confirm_destroy"] = True
            continue
        if token == "--provenance-only":
            options["provenance_only"] = True
            continue
        if token == "--target-server-address":
            if not pending:
                raise BackupError("MISSING_VALUE", "--target-server-address needs a value")
            options["target_server_address"] = pending.pop(0)
            continue
        if token.startswith("-"):
            raise BackupError("UNKNOWN_ARGUMENT", "unknown restore argument %r" % token)
        if options["archive"] is not None:
            raise BackupError("UNRESOLVED_ARGUMENT", "unexpected argument %r" % token)
        options["archive"] = token
    return options


def restore_entry(options, *, out=None, err=None, drivers=None):
    out = out or sys.stdout
    err = err or sys.stderr
    channel = None
    try:
        if not options.get("confirm_destroy") and not options.get("provenance_only"):
            raise BackupError("CONFIRM_DESTROY_REQUIRED")
        archive = options.get("archive")
        if not archive or not Path(archive).is_file():
            raise BackupError(RESTORE_ARCHIVE_MISSING)
        if options.get("provenance_only"):
            print(json.dumps(archive_provenance(archive), sort_keys=True, default=str), file=out)
            return 0
        if drivers is None:
            params = dict(default_restore_drivers(
                archive, target_server_address=options.get("target_server_address"),
            ) or {})
        else:
            params = dict(drivers)
        if drivers is None:
            # Opened for this call only; it holds the target database URL.
            channel = (params.get("target") or {}).get("database_url_channel")
        if not params:
            raise BackupError("RESTORE_DRIVERS_REQUIRED")
        if "archive_path" in params and str(params["archive_path"]) != str(archive):
            raise BackupError("RESTORE_ARCHIVE_CONFLICT")
        params.update(archive_path=archive, confirm_destroy=True, assume_yes=options["assume_yes"])
        if options.get("target_server_address"):
            params["target_server_address"] = options["target_server_address"]
        result = run_restore(**params)
    except BackupError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    finally:
        if channel is not None:
            channel.close()
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


def restore_cli(argv, *, out=None, err=None, drivers=None):
    """`deploy-local.sh restore ...` helper entry. Returns the process exit code.

    A closed helper refuses with `RESTORE_NOT_YET_ENABLED` before a driver is
    consulted. The public CLI parses the route first and exits 78 for the same
    closed gate.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    code = gate_refusal_code(RESTORE_OP)
    if code:
        print(json.dumps(BackupError(code, "%s is not open in this snapshot" % RESTORE_OP).as_dict()), file=err)
        return 2
    try:
        options = parse_restore_args(argv)
    except BackupError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    return restore_entry(options, out=out, err=err, drivers=drivers)



TAR_BLOCK = 512


TAR_HEADER_BODY_MAX_BYTES = 1024 * 1024


def _tar_number(raw):
    """ustar octal, or a positive GNU base-256 size."""
    if raw and raw[0] & 0x80:
        value = 0
        for byte in raw[1:]:
            value = (value << 8) + byte
        return value
    return _tar_octal(raw, "size")


def _parse_pax_records(body):
    records = {}
    index = 0
    while index < len(body):
        space = body.find(b" ", index)
        if space < 0 or space == index:
            break
        try:
            length = int(body[index:space])
        except ValueError:
            _archive_unsafe("corrupt archive", "pax", "pax record length is not decimal")
        if length <= 0 or index + length > len(body):
            _archive_unsafe("corrupt archive", "pax", "pax record is truncated")
        record = body[index + (space - index) + 1:index + length]
        if record.endswith(b"\n"):
            record = record[:-1]
        if b"=" in record:
            key, value = record.split(b"=", 1)
            records[key.decode("utf-8", "surrogateescape")] = value
        index += length
    return records


def _pax_size(records):
    raw = records.get("size")
    if raw is None:
        return None
    try:
        return int(raw.decode("ascii"))
    except (UnicodeDecodeError, ValueError):
        _archive_unsafe("corrupt archive", "pax", "pax size is not an integer")


def _refuse_unbounded_tar_headers(fd, free_bytes):
    """Walk gzip tar headers on a duplicate of the already-checked descriptor."""
    header_types = {b"L", b"K", b"x", b"g", b"X"}
    total = 0
    global_pax = {}
    dup = os.dup(fd)
    os.lseek(dup, 0, os.SEEK_SET)
    raw_file = os.fdopen(dup, "rb")
    try:
        try:
            with gzip.GzipFile(fileobj=raw_file) as raw:
                while True:
                    header = raw.read(TAR_BLOCK)
                    if not header:
                        break
                    if len(header) < TAR_BLOCK:
                        _archive_unsafe("corrupt archive", "header", "truncated tar header")
                    if header == b"\x00" * TAR_BLOCK:
                        continue
                    ustar_size = _tar_number(header[124:136])
                    typeflag = header[156:157] or b"0"
                    name = header[0:100].split(b"\x00", 1)[0].decode("utf-8", "replace") or "header"
                    if ustar_size < 0:
                        _archive_unsafe("compression bomb", name, "declared size %s" % ustar_size)
                    local_pax = {}
                    if typeflag in {b"x", b"X", b"g"}:
                        if ustar_size > TAR_HEADER_BODY_MAX_BYTES:
                            _archive_unsafe(
                                "compression bomb", name,
                                "tar header body %s exceeds %d bytes" % (ustar_size, TAR_HEADER_BODY_MAX_BYTES),
                            )
                        body = _read_exact(raw, _padded(ustar_size), name)[:ustar_size]
                        total += _padded(ustar_size)
                        parsed = _parse_pax_records(body)
                        if typeflag == b"g":
                            global_pax.update(parsed)
                        else:
                            local_pax = parsed
                        header = raw.read(TAR_BLOCK)
                        if len(header) < TAR_BLOCK:
                            _archive_unsafe("corrupt archive", name, "truncated tar header")
                        if header == b"\x00" * TAR_BLOCK:
                            continue
                        ustar_size = _tar_number(header[124:136])
                        typeflag = header[156:157] or b"0"
                        name = header[0:100].split(b"\x00", 1)[0].decode("utf-8", "replace") or "header"
                        path_override = local_pax.get("path") or global_pax.get("path")
                        if path_override is not None:
                            name = path_override.decode("utf-8", "surrogateescape")
                    elif typeflag in {b"L", b"K"} and ustar_size > TAR_HEADER_BODY_MAX_BYTES:
                        _archive_unsafe(
                            "compression bomb", name,
                            "tar header body %s exceeds %d bytes" % (ustar_size, TAR_HEADER_BODY_MAX_BYTES),
                        )
                    if "\x00" in name:
                        _archive_unsafe("unsafe path", name, "NUL byte in member name")
                    merged = dict(global_pax)
                    merged.update(local_pax)
                    override = _pax_size(merged)
                    size = ustar_size if override is None else override
                    if size < 0 or size > free_bytes:
                        _archive_unsafe("compression bomb", name, "declared size %s exceeds available space" % size)
                    if typeflag in header_types and size > TAR_HEADER_BODY_MAX_BYTES:
                        _archive_unsafe(
                            "compression bomb", name,
                            "tar header body %s exceeds %d bytes" % (size, TAR_HEADER_BODY_MAX_BYTES),
                        )
                    padded = _padded(size)
                    while padded:
                        take = min(padded, STREAM_CHUNK)
                        _read_exact(raw, take, name)
                        padded -= take
                    total += _padded(size)
                    if total > free_bytes:
                        _archive_unsafe("compression bomb", name, "streamed size exceeds available space")
        except BackupError:
            raise
        except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
            _archive_unsafe("corrupt archive", "archive", str(exc))
    finally:
        try:
            raw_file.close()
        except Exception:
            pass
        os.lseek(fd, 0, os.SEEK_SET)


def _padded(size):
    return ((size + TAR_BLOCK - 1) // TAR_BLOCK) * TAR_BLOCK


def _read_exact(raw, size, name):
    remaining = size
    chunks = []
    while remaining:
        block = raw.read(min(remaining, STREAM_CHUNK))
        if not block:
            _archive_unsafe("corrupt archive", name, "truncated tar body")
        chunks.append(block)
        remaining -= len(block)
    return b"".join(chunks)


def _unsafe_counts_for_records(records):
    counts = {name: 0 for name in UNSAFE_MEMBER_CLASSES}
    seen = set()
    for record in records:
        name = record.get("name") or ""
        kind = record.get("kind") or "file"
        if name.startswith("/") or name.startswith("\\") or _drive_prefix(name) or ".." in name.replace("\\", "/").split("/"):
            counts["absolute"] += 1
        if kind in ("symlink", "hardlink"):
            counts["link"] += 1
        key = restore_member_collision_key(name)
        if key in seen:
            counts["duplicate"] += 1
        seen.add(key)
        if int(record.get("size") or 0) < 0:
            counts["bomb"] += 1
        if record.get("tamper"):
            counts["tamper"] += 1
    return counts


def archive_safety(archive_path):
    try:
        report = archive_preflight(archive_path)
    except BackupError as exc:
        if exc.code != RESTORE_ARCHIVE_UNSAFE:
            raise
        return {
            "path": str(archive_path),
            "ok": False,
            "refused": exc.code,
            "detail": exc.message,
            "accepted_unsafe": {name: 0 for name in UNSAFE_MEMBER_CLASSES},
        }
    outcome = dict(report)
    outcome["refused"] = None
    outcome["detail"] = ""
    outcome["accepted_unsafe"] = dict(report.get("accepted_unsafe") or _unsafe_counts_for_records(report.get("members") or []))
    return outcome


def unsafe_acceptance(cases):
    accepted = 0
    for probe in cases:
        outcome = archive_safety(probe)
        if outcome["ok"]:
            accepted += 1
        accepted += sum(outcome["accepted_unsafe"].values())
    return accepted



RESTORE_ROLLBACK_TAG = "mega2-rollback-restore/%s/%s:%s"


RESTORE_WRITER_RETRY = 5


RESTORE_WRITER_RETRY_SECONDS = 0.01


RESTORE_DRAIN_ORDER = ("revoke", "stop", "terminate", "prepared", "writers")


RESTORE_TX_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


RESTORE_DB_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


INSTALLER_APPLICATION_NAME = "mega2-restore-installer"


OLD_GEN_BACKENDS_SQL = (
    "SELECT pid, usename, datname, backend_type, application_name, backend_start "
    "FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid()"
)


INSTALLER_BACKEND_SQL = (
    "SELECT pid, application_name, backend_start FROM pg_stat_activity "
    "WHERE pid = ANY(%s) AND datname = ANY(%s) AND pid <> pg_backend_pid() "
    "AND backend_type = 'client backend' AND application_name = %s"
)


UNRELATED_DB_WRITE_BEGIN = "BEGIN"


UNRELATED_DB_WRITE_CREATE = "CREATE TEMP TABLE mega2_restore_b_probe (n integer)"


UNRELATED_DB_WRITE_INSERT = "INSERT INTO mega2_restore_b_probe (n) VALUES (1)"


UNRELATED_DB_WRITE_SELECT = "SELECT n FROM mega2_restore_b_probe"


UNRELATED_DB_WRITE_ROLLBACK = "ROLLBACK"


def restore_fence_state_path(authority_root):
    """`restore-fence-state.json` lives `0600` inside the `0700` project directory."""
    return Path(authority_root) / RESTORE_FENCE_STATE_NAME


def restore_fence_document(tx_id, containers, external_pg_lock_state, *, expected_services=(), created_at=None,
                           docker=None):
    """The old-generation tuple: the 11-field service snapshot plus the PG preimage."""
    _assert_restore_tx_id(tx_id)
    services = {}
    for raw in containers:
        snapshot = service_snapshot(raw, docker=docker)
        name = (raw.get("Name") or "").lstrip("/") or snapshot["service"]
        if name in services or any(item["service"] == snapshot["service"] for item in services.values()):
            raise _snapshot_incomplete("duplicate restore service")
        services[name] = snapshot
    absent = sorted(set(expected_services) - set(services) - {item["service"] for item in services.values()})
    return {
        "schema": RESTORE_FENCE_SCHEMA,
        "tx_id": tx_id,
        "op": RESTORE_OP,
        "created_at": created_at or utc_now(),
        "services": services,
        "compose_services": {name: item["service"] for name, item in services.items()},
        "restart_retry_limits": {name: item["max_retry_count"] for name, item in services.items()
                                 if item["restart_policy"] == "on-failure"},
        "absent_services": absent,
        "external_pg_lock_state": dict(external_pg_lock_state or {}),
    }


def validate_restore_fence_state(document):
    """Refuse a restore fence state that is not the old-generation 11-field tuple."""
    if not isinstance(document, dict) or document.get("schema") != RESTORE_FENCE_SCHEMA:
        raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "unexpected restore fence state schema")
    if document.get("op") != RESTORE_OP:
        raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "restore fence state must carry op=restore")
    _assert_restore_tx_id(document.get("tx_id"))
    services = document.get("services") or {}
    if not services:
        raise BackupError("RESTORE_FENCE_STATE_EMPTY", "restore fence state carries no service snapshot")
    absent = list(document.get("absent_services") or ())
    if set(absent) & set(services):
        raise BackupError("RESTORE_FENCE_STATE_EMPTY", "absent and present services overlap")
    for name, snapshot in services.items():
        if not isinstance(snapshot, dict) or snapshot.get("service") != (document.get("compose_services") or {}).get(name, name):
            raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "service snapshot name does not match its key")
        if not snapshot.get("cid") or not snapshot.get("image_id"):
            raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "service snapshot lacks container or image id")
    for name, snapshot in services.items():
        if sorted(snapshot) != sorted(SERVICE_SNAPSHOT_FIELDS):
            raise BackupError("SERVICE_SNAPSHOT_INCOMPLETE", "service %s is not the 11-field snapshot" % name)
    if "external_pg_lock_state" not in document:
        raise BackupError("RESTORE_FENCE_STATE_LOCK_MISSING", "missing external_pg_lock_state")
    return document


def read_restore_fence_state(authority_root):
    path = restore_fence_state_path(authority_root)
    if path.is_symlink() or not path.is_file():
        raise BackupError("RESTORE_FENCE_STATE_MISSING", "no %s under the authority root" % RESTORE_FENCE_STATE_NAME)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "restore fence state is unreadable: %s" % exc)
    return validate_restore_fence_state(document)


def _publish_restore_fence_exclusive(path, payload):
    """Publish `payload` with a unique staging file and atomic no-replace link."""
    ensure_private_dir(path.parent)
    staged = path.with_name(".%s.%s.tmp" % (path.name, os.urandom(8).hex()))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    handle = os.open(staged, flags, 0o600)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, ARCHIVE_MODE)
        try:
            os.link(staged, path)
            created = True
        except FileExistsError:
            created = False
        parent = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if staged.exists():
            staged.unlink()
    return created


def _require_fence_winner(stored, document):
    """The published fence must be this transaction's own before anything uses it."""
    if stored.get("tx_id") != document.get("tx_id"):
        raise BackupError(
            "RESTORE_FENCE_TX_MISMATCH",
            "restore fence is owned by %s, not %s" % (stored.get("tx_id"), document.get("tx_id")),
        )
    return stored


def open_restore_fence_state(authority_root, document):
    """Write the restore fence state once; a re-entered restore never overwrites it."""
    validate_restore_fence_state(document)
    path = restore_fence_state_path(authority_root)
    payload = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if path.exists() or path.is_symlink():
        stored = _require_fence_winner(read_restore_fence_state(authority_root), document)
        raw = path.read_bytes()
        return {
            "path": path,
            "written": False,
            "reused": True,
            "bytes": len(raw),
            "document": stored,
        }
    created = _publish_restore_fence_exclusive(path, payload)
    raw = path.read_bytes()
    stored = validate_restore_fence_state(json.loads(raw.decode("utf-8")))
    if not created:
        _require_fence_winner(stored, document)
    return {
        "path": path,
        "written": created,
        "reused": not created,
        "bytes": len(raw),
        "document": stored,
    }


def _same_authority_root(left, right):
    if left is None or right is None:
        return False
    return os.path.abspath(str(left)) == os.path.abspath(str(right))


def _admission_is_complete(admission, authority_root):
    if not isinstance(admission, dict):
        return False
    if admission.get("ok") is not True or admission.get("committed") is not False:
        return False
    if admission.get("writes") != []:
        return False
    if admission.get("op") != RESTORE_OP:
        return False
    if not _same_authority_root(admission.get("authority_root"), authority_root):
        return False
    authority = admission.get("authority")
    archive = admission.get("archive")
    confirm = admission.get("confirm")
    if not isinstance(authority, dict) or authority.get("allowed") is not True:
        return False
    if not isinstance(archive, dict) or not SHA256_HEX_RE.match(str(archive.get("sha256") or "")):
        return False
    if not isinstance(confirm, dict) or "confirm_destroy" not in confirm or "existing" not in confirm:
        return False
    if type(confirm.get("existing")) is not bool:
        return False
    if confirm.get("confirm_destroy") is not True and confirm.get("confirm_destroy") is not False:
        return False
    if confirm.get("existing") and confirm.get("confirm_destroy") is not True:
        return False
    external_pg = admission.get("external_pg")
    if isinstance(external_pg, dict) and external_pg.get("ok") is not True:
        return False
    return True


def open_restore_fence_after_preflight(admission, authority_root, document):
    """Persist the fence state only after a destination-bound read-only admission."""
    if not _admission_is_complete(admission, authority_root):
        raise BackupError("RESTORE_ADMISSION_INCOMPLETE", "the restore fence state needs a read-only admission first")
    if not isinstance(document, dict) or document.get("op") != RESTORE_OP:
        raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "restore fence state must carry op=restore")
    document = dict(document)
    document["authority_root"] = str(Path(authority_root).absolute())
    document["project"] = _independent_restore_project(authority_root, admission.get("project"))
    archive = admission.get("archive") or {}
    document["admitted_archive"] = {
        "sha256": archive.get("sha256"),
        "identity": dict(archive.get("identity") or {}),
    }
    return open_restore_fence_state(authority_root, document)


def _assert_restore_tx_id(tx_id):
    text = "" if tx_id is None else str(tx_id)
    if not RESTORE_TX_ID_RE.fullmatch(text) or ".." in text:
        raise BackupError("RESTORE_TX_ID_INVALID", "restore tx_id is not a Docker tag token: %r" % tx_id)
    return text


def restore_rollback_tag(project, service, tx_id):
    """Immutable project-scoped rollback tag; never the shared floating `:latest`."""
    _assert_restore_tx_id(tx_id)
    tag = RESTORE_ROLLBACK_TAG % (project, service, tx_id)
    if tag.endswith(":latest") or tag.endswith("/latest"):
        raise BackupError("SHARED_LATEST_MUTATION", "rollback tag must not reuse the shared :latest tag")
    return tag


def _rollback_lock_path(authority_root, project, tx_id):
    return Path(authority_root) / (".rollback-%s-%s.lock" % (project, tx_id))


_ROLLBACK_LOCKS = {}


_ROLLBACK_LOCKS_GUARD = threading.Lock()


def _rollback_lock_for(docker, project, tx_id):
    target = getattr(docker, "daemon_id", None) or getattr(docker, "base_url", None) or "default"
    key = (str(target), str(project), str(tx_id))
    with _ROLLBACK_LOCKS_GUARD:
        return _ROLLBACK_LOCKS.setdefault(key, threading.Lock())


def _inspect_image_id(docker, ref):
    """Only an explicit not-found permits recovery to recreate a tag."""
    rc, out, err = docker.run(["image", "inspect", ref])
    if rc:
        return ("absent" if _image_inspect_absent(err) else "uncertain"), None
    try:
        payload = json.loads(out)
    except (TypeError, ValueError):
        return "uncertain", None
    if isinstance(payload, list) and len(payload) == 1:
        payload = payload[0]
    image = payload.get("Id") if isinstance(payload, dict) else None
    return ("present", image) if isinstance(image, str) and image else ("uncertain", None)


def tag_restore_containers(docker, fence_state, tx_id, *, project="mega2", authority_root=None):
    """Pin every existing container image; an existing tag keeps its first image id."""
    validate_restore_fence_state(fence_state)
    _assert_restore_tx_id(tx_id)
    if fence_state.get("tx_id") != tx_id:
        raise BackupError("ROLLBACK_TAG_FAILED", "rollback tag tx_id does not match the fence state")
    shared_lock = _rollback_lock_for(docker, project, tx_id)
    shared_lock.acquire()
    lock_fd = None
    if authority_root is not None:
        ensure_private_dir(authority_root)
        lock_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        lock_fd = os.open(str(_rollback_lock_path(authority_root, project, tx_id)), lock_flags, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
        tags = {}
        for name in _present_services(fence_state):
            snapshot = fence_state["services"][name]
            tag = restore_rollback_tag(project, name, tx_id)
            status, current = _inspect_image_id(docker, tag)
            if status == "uncertain":
                raise BackupError("ROLLBACK_TAG_INSPECT_UNCERTAIN", "rollback tag %s could not be inspected" % tag)
            if status == "present" and current != snapshot["image_id"]:
                raise BackupError(
                    "ROLLBACK_TAG_FAILED",
                    "rollback tag %s already points at %s" % (tag, current),
                )
            if status == "absent":
                rc, out, err = docker.run(["tag", snapshot["image_id"], tag])
                if rc != 0:
                    raise BackupError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: %s" % (name, err.strip()))
            verified, pinned = _inspect_image_id(docker, tag)
            if verified != "present" or pinned != snapshot["image_id"]:
                raise BackupError("ROLLBACK_TAG_FAILED", "rollback tag %s does not match the recorded image" % tag)
            tags[name] = tag
        fence_state["rollback_tags"] = tags
        return tags
    finally:
        if lock_fd is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        shared_lock.release()


def render_restore_rollback_compose(fence_state, tx_id, *, project="mega2"):
    """Deterministic compose text that references recorded rollback tags only."""
    _assert_restore_tx_id(tx_id)
    if fence_state.get("tx_id") != tx_id:
        raise BackupError("ROLLBACK_TAG_FAILED", "rollback compose tx_id does not match the fence state")
    tags = fence_state.get("rollback_tags") or {}
    lines = [
        "# %s" % rollback_compose_name(tx_id),
        "# fixed before the stop window; every image is the project rollback tag",
        "services:",
    ]
    for name in _present_services(fence_state):
        tag = tags.get(name)
        expected = restore_rollback_tag(project, name, tx_id)
        if not tag:
            raise BackupError("ROLLBACK_TAG_FAILED", "service %s has no recorded rollback tag" % name)
        if tag != expected:
            raise BackupError("ROLLBACK_TAG_FAILED", "service %s tag %s does not match %s" % (name, tag, expected))
        lines.append("  %s:" % name)
        lines.append("    image: %s" % tag)
        lines.append("    pull_policy: never")
        lines.append("    network_mode: none")
    text = "\n".join(lines) + "\n"
    if ":latest" in text:
        raise BackupError("SHARED_LATEST_MUTATION", "rollback compose must not reference the shared :latest tag")
    return text


def write_restore_rollback_compose(authority_root, fence_state, tx_id, *, project="mega2"):
    """Atomically write `rollback-compose-<tx_id>.yml` before any container stops."""
    _assert_restore_tx_id(tx_id)
    path = rollback_compose_path(authority_root, tx_id)
    text = render_restore_rollback_compose(fence_state, tx_id, project=project)
    write_private_file(path, text)
    written = path.read_text(encoding="utf-8")
    if written != text:
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "rollback compose write did not persist the expected bytes")
    fence_state["rollback_compose"] = path.name
    return path


def barrier_failure_count(barrier):
    """Services lacking `restart=no` plus three-field inspect failures."""
    failures = 0
    for name, fields in sorted(barrier.items()):
        if not (fields.get("running") is False and fields.get("restart_policy") == "no"
                and fields.get("status") in STOPPED_STATES):
            failures += 1
    return failures


def _installer_identity_map(installer_identity):
    mapped = {}
    for item in installer_identity or ():
        if not isinstance(item, dict):
            continue
        pid = item.get("pid")
        application_name = item.get("application_name")
        backend_start = item.get("backend_start")
        if type(pid) is int and application_name and backend_start:
            mapped[pid] = {"application_name": application_name, "backend_start": backend_start}
    return mapped


def _proven_installer_pids(pg, managed_dbs, installer_identity):
    wanted = _installer_identity_map(installer_identity)
    if not wanted:
        return set()
    rows = pg.query(
        INSTALLER_BACKEND_SQL,
        (sorted(wanted), list(managed_dbs), INSTALLER_APPLICATION_NAME),
    )
    proven = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = row.get("pid")
        expected = wanted.get(pid)
        if expected is None:
            continue
        if row.get("application_name") != expected["application_name"]:
            continue
        if row.get("backend_start") != expected["backend_start"]:
            continue
        if expected["application_name"] != INSTALLER_APPLICATION_NAME:
            continue
        proven.add(pid)
    return proven


def old_generation_backends(pg, managed_dbs, installer_identity=()):
    """Every non-installer backend on `$managed_dbs`, regardless of backend type."""
    rows = pg.query(OLD_GEN_BACKENDS_SQL, (list(managed_dbs),))
    if not isinstance(rows, (list, tuple)):
        raise BackupError("RESTORE_WRITERS_PRESENT", "backend census returned no row set")
    proven = _proven_installer_pids(pg, managed_dbs, installer_identity)
    backends = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("pid")) is not int:
            raise BackupError("RESTORE_WRITERS_PRESENT", "backend census row has no integer pid")
        if row.get("pid") in proven:
            continue
        backends.append(row.get("pid"))
    return sorted(backends)


def restore_prepared_xacts_count(pg, managed_dbs):
    """Require exactly one valid non-null prepared-transaction count."""
    rows = pg.query(PREPARED_XACTS_SQL, (list(managed_dbs),))
    if len(rows) != 1 or not isinstance(rows[0], dict) or rows[0].get("pending") is None:
        raise BackupError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "prepared transaction evidence is missing or ambiguous",
        )
    value = rows[0].get("pending")
    if type(value) is bool:
        raise BackupError("EXTERNAL_PG_PREPARED_XACTS_PRESENT", "prepared count is boolean")
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if type(value) is not int or value < 0:
        raise BackupError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "prepared transaction evidence is missing or ambiguous",
        )
    return value


def _canonical_restore_db(name):
    text = _plain_identifier(name)
    if text != text.lower() or not RESTORE_DB_NAME_RE.match(text):
        raise BackupError("UNSAFE_IDENTIFIER", "restore database identifier is not canonical: %r" % name)
    return text


def _assert_restore_db_scope(managed_dbs, unrelated_db, maintenance_db):
    names = list(managed_dbs)
    if unrelated_db:
        names.append(unrelated_db)
    if maintenance_db:
        names.append(maintenance_db)
    folded = {}
    for name in names:
        canonical = _canonical_restore_db(name)
        key = canonical.casefold()
        previous = folded.get(key)
        if previous is not None and previous != canonical:
            raise BackupError(
                "EXTERNAL_PG_SCOPE_AMBIGUOUS",
                "database identifiers %s and %s collide when case is ignored" % (previous, canonical),
            )
        folded[key] = canonical
    if maintenance_db and (maintenance_db in managed_dbs or maintenance_db == unrelated_db):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "drain scope must exclude the maintenance database")
    if unrelated_db and unrelated_db in managed_dbs:
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_TOUCHED",
            "database %s is managed and cannot stay outside the drain" % unrelated_db,
        )


def _planned_revoke_statements(managed_dbs, apply_order, managed_roles=()):
    order = [db for db in apply_order if db in set(managed_dbs)]
    order.extend(sorted(db for db in managed_dbs if db not in set(order)))
    roles = [_plain_identifier(role) for role in managed_roles]
    suffix = "PUBLIC" + ((", " + ", ".join(roles)) if roles else "")
    return ["REVOKE CONNECT ON DATABASE %s FROM %s" % (_canonical_restore_db(db), suffix) for db in order], order


def _require_lock_preimage(lock_state, managed_dbs):
    managed = list(managed_dbs)
    if not managed:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "drain requires a nonempty managed database scope")
    state = dict(lock_state or {})
    preimage = dict(state.get("preimage") or {})
    apply_order = list(state.get("apply_order") or ())
    if not preimage or not apply_order:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "the fence state carries no external PG preimage")
    missing = [db for db in managed if db not in preimage]
    if missing:
        raise BackupError(
            "EXTERNAL_PG_LOCK_STATE_MISSING",
            "managed database %s has no recorded recovery preimage" % missing[0],
        )
    for db in managed:
        entry = preimage.get(db)
        if not isinstance(entry, dict) or entry.get("public_connect") not in (True, False):
            raise BackupError(
                "EXTERNAL_PG_LOCK_STATE_MISSING",
                "managed database %s has no recorded recovery preimage" % db,
            )
        if not isinstance(entry.get("role_connect"), dict) or not entry["role_connect"]:
            raise BackupError(
                "EXTERNAL_PG_LOCK_STATE_MISSING",
                "managed database %s has no recorded recovery preimage" % db,
            )
    if set(managed) - set(apply_order) or set(apply_order) - set(preimage):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "recorded apply_order does not cover the managed scope")
    if set(managed) != set(apply_order):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "drain scope must match the recorded apply_order")
    return state, preimage, apply_order


def _revoke_from_preimage(pg, lock_state, managed_dbs, managed_roles):
    """Apply `REVOKE CONNECT` from the recorded preimage; never recapture it."""
    state, preimage, apply_order = _require_lock_preimage(lock_state, managed_dbs)
    statements, order = _planned_revoke_statements(managed_dbs, apply_order, managed_roles)
    if not managed_roles:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "drain requires managed roles")
    for sql in statements:
        pg.execute(sql, ())
    rows = pg.query(
        "SELECT r.rolname AS role, d.datname AS db, "
        "has_database_privilege(r.rolname, d.datname, 'CONNECT') AS ok "
        "FROM pg_roles r CROSS JOIN pg_database d "
        "WHERE r.rolname = ANY(%s) AND d.datname = ANY(%s)",
        (list(managed_roles), list(managed_dbs)),
    )
    if not isinstance(rows, (list, tuple)):
        raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", "post-revoke privilege check returned no rows")
    seen = {(row.get("role"), row.get("db")) for row in rows if isinstance(row, dict)}
    missing = [(role, db) for role in managed_roles for db in managed_dbs if (role, db) not in seen]
    if missing:
        raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", "post-revoke privilege rows are incomplete")
    if any(row.get("ok") is not False for row in rows):
        raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", "a managed role still holds CONNECT after REVOKE")
    state["apply_order"] = order
    state["preimage"] = preimage
    state["statements"] = statements
    state["mechanism"] = "revoke_connect"
    state["roles"] = list(managed_roles)
    state["revoked"] = True
    return state


def _fence_inventory(document):
    return {
        "tx_id": document.get("tx_id"),
        "services": sorted((document.get("services") or {})),
        "absent_services": list(document.get("absent_services") or ()),
        "ids": {
            name: (document.get("services") or {}).get(name, {}).get("cid")
            for name in _present_services(document)
        },
    }


def _assert_live_container_ids(docker, stored):
    for name in _present_services(stored):
        rc, out, err = docker.run(["inspect", name])
        if rc != 0:
            raise BackupError("RESTORE_CONTAINER_MISMATCH", "live container %s could not be inspected" % name)
        try:
            payload = json.loads(out)
        except (TypeError, json.JSONDecodeError):
            raise BackupError("RESTORE_CONTAINER_MISMATCH", "live container %s inspect is unreadable" % name)
        raw = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(raw, dict) or raw.get("Id") != stored["services"][name].get("cid"):
            raise BackupError("RESTORE_CONTAINER_MISMATCH", "live container %s does not match the fence id" % name)


def _verify_recorded_tags(docker, stored, tags, tx_id, *, project="mega2"):
    for name in _present_services(stored):
        expected = restore_rollback_tag(project, name, tx_id)
        if tags.get(name) != expected:
            raise BackupError("ROLLBACK_TAG_FAILED", "service %s has no recorded rollback tag" % name)
        status, current = _inspect_image_id(docker, expected)
        if status == "uncertain":
            raise BackupError("ROLLBACK_TAG_INSPECT_UNCERTAIN", "rollback tag %s could not be inspected" % expected)
        if status != "present" or current != stored["services"][name]["image_id"]:
            raise BackupError("ROLLBACK_TAG_FAILED", "rollback tag %s is missing or points at another image" % expected)


def _require_pre_stop_artifacts(authority_root, fence_state, tx_id, *, project="mega2"):
    if authority_root is None:
        raise BackupError("RESTORE_FENCE_STATE_MISSING", "drain requires the persisted restore fence")
    stored = read_restore_fence_state(authority_root)
    if stored.get("tx_id") != tx_id or fence_state.get("tx_id") != tx_id:
        raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "drain tx_id does not match the persisted fence")
    if _fence_inventory(stored) != _fence_inventory(fence_state):
        raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "caller fence snapshot diverges from the persisted fence")
    tags = fence_state.get("rollback_tags") or {}
    for name in _present_services(stored):
        expected_tag = restore_rollback_tag(project, name, tx_id)
        if tags.get(name) != expected_tag:
            raise BackupError("ROLLBACK_TAG_FAILED", "service %s has no recorded rollback tag" % name)
    path = rollback_compose_path(authority_root, tx_id)
    if path.is_symlink() or not path.is_file():
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "missing fixed rollback file %s" % path.name)
    expected = render_restore_rollback_compose(
        dict(stored, rollback_tags=tags), tx_id, project=project
    )
    actual = path.read_text(encoding="utf-8")
    if actual != expected:
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "rollback compose does not match the recorded tags")
    pinned = parse_rollback_compose(actual)
    if set(pinned) != set(_present_services(stored)):
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "rollback compose service set does not match the fence")
    return stored, tags


def probe_unrelated_database_observer(pg, name, stage):
    """Independent writable observer: read B, apply a reversible write, roll it back."""
    isolation = assert_unrelated_database_isolated(pg, name)
    connector = getattr(pg, "connect", None)
    if not callable(connector):
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
            "unrelated database %s has no independent writable observer" % name,
        )
    client = None
    owned = False
    try:
        try:
            client = connector(name)
        except Exception as exc:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s refused a writable observer: %s" % (name, exc),
            )
        if client is None or client is False:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s refused a writable observer" % name,
            )
        owned = True
        connected = getattr(client, "database", None)
        if connected is None:
            try:
                current = client.query("SELECT current_database() AS db", ())
            except Exception as exc:
                raise BackupError("EXTERNAL_PG_UNRELATED_DB_ISOLATION", "unrelated observer could not read current_database: %s" % exc)
            connected = current[0].get("db") if isinstance(current, (list, tuple)) and current and isinstance(current[0], dict) else None
        if connected != name:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s observer connected to %s" % (name, connected),
            )
        execute = getattr(client, "execute", None)
        query = getattr(client, "query", None)
        if not callable(execute) or not callable(query):
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s observer cannot read and write" % name,
            )
        try:
            execute(UNRELATED_DB_WRITE_BEGIN, ())
            execute(UNRELATED_DB_WRITE_CREATE, ())
            execute(UNRELATED_DB_WRITE_INSERT, ())
            rows = query(UNRELATED_DB_WRITE_SELECT, ())
            execute(UNRELATED_DB_WRITE_ROLLBACK, ())
        except Exception as exc:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s refused a reversible write: %s" % (name, exc),
            )
        if not isinstance(rows, (list, tuple)) or not rows or not isinstance(rows[0], dict) or rows[0].get("n") != 1:
            raise BackupError(
                "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
                "unrelated database %s reversible write did not read back" % name,
            )
        return {
            "stage": stage,
            "database": name,
            "catalog": bool(isolation.get("catalog")),
            "readonly": True,
            "writable": True,
            "rolled_back": True,
        }
    finally:
        if owned:
            _close_owned_client(client)


def drain_old_generation(
    docker,
    pg,
    fence_state,
    managed_dbs,
    managed_roles,
    *,
    maintenance_db=None,
    unrelated_db=None,
    installer_identity=(),
    authority_root=None,
    tx_id=None,
    project="mega2",
):
    """Drain the old generation and confirm that its writers have stopped.

    The documented order remains `REVOKE CONNECT -> stop -> scoped terminate ->
    pg_prepared_xacts == 0 -> writers == 0`. Stop and scoped terminate are
    executed by DL-134. Database `B` is observed by an independent writable
    client at each stage this card executes.
    """
    managed_dbs = list(managed_dbs)
    managed_roles = list(managed_roles)
    tx_id = _assert_restore_tx_id(tx_id or fence_state.get("tx_id"))
    _assert_restore_db_scope(managed_dbs, unrelated_db, maintenance_db)
    stored, tags = _require_pre_stop_artifacts(authority_root, fence_state, tx_id, project=project)
    _verify_recorded_tags(docker, stored, tags, tx_id, project=project)
    _assert_live_container_ids(docker, stored)
    lock_state = dict(stored.get("external_pg_lock_state") or {})
    _require_lock_preimage(lock_state, managed_dbs)
    planned, _order = _planned_revoke_statements(managed_dbs, list(lock_state.get("apply_order") or ()), managed_roles)
    if unrelated_db is not None and statements_touch_database(planned, unrelated_db):
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_TOUCHED",
            "the drain statements name the unrelated database %s" % unrelated_db,
        )
    if unrelated_db is None:
        raise BackupError(
            "EXTERNAL_PG_UNRELATED_DB_ISOLATION",
            "drain requires unrelated database B before mutation",
        )
    observer = []
    catalog = None
    if unrelated_db is not None:
        before = probe_unrelated_database_observer(pg, unrelated_db, "before")
        observer.append(before)
        catalog = before["catalog"]
    lock = _revoke_from_preimage(pg, lock_state, managed_dbs, managed_roles)
    if unrelated_db is not None:
        observer.append(probe_unrelated_database_observer(pg, unrelated_db, "revoke"))
    stop = drain_managed_services(docker, stored)
    if stop["barrier_failures"]:
        raise BackupError("RESTORE_BARRIER_OPEN", "not all managed services stopped")
    observer.append(probe_unrelated_database_observer(pg, unrelated_db, "stop"))
    termination = restore_drain_external_pg_sessions(pg, managed_dbs, managed_roles, maintenance_db=maintenance_db)
    observer.append(probe_unrelated_database_observer(pg, unrelated_db, "terminate"))
    pending = restore_prepared_xacts_count(pg, managed_dbs)
    if pending:
        raise BackupError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "phase=drain still holds %d prepared transaction(s)" % pending,
        )
    if unrelated_db is not None:
        observer.append(probe_unrelated_database_observer(pg, unrelated_db, "prepared"))
    backends = []
    for attempt in range(RESTORE_WRITER_RETRY):
        backends = old_generation_backends(pg, managed_dbs, installer_identity)
        if not backends:
            break
        if attempt + 1 < RESTORE_WRITER_RETRY:
            time.sleep(RESTORE_WRITER_RETRY_SECONDS)
    if backends:
        raise BackupError(
            "RESTORE_WRITERS_PRESENT",
            "old generation still holds %d backend(s): %s" % (len(backends), backends),
        )
    pending = restore_prepared_xacts_count(pg, managed_dbs)
    if pending:
        raise BackupError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "phase=drain still holds %d prepared transaction(s) after the writers disappeared" % pending,
        )
    if unrelated_db is not None:
        observer.append(probe_unrelated_database_observer(pg, unrelated_db, "writers"))
        observer.append(probe_unrelated_database_observer(pg, unrelated_db, "after"))
    unrelated_healthy = None if unrelated_db is None else all(
        item.get("writable") is True and item.get("readonly") is True for item in observer
    )
    return {
        "lock": lock,
        "statements": list(lock.get("statements") or ()),
        "drain_order": list(RESTORE_DRAIN_ORDER),
        "executed": list(RESTORE_DRAIN_ORDER),
        **stop,
        "terminated": termination["terminated"],
        "already_gone": termination["already_gone"],
        "terminated_count": termination["count"],
        "terminate_sql": termination["sql"],
        "prepared_xacts": pending,
        "backends": backends,
        "unrelated_db": unrelated_db,
        "unrelated_db_healthy": unrelated_healthy,
        "unrelated_db_catalog": catalog,
        "unrelated_db_observer": observer,
    }



RESTORE_DRAIN_SQL = (
    "SELECT pid, pg_terminate_backend(pid) AS pg_terminate_backend FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)


RESTORE_DRAIN_SQL_PREDICATES = (
    "datname = ANY(%s)",
    "usename = ANY(%s)",
    "pid <> pg_backend_pid()",
)


def _restore_drain_sql_is_scoped(sql):
    if not isinstance(sql, str):
        return False
    if " IN (" in sql or "<> ALL" in sql or "datname <>" in sql:
        return False
    return all(predicate in sql for predicate in RESTORE_DRAIN_SQL_PREDICATES)


def restore_drain_external_pg_sessions(pg, managed_dbs, managed_roles, *, maintenance_db=None):
    """Scoped terminate; each result row must carry an integer PID and boolean signal."""
    if maintenance_db and maintenance_db in set(managed_dbs):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "drain scope must exclude the maintenance database")
    if not _restore_drain_sql_is_scoped(RESTORE_DRAIN_SQL):
        raise BackupError("DRAIN_SQL_SCOPE", "restore drain must stay on the managed database and role scope")
    rows = pg.query(RESTORE_DRAIN_SQL, (list(managed_dbs), list(managed_roles)))
    if not isinstance(rows, (list, tuple)):
        raise BackupError("RESTORE_TERMINATE_EVIDENCE", "terminate returned no row set")
    terminated = []
    already_gone = []
    for row in rows:
        if not isinstance(row, dict):
            raise BackupError("RESTORE_TERMINATE_EVIDENCE", "terminate result is not a row")
        pid = row.get("pid")
        signal = row.get("pg_terminate_backend")
        if type(pid) is not int or (signal is not True and signal is not False):
            raise BackupError("RESTORE_TERMINATE_EVIDENCE", "terminate result must carry an integer pid and boolean signal")
        if signal is True:
            terminated.append(pid)
        else:
            already_gone.append(pid)
    return {"sql": RESTORE_DRAIN_SQL, "terminated": terminated, "already_gone": already_gone, "count": len(terminated)}


def restore_barrier_evidence(raw, name):
    """Require typed inspect fields; a missing Running is not treated as stopped."""
    if not isinstance(raw, dict):
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s is not an object" % name)
    state = raw.get("State")
    host = raw.get("HostConfig")
    if not isinstance(state, dict) or not isinstance(host, dict):
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s lacks State or HostConfig" % name)
    if "Running" not in state or (state.get("Running") is not True and state.get("Running") is not False):
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s lacks a boolean Running" % name)
    status = state.get("Status")
    if not isinstance(status, str) or not status:
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s lacks Status" % name)
    policy = host.get("RestartPolicy")
    if not isinstance(policy, dict) or not isinstance(policy.get("Name"), str) or not policy.get("Name"):
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s lacks RestartPolicy" % name)
    return {"running": state.get("Running"), "restart_policy": policy.get("Name"), "status": status}


def _inspect_container_by_id(docker, name, expected_id):
    rc, out, err = docker.run(["inspect", expected_id])
    if rc != 0:
        raise BackupError("RESTORE_CONTAINER_MISMATCH", "live container id %s could not be inspected" % expected_id)
    try:
        payload = json.loads(out)
    except (TypeError, json.JSONDecodeError) as exc:
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s is unreadable" % name) from exc
    if not isinstance(payload, list) or len(payload) != 1 or not isinstance(payload[0], dict):
        raise BackupError("RESTORE_BARRIER_EVIDENCE", "inspect result for %s is not exactly one object" % name)
    raw = payload[0]
    if raw.get("Id") != expected_id or _container_name(raw) != name:
        raise BackupError("RESTORE_CONTAINER_MISMATCH", "container %s was replaced or renamed during drain" % name)
    return raw


def drain_managed_services(docker, fence_state):
    """update/stop/inspect by the persisted container ID, never by a reused name."""
    stopped = []
    barrier = {}
    present = _present_services(fence_state)
    for name in present:
        snapshot = fence_state["services"][name]
        expected_id = snapshot.get("cid")
        if not expected_id:
            raise BackupError("RESTORE_CONTAINER_MISMATCH", "persisted container %s has no id" % name)
        _inspect_container_by_id(docker, name, expected_id)
        rc, out, err = docker.run(["update", "--restart=no", expected_id])
        if rc != 0:
            raise BackupError("RESTORE_STOP_UPDATE_FAILED", "docker update failed for %s: %s" % (name, err.strip()))
        rc, out, err = docker.run(["stop", expected_id])
        if rc != 0:
            raise BackupError("RESTORE_STOP_FAILED", "docker stop failed for %s: %s" % (name, err.strip()))
        raw = _inspect_container_by_id(docker, name, expected_id)
        barrier[name] = restore_barrier_evidence(raw, name)
        stopped.append(name)
    if set(barrier) != set(present):
        raise BackupError("RESTORE_BARRIER_OPEN", "stop barrier does not cover every persisted service")
    return {"stopped": stopped, "barrier": barrier, "barrier_failures": barrier_failure_count(barrier)}



CLONE_PROJECT_PREFIX = "dltest-verify-clone-"


CLONE_NETWORK_NAME = "verify-clone"


CLONE_OWNER_NAME = "verify-clone.owner"


CLONE_LIVE_CORE_TARGET = "http://127.0.0.1:9000"


CLONE_IMAGE_ID_LEN = 71


# A real mega2 start takes tens of seconds; the budget is one minute.
CLONE_READY_ATTEMPTS = 120


CLONE_READY_INTERVAL = 0.5


CLONE_NOTIFY_ENV = {
    "MEGA_NOTIFICATION__ENABLED": "false",
    "MEGA_CEDAR__ENFORCEMENT": "off",
}


CLONE_OUTBOX_FIELDS = ("id", "state", "lease_epoch", "attempt_count", "updated_at")


CLONE_OUTBOX_SQL = (
    "SELECT id, state, lease_epoch, attempt_count, updated_at "
    "FROM cl_webhook_outbox ORDER BY id"
)


def _readonly_module():
    try:
        from . import test_readonly as module
    except ImportError:
        import test_readonly as module
    return module


def _fixed_image_id(image):
    """True only for an immutable `sha256:` image id, never a floating name."""
    text = str(image or "")
    if len(text) != CLONE_IMAGE_ID_LEN or not text.startswith("sha256:"):
        return False
    return all(char in "0123456789abcdef" for char in text[7:])


def _require_fixed_image(service, image):
    if not _fixed_image_id(image):
        raise BackupError(
            "CLONE_IMAGE_NOT_FIXED",
            "%s is not pinned to a sha256 image id: %r" % (service, image),
        )
    if ":latest" in str(image):
        raise BackupError("SHARED_LATEST_MUTATION", "%s must not use the shared :latest tag" % service)
    return str(image)


def clone_probe_port(token):
    """Host port published only for this clone; never the live core port 9000."""
    digest = hashlib.sha256(str(token).encode("utf-8")).hexdigest()
    port = 20000 + (int(digest[:4], 16) % 20000)
    if port == 9000:
        port = 19001
    return port


def clone_probe_target(token):
    """The only core URL the clone probes may contact."""
    return "http://127.0.0.1:%d" % clone_probe_port(token)


def clone_network_spec(project="mega2", token=None):
    """The clone network spec: `internal: true` blocks every egress path."""
    suffix = ("-%s" % token) if token else ""
    return {"name": "%s-%s%s" % (project, CLONE_NETWORK_NAME, suffix), "internal": True}


def clone_service_environment(env=None):
    """Environment of a clone service: notification suppression is non-optional."""
    merged = dict(env or {})
    merged.update(CLONE_NOTIFY_ENV)
    return merged


def _clone_data_root(work_root, token):
    return Path(work_root) / ("verify-clone-data-%s" % token)


# What the clone runs. A UI service proves nothing about the restored core.
CLONE_SERVICES = ("mega2", "postgres", "redis", "rustfs")


CLONE_REQUIRED_SERVICES = ("mega2", "postgres", "redis")


CLONE_REDIS_IMAGE = "redis:8.10.1-alpine3.23"


CLONE_DB_USER = "postgres"


CLONE_S3 = {"region": "us-east-1", "bucket": "mega2", "access_key": "clone-access", "secret_key": "clone-secret"}


CLONE_CORE_URL = "http://127.0.0.1:9000"


EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


CLONE_SESSION_SQL = (
    "SELECT count(*)::text FROM pg_catalog.pg_stat_activity "
    "WHERE datname = current_database() AND client_addr IS NOT NULL"
)


def clone_database_url(database, password):
    """The clone core's database, served only by the clone's own `postgres`."""
    return "postgresql://%s:%s@postgres:5432/%s" % (CLONE_DB_USER, password, urllib.parse.quote(database, safe=""))


def clone_services(images):
    """The services the clone starts, refusing a set the core cannot run on."""
    if "mega2" not in (images or {}):
        raise BackupError("CLONE_CORE_MISSING", "verify clone requires the mega2 core service")
    missing = [name for name in CLONE_REQUIRED_SERVICES if name not in images]
    if missing:
        raise BackupError("CLONE_DEPENDENCY_MISSING", "verify clone has no image for %s" % ",".join(missing))
    return [name for name in CLONE_SERVICES if name in images]


def render_clone_compose(images, *, project="mega2", token="clone", data_root=None, database="mega2", password="clone"):
    """Render a complete disposable clone, not just a container with two env flags.

    Every host the core is configured with is a service of this file. No port
    is published, because Docker does not serve one from an internal network.
    `postgres` and `rustfs` start empty on anonymous volumes.
    """
    if not images:
        raise BackupError("CLONE_IMAGES_MISSING", "no fixed images recorded for the verify clone")
    if not token:
        raise BackupError("CLONE_TOKEN_MISSING", "verify clone needs a per-run token")
    pinned = {service: _require_fixed_image(service, image) for service, image in sorted(images.items())}
    services = clone_services(pinned)
    data_root = Path(data_root) if data_root is not None else _clone_data_root(".", token)
    network = clone_network_spec(project, token)
    lines = ["services:"]
    for service in services:
        lines.append("  %s:" % service)
        lines.append("    image: %s" % pinned[service])
        lines.append("    pull_policy: never")
        lines.append("    networks: [%s]" % CLONE_NETWORK_NAME)
        env = clone_service_environment()
        if service == "mega2":
            env.update({
                "MEGA_BASE_DIR": "/var/lib/mega2",
                "MEGA_DATABASE__DB_TYPE": "postgres",
                "MEGA_DATABASE__DB_URL": clone_database_url(database, password),
                "MEGA_DATABASE__MIN_CONNECTION": "1",
                "MEGA_REDIS__URL": "redis://redis:6379",
                "MEGA_OBJECT_STORAGE__STORAGE_TYPE": "local",
            })
            if "rustfs" in services:
                env.update({
                    "MEGA_OBJECT_STORAGE__STORAGE_TYPE": "s3compatible",
                    "MEGA_OBJECT_STORAGE__S3__REGION": CLONE_S3["region"],
                    "MEGA_OBJECT_STORAGE__S3__BUCKET": CLONE_S3["bucket"],
                    "MEGA_OBJECT_STORAGE__S3__ACCESS_KEY_ID": CLONE_S3["access_key"],
                    "MEGA_OBJECT_STORAGE__S3__SECRET_ACCESS_KEY": CLONE_S3["secret_key"],
                    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL": "http://rustfs:9000",
                })
        elif service == "rustfs":
            env.update({
                "RUSTFS_VOLUMES": "/data",
                "RUSTFS_ADDRESS": "0.0.0.0:9000",
                "RUSTFS_ACCESS_KEY": CLONE_S3["access_key"],
                "RUSTFS_SECRET_KEY": CLONE_S3["secret_key"],
                "RUSTFS_UNSAFE_BYPASS_DISK_CHECK": "true",
            })
        elif service == "postgres":
            env.update({"POSTGRES_USER": CLONE_DB_USER, "POSTGRES_PASSWORD": password})
        lines.append("    environment:")
        for key in sorted(env):
            lines.append("      %s: %s" % (key, json.dumps(env[key].replace("$", "$$"))))
        if service == "mega2":
            lines.append("    volumes:")
            lines.append("      - %s" % _dl_yaml_scalar("%s:/var/lib/mega2" % (data_root / "var-lib-mega2")))
            lines.append('    command: ["service", "http", "--host", "0.0.0.0", "-p", "9000"]')
    lines.append("networks:")
    lines.append("  %s:" % CLONE_NETWORK_NAME)
    lines.append("    internal: true")
    lines.append("    name: %s" % network["name"])
    return "\n".join(lines) + "\n"


class CloneExecTransport:
    """Read-only HTTP to the clone core, sent from inside its own container.

    The clone network is internal, so the host has no route to the core. The
    official health check already relies on the `curl` of the mega2 image.
    """

    def __init__(self, docker=None, base=(), target=None):
        self.docker = docker
        self.base = list(base)
        self.target = target

    def for_clone(self, docker, base, target):
        return CloneExecTransport(docker, base, target)

    def __call__(self, method, url, headers, body):
        if not self.target or not str(url).startswith(self.target + "/"):
            raise BackupError("CLONE_LIVE_TARGET", "the clone transport serves only its own clone")
        if method != "GET" or body is not None:
            raise BackupError("CLONE_PROBES_FAILED", "the clone transport is read-only")
        argv = self.base + ["exec", "-T", "mega2", "curl", "-sS", "-i", "--http1.1", "--max-time", "10"]
        for name, value in sorted(dict(headers or {}).items()):
            argv.extend(["-H", "%s: %s" % (name, value)])
        argv.append(CLONE_CORE_URL + str(url)[len(self.target):])
        # Bytes input keeps the driver from translating newlines in the reply.
        rc, out, err = _docker_run(self.docker, argv, input=b"")
        if rc != 0:
            raise BackupError("CLONE_PROBES_FAILED", "the clone core did not answer: %s" % (err or "").strip())
        head, _separator, payload = out.partition("\r\n\r\n")
        status = re.match(r"HTTP/[0-9.]+ ([0-9]{3})", head)
        if status is None:
            raise BackupError("CLONE_PROBES_FAILED", "the clone core returned no HTTP status")
        fields = [line.partition(":") for line in head.split("\r\n")[1:]]
        return {
            "status": int(status.group(1)),
            "headers": {name.strip(): value.strip() for name, _sep, value in fields},
            "body": payload.encode("utf-8"),
        }


def _clone_up(docker, base, services):
    rc, out, err = docker.run(base + ["up", "-d", "--pull", "never"] + list(services))
    if rc != 0:
        raise BackupError("CLONE_START_FAILED", "verify clone did not start: %s" % (err or "").strip())


def _clone_container_id(docker, base, service):
    rc, out, err = docker.run(base + ["ps", "-q", service])
    ids = (out or "").split()
    if rc != 0 or len(ids) != 1:
        raise BackupError("CLONE_START_FAILED", "verify clone has no single %s container: %s" % (service, (err or "").strip()))
    return ids[0]


def _create_clone_bucket(docker, base):
    """Create the empty bucket mega2 needs, signed by the `curl` of its own image."""
    rc, out, err = docker.run(base + [
        "run", "--rm", "--no-deps", "-T", "--entrypoint", "curl", "mega2",
        "-sS", "-f", "--retry", "30", "--retry-delay", "1", "--retry-all-errors", "--max-time", "10",
        "--aws-sigv4", "aws:amz:%s:s3" % CLONE_S3["region"],
        "--user", "%s:%s" % (CLONE_S3["access_key"], CLONE_S3["secret_key"]),
        "-H", "x-amz-content-sha256: %s" % EMPTY_SHA256,
        "-X", "PUT", "http://rustfs:9000/%s" % CLONE_S3["bucket"],
    ])
    if rc != 0:
        raise BackupError("CLONE_START_FAILED", "verify clone could not create its bucket: %s" % (err or "").strip())


def _rebind_clone_copy(docker, runner, identity, image, container_id, network, url):
    """Bind the disposable copy to the clone's own server before mega2 validates it."""
    if not (identity or {}).get("has_mst2_physical_identity_binding"):
        return None
    raw = inspect_container(docker, container_id)
    attached = ((raw.get("NetworkSettings") or {}).get("Networks") or {}).get(network) or {}
    if not attached.get("IPAddress"):
        raise BackupError("CLONE_START_FAILED", "the clone PostgreSQL has no address on %s" % network)
    with tempfile.TemporaryFile() as channel:
        channel.write(url.encode("utf-8"))
        channel.seek(0)
        return restore_identity_rebind(
            runner, identity, {"network": network, "database_url_fd": channel.fileno()},
            target_server_address=attached["IPAddress"], target_server_port=5432, image=image,
        )


def resolve_clone_images(docker, pg, image_ids):
    """Local image ids of the clone, kept apart from the production pin set.

    The restored project owns no PostgreSQL, so that image comes from
    `DL_TRIAL_IMAGES` or matches the live server's major version. A project
    without its own Redis uses the official template image.
    """
    images = {name: image_ids[name] for name in CLONE_SERVICES if name in image_ids}
    configured = _site_trial_images()
    configured = configured if isinstance(configured, dict) else {}
    wanted = {"postgres": configured.get("postgres") or server_pg_image(pg)}
    if "redis" not in images:
        wanted["redis"] = CLONE_REDIS_IMAGE
    for service, ref in sorted(wanted.items()):
        status, image_id = _inspect_image_id(docker, str(ref))
        if status != "present":
            raise BackupError(
                "CLONE_DEPENDENCY_MISSING",
                "verify clone needs the local image %s for %s; run docker pull first" % (ref, service),
            )
        images[service] = image_id
    return images


def clone_precheck(docker, images, archive_path, database):
    """Read-only proof that the clone can start, before the first tag or stop."""
    for service in clone_services(images):
        ref = _require_fixed_image(service, images[service])
        status, image_id = _inspect_image_id(docker, ref)
        if status != "present" or image_id != ref:
            raise BackupError("CLONE_DEPENDENCY_MISSING", "clone image %s for %s is missing" % (ref, service))
    members = {item["name"] for item in archive_preflight(archive_path).get("members") or ()}
    if managed_export_name(database) not in members:
        raise BackupError("RESTORE_DUMP_MISSING", "the archive has no dump of %s for verify-clone" % database)
    return True


def _copy_promotable_for_clone(promotable_root, data_root):
    """Copy the staged payload into a newly owned clone directory."""
    source = Path(promotable_root)
    if source.is_symlink() or not source.is_dir():
        raise BackupError("CLONE_PROMOTABLE_MISSING", "verify clone needs the staged promotable directory")
    payload = source / "var-lib-mega2"
    if payload.is_symlink() or not payload.is_dir():
        raise BackupError("CLONE_PROMOTABLE_MISSING", "promotable payload directory is missing")
    data_root = Path(data_root)
    if data_root.exists() or data_root.is_symlink():
        raise BackupError("CLONE_DATA_RESIDUE", "clone data directory already exists")
    data_root.mkdir(mode=0o700)
    destination = data_root / "var-lib-mega2"
    shutil.copytree(payload, destination, symlinks=False)
    return {"owned": True, "path": destination}


_CLONE_ENGINE_OWNERS = set()


_CLONE_ENGINE_GUARD = threading.Lock()


def _clone_engine_key(docker, clone_project):
    target = getattr(docker, "daemon_id", None) or getattr(docker, "base_url", None) or "default"
    return (str(target), str(clone_project))


CLONE_LEASE_NAME = ".verify-clone.lease"


def _acquire_clone_lease(work_root):
    """Exclusive lease held from before stale recovery until cleanup has finished.

    The kernel drops it when its process exits, so holding the lease proves
    that a leftover owner record belongs to no live clone.
    """
    path = Path(work_root) / CLONE_LEASE_NAME
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    while True:
        handle = os.open(str(path), flags, ARCHIVE_MODE)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(handle)
            raise BackupError("CLONE_OWNERSHIP_CONFLICT", "another verify clone is active under %s" % work_root) from exc
        try:
            if os.path.samestat(os.fstat(handle), os.lstat(path)):
                return handle
        except FileNotFoundError:
            pass
        # The previous holder unlinked this inode between the open and the lock.
        os.close(handle)


def _release_clone_lease(work_root, handle):
    """Unlink before unlocking, so no residue stays and no second holder can appear."""
    try:
        (Path(work_root) / CLONE_LEASE_NAME).unlink()
    finally:
        os.close(handle)


def _claim_clone_owner(work_root, token, clone_project, network_name, docker=None):
    """Reserve both the local owner file and the engine-scoped project name."""
    key = _clone_engine_key(docker, clone_project)
    with _CLONE_ENGINE_GUARD:
        if key in _CLONE_ENGINE_OWNERS:
            raise BackupError("CLONE_OWNERSHIP_CONFLICT", "verify clone project is already active on this Docker target")
        _CLONE_ENGINE_OWNERS.add(key)
    path = Path(work_root) / CLONE_OWNER_NAME
    payload = (json.dumps({
        "token": token,
        "clone_project": clone_project,
        "network": network_name,
        "pid": os.getpid(),
    }, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        handle = os.open(str(path), flags, 0o600)
    except FileExistsError:
        with _CLONE_ENGINE_GUARD:
            _CLONE_ENGINE_OWNERS.discard(key)
        raise BackupError("CLONE_OWNERSHIP_CONFLICT", "verify clone ownership is already held under %s" % work_root)
    try:
        os.write(handle, payload)
        os.fsync(handle)
    finally:
        os.close(handle)
    os.chmod(path, ARCHIVE_MODE)
    return path


def _read_clone_owner(work_root):
    path = Path(work_root) / CLONE_OWNER_NAME
    if path.is_symlink() or not path.is_file():
        raise BackupError("CLONE_OWNERSHIP_MISSING", "verify clone ownership record is missing")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("CLONE_OWNERSHIP_MISSING", "verify clone ownership record is unreadable: %s" % exc)
    if not isinstance(document, dict) or not document.get("token") or not document.get("clone_project"):
        raise BackupError("CLONE_OWNERSHIP_MISSING", "verify clone ownership record is incomplete")
    return document


def _require_clone_owner(work_root, token, clone_project):
    owner = _read_clone_owner(work_root)
    if owner.get("token") != token or owner.get("clone_project") != clone_project:
        raise BackupError(
            "CLONE_OWNERSHIP_MISMATCH",
            "verify clone teardown refused: owner %s/%s does not match %s/%s"
            % (owner.get("token"), owner.get("clone_project"), token, clone_project),
        )
    return owner


def wait_clone_ready(docker, clone_project, services, *, compose_path, attempts=CLONE_READY_ATTEMPTS, interval=CLONE_READY_INTERVAL, transport=None, target=None):
    """Wait for process state and the real HTTP status endpoint."""
    if compose_path is None:
        raise BackupError("CLONE_COMPOSE_MISSING", "clone readiness requires the private compose file")
    wanted = sorted(services)
    tries = max(1, int(attempts))
    for index in range(tries):
        healthy = False
        rc, out, err = docker.run([
            "compose", "-p", clone_project, "-f", str(compose_path),
            "ps", "--services", "--filter", "status=running",
        ])
        if rc == 0:
            running = sorted(line.strip() for line in out.splitlines() if line.strip())
            healthy = set(wanted) <= set(running)
        if healthy and transport is not None and target is not None:
            try:
                response = transport("GET", target.rstrip("/") + "/api/v1/status", {}, None)
                status = response.get("status") if isinstance(response, dict) else getattr(response, "status", None)
                healthy = status == 200
            except Exception:
                healthy = False
        if healthy:
            return True
        if index + 1 < tries and interval:
            time.sleep(interval)
    return False


def remove_clone_stack(docker, clone_project, compose_path, *, work_root=None, token=None, data_root=None, data_root_owned=False):
    """Teardown only after owner verification; keep retry artifacts on failure."""
    if work_root is not None and token is not None:
        _require_clone_owner(work_root, token, clone_project)
    rc, out, err = docker.run(
        ["compose", "-p", clone_project, "-f", str(compose_path), "down", "-v", "--remove-orphans"]
    )
    if rc != 0:
        raise BackupError(
            "CLONE_CLEANUP_FAILED",
            "verify clone down failed and the retry file was kept: %s" % (err.strip() or out.strip()),
        )
    if data_root_owned and data_root is not None:
        root = Path(data_root)
        try:
            if root.is_dir() and not root.is_symlink():
                shutil.rmtree(root)
        except OSError as exc:
            raise BackupError("CLONE_CLEANUP_FAILED", "clone data cleanup failed: %s" % exc) from exc
    path = Path(compose_path)
    try:
        if path.is_file():
            path.unlink()
    except OSError as exc:
        raise BackupError("CLONE_CLEANUP_FAILED", "clone compose cleanup failed: %s" % exc) from exc
    if work_root is not None:
        owner = Path(work_root) / CLONE_OWNER_NAME
        if owner.is_file() and not owner.is_symlink():
            owner.unlink()
    with _CLONE_ENGINE_GUARD:
        _CLONE_ENGINE_OWNERS.discard(_clone_engine_key(docker, clone_project))
    return not path.exists()


def webhook_outbox_rows(pg):
    """`cl_webhook_outbox` evidence of the promotable database, in row order."""
    if pg is None:
        raise BackupError("CLONE_OUTBOX_UNCHECKED", "verify clone requires a promotable outbox observer")
    rows = pg.query(CLONE_OUTBOX_SQL, ())
    evidence = []
    for row in rows:
        if not isinstance(row, dict):
            raise BackupError("CLONE_OUTBOX_EVIDENCE", "cl_webhook_outbox row is not a mapping")
        missing = [field for field in CLONE_OUTBOX_FIELDS if field not in row]
        if missing:
            raise BackupError(
                "CLONE_OUTBOX_EVIDENCE",
                "cl_webhook_outbox row is missing %s" % ",".join(missing),
            )
        evidence.append(tuple(row.get(field) for field in CLONE_OUTBOX_FIELDS))
    return evidence


def outbox_unchanged(before, after):
    """True only when every observed outbox field stayed identical."""
    return list(before) == list(after)


def _clone_plan(plan, clone_target):
    bound = dict(plan or {})
    targets = dict(bound.get("targets") or {})
    targets["core"] = clone_target
    bound["targets"] = targets
    return bound


def _require_clone_target(clone_target):
    target = str(clone_target or "").rstrip("/")
    if not target:
        raise BackupError("CLONE_TARGET_MISSING", "verify clone probes need a clone-derived target")
    if target == CLONE_LIVE_CORE_TARGET or target.endswith(":9000"):
        raise BackupError("CLONE_LIVE_TARGET", "verify clone probes must not contact the live instance")
    return target


def run_clone_probes(plan, transport, probes=None, *, clone_target=None):
    """The DL-16 core read-only probes, run against the verify clone only."""
    if clone_target is None:
        clone_target = ((plan or {}).get("targets") or {}).get("core")
    target = _require_clone_target(clone_target)
    if transport is None:
        raise BackupError("CLONE_TRANSPORT_REQUIRED", "verify clone probes require a clone-bound transport")
    bound = _clone_plan(plan, target)
    if probes is not None:
        results = list(probes(bound, transport))
    else:
        results = list(_readonly_module().clone_core_probes(bound, transport))
    wanted = list(_readonly_module().clone_probe_names())
    if not results:
        raise BackupError("CLONE_PROBES_INCOMPLETE", "verify clone reported no read-only probe results")
    names = [item.get("case") for item in results]
    if names != wanted:
        raise BackupError(
            "CLONE_PROBES_INCOMPLETE",
            "verify clone probes %s do not match %s" % (names, wanted),
        )
    failed = [item.get("case") for item in results if item.get("status") != "pass"]
    if failed:
        raise BackupError("CLONE_PROBES_FAILED", "verify clone probes failed: %s" % ",".join(failed))
    return results


def verify_clone(
    docker,
    *,
    work_root,
    images,
    promotable_root,
    project="mega2",
    plan=None,
    transport=None,
    probes=None,
    pg=None,
    token=None,
    ready_attempts=CLONE_READY_ATTEMPTS,
    ready_interval=CLONE_READY_INTERVAL,
    archive_path=None,
    database="mega2",
    identity=None,
    runner=None,
):
    """Run an isolated clone while holding its interprocess lease.

    The clone's own PostgreSQL is loaded with the archived dump of `database`,
    so readiness and the probes are answered from that disposable copy.
    """
    if pg is None:
        raise BackupError("CLONE_OUTBOX_UNCHECKED", "verify clone requires a promotable outbox observer")
    clone_services(images)
    if archive_path is None:
        raise BackupError("CLONE_DATABASE_REQUIRED", "verify clone requires the archived dump of %s" % database)
    work = ensure_private_dir(work_root)
    lease = _acquire_clone_lease(work)
    try:
        return _verify_leased_clone(
            docker, work=work, images=images, promotable_root=promotable_root, project=project, plan=plan,
            transport=transport, probes=probes, pg=pg, token=token,
            ready_attempts=ready_attempts, ready_interval=ready_interval,
            archive_path=archive_path, database=database, identity=identity, runner=runner,
        )
    finally:
        _release_clone_lease(work, lease)


def _verify_leased_clone(
    docker, *, work, images, promotable_root, project, plan, transport, probes, pg, token,
    ready_attempts, ready_interval, archive_path, database, identity, runner,
):
    """Run the clone with owned data and engine-scoped ownership."""
    token = token or os.urandom(8).hex()
    clone_project = "%s%s" % (CLONE_PROJECT_PREFIX, token)
    network = clone_network_spec(project, token)
    clone_target = _require_clone_target(clone_probe_target(token))
    compose_path = work / ("verify-clone-%s.yml" % token)
    data_root = _clone_data_root(work, token)
    report = {
        "clone_project": clone_project,
        "network": network,
        "compose": str(compose_path),
        "compose_document": "",
        "notifications": dict(CLONE_NOTIFY_ENV),
        "services": sorted(clone_services(images)),
        "database": database,
        "clone_target": clone_target,
        "data_root": str(data_root),
        "ready": False,
        "probes": [],
        "outbox_unchanged": False,
        "temp_stack_removed": False,
    }
    owner_file = Path(work) / CLONE_OWNER_NAME
    if owner_file.exists():
        previous = _read_clone_owner(work)
        if previous.get("token") != token or previous.get("clone_project") != clone_project:
            raise BackupError("CLONE_OWNERSHIP_CONFLICT", "verify clone ownership token does not match")
        remove_clone_stack(docker, clone_project, compose_path, work_root=work, token=token, data_root=data_root, data_root_owned=True)
    owner_claimed = False
    compose_written = False
    started = False
    data_root_preexisting = data_root.exists()
    primary = None
    cleanup_error = None
    before = None
    try:
        _claim_clone_owner(work, token, clone_project, network["name"], docker=docker)
        owner_claimed = True
        _copy_promotable_for_clone(promotable_root, data_root)
        password = secrets.token_hex(16)
        compose_document = render_clone_compose(
            images, project=project, token=token, data_root=data_root, database=database, password=password,
        )
        write_private_file(compose_path, compose_document, mode=ARCHIVE_MODE)
        compose_written = True
        report["compose_document"] = compose_document
        before = webhook_outbox_rows(pg)
        base = ["compose", "-p", clone_project, "-f", str(compose_path)]
        bind = getattr(transport, "for_clone", None)
        if bind is not None:
            transport = bind(docker, base, clone_target)
        started = True
        _clone_up(docker, base, [name for name in report["services"] if name != "mega2"])
        server_id = _clone_container_id(docker, base, "postgres")
        server = TrialContainerPg(docker, server_id)
        server.wait_ready()
        snapshot = {"path": archive_path, "members": archive_preflight(archive_path)["members"]}
        report["loaded_databases"] = load_trial_databases(server, snapshot, [database], data_root, [])
        report["rebind"] = _rebind_clone_copy(
            docker, runner, identity, images["mega2"], server_id, network["name"],
            clone_database_url(database, password),
        )
        if "rustfs" in report["services"]:
            _create_clone_bucket(docker, base)
        _clone_up(docker, base, ["mega2"])
        report["ready"] = wait_clone_ready(
            docker, clone_project, report["services"], compose_path=compose_path,
            attempts=ready_attempts, interval=ready_interval, transport=transport, target=clone_target,
        )
        if not report["ready"]:
            raise BackupError("CLONE_NOT_READY", "verify clone never reported every service ready")
        report["probes"] = run_clone_probes(plan or {}, transport, probes, clone_target=clone_target)
        # The probes prove the restored data only if the core holds sessions on its copy.
        sessions = server.scalars(database, CLONE_SESSION_SQL)
        report["database_sessions"] = int(sessions[0]) if len(sessions) == 1 and sessions[0].isdigit() else 0
        if not report["database_sessions"]:
            raise BackupError("CLONE_DATABASE_UNUSED", "the clone core holds no session on the restored copy")
        after = webhook_outbox_rows(pg)
        report["outbox_unchanged"] = outbox_unchanged(before, after)
        if not report["outbox_unchanged"]:
            raise BackupError("CLONE_OUTBOX_MUTATED", "verify clone changed cl_webhook_outbox evidence on the promotable database")
    except BaseException as exc:
        primary = exc
    finally:
        owner_claimed = owner_claimed or owner_file.is_file()
        compose_written = compose_written or compose_path.is_file()
        if owner_claimed or compose_written or started:
            try:
                if compose_written or started:
                    report["temp_stack_removed"] = remove_clone_stack(
                        docker, clone_project, compose_path,
                        work_root=work, token=token, data_root=data_root,
                        data_root_owned=not data_root_preexisting,
                    )
                else:
                    if owner_file.is_file() and not owner_file.is_symlink():
                        owner_file.unlink()
                    if not data_root_preexisting and data_root.is_dir() and not data_root.is_symlink():
                        shutil.rmtree(data_root)
                    with _CLONE_ENGINE_GUARD:
                        _CLONE_ENGINE_OWNERS.discard(_clone_engine_key(docker, clone_project))
                    report["temp_stack_removed"] = True
            except Exception as exc:
                cleanup_error = exc
                report["temp_stack_removed"] = False
        if before is not None and pg is not None:
            try:
                final_rows = webhook_outbox_rows(pg)
                report["outbox_unchanged"] = outbox_unchanged(before, final_rows)
                if not report["outbox_unchanged"] and primary is None:
                    primary = BackupError("CLONE_OUTBOX_MUTATED", "verify clone changed cl_webhook_outbox evidence during teardown")
            except Exception as exc:
                if primary is None:
                    primary = BackupError(
                        "CLONE_OUTBOX_UNCHECKED",
                        "verify clone could not reread the promotable outbox during teardown",
                    )
                    primary.__cause__ = exc
                report["outbox_unchanged"] = False
    if cleanup_error is not None and primary is not None:
        raise primary from cleanup_error
    if cleanup_error is not None:
        raise cleanup_error
    if primary is not None:
        raise primary
    if not report["temp_stack_removed"]:
        raise BackupError("CLONE_CLEANUP_FAILED", "verify clone stack was not removed")
    if not report["outbox_unchanged"]:
        raise BackupError("CLONE_OUTBOX_UNCHECKED", "verify clone did not confirm the promotable outbox")
    return report


def _require_recorded_rollback_images(fence_state):
    for name in _present_services(fence_state):
        image_id = (fence_state.get("services") or {}).get(name, {}).get("image_id")
        if not image_id or ":latest" in str(image_id) or str(image_id).endswith("/latest"):
            raise BackupError(
                "SHARED_LATEST_MUTATION",
                "recovery must use the recorded image id, never :latest: %r" % image_id,
            )
        if not _fixed_image_id(image_id):
            raise BackupError(
                "SHARED_LATEST_MUTATION",
                "recovery must use the recorded sha256 image id, never a floating name: %r" % image_id,
            )
    return fence_state


def repair_restore_rollback_tags(docker, fence_state, tx_id, *, project="mega2"):
    """Repair only missing private tags; uncertain inspection never means absent."""
    tags = {}
    for name in _present_services(fence_state):
        recorded = fence_state["services"][name]["image_id"]
        tag = restore_rollback_tag(project, name, tx_id)
        status, current = _inspect_image_id(docker, tag)
        if status == "uncertain":
            raise BackupError("ROLLBACK_TAG_INSPECT_UNCERTAIN", "rollback tag %s could not be inspected" % tag)
        if status == "present" and current != recorded:
            raise BackupError("ROLLBACK_TAG_FAILED", "rollback tag %s already points at %s" % (tag, current))
        if status == "absent":
            local_status, local = _inspect_image_id(docker, recorded)
            if local_status == "present" and local == recorded:
                rc, out, err = docker.run(["tag", recorded, tag])
                if rc != 0:
                    raise BackupError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: %s" % (name, err.strip()))
        tags[name] = tag
    fence_state["rollback_tags"] = tags
    return tags


def cutover_failure_recovery(docker, pg, authority_root, fence_state, tx_id, *, project="mega2", maintenance_db=None):
    """Return the PG preimage before attempting any Docker recovery work."""
    stored = load_persisted_restore_fence(authority_root, tx_id, fence_state)
    if stored.get("tx_id") != tx_id:
        raise BackupError("RESTORE_FENCE_TX_MISMATCH", "persisted restore fence tx_id does not match %s" % tx_id)
    lock_state = dict(stored.get("external_pg_lock_state") or {})
    _require_complete_pg_preimages(lock_state)
    recorded_maintenance = lock_state.get("maintenance_db")
    if not recorded_maintenance:
        raise BackupError("EXTERNAL_PG_MAINTENANCE_MISMATCH", "recorded maintenance database identity is required")
    if maintenance_db is not None and maintenance_db != recorded_maintenance:
        raise BackupError("EXTERNAL_PG_MAINTENANCE_MISMATCH", "maintenance database %s does not match the recorded %s" % (maintenance_db, recorded_maintenance))
    _require_recorded_rollback_images(stored)
    errors = []
    restored = None
    rebuild = None
    try:
        restored = restore_external_pg_lock_state(pg, lock_state, maintenance_db=recorded_maintenance)
    except Exception as exc:
        errors.append(exc)
    try:
        repair_restore_rollback_tags(docker, stored, tx_id, project=project)
        _require_fixed_rollback_compose(authority_root, stored, tx_id, project=project)
        rebuild = rebuild_restore_containers(docker, authority_root, stored, tx_id, project=project)
    except Exception as exc:
        errors.append(exc)
    if len(errors) == 1 and isinstance(errors[0], BackupError):
        raise errors[0]
    if errors:
        detail = "; ".join(str(item) for item in errors)
        raise BackupError("RESTORE_CUTOVER_RECOVERY_FAILED", detail) from errors[0]
    touched = [item["db"] for item in restored["restored"] if recorded_maintenance and item["db"] == recorded_maintenance]
    return {
        "stage": "cutover-failure-recovery",
        "rebuilt": rebuild["rebuilt"],
        "images": rebuild["images"],
        "compose": rebuild["compose"],
        "recovery_compose": rebuild["recovery_compose"],
        "restored": restored["restored"],
        "order": restored["order"],
        "maintenance_untouched": restored["maintenance_untouched"],
        "maintenance_acl_touched": bool(touched),
        "shared_latest_touched": False,
        "fence_tx_id": stored["tx_id"],
        "project": project,
    }


def run_cutover_with_recovery(action, docker, pg, authority_root, fence_state, tx_id, *, project="mega2"):
    """Check pins before cutover and recover according to the phase reached."""
    stored = load_persisted_restore_fence(authority_root, tx_id, fence_state)
    try:
        cutover_image_precheck(docker, stored)
    except BackupError:
        restore_external_pg_lock_state(pg, stored["external_pg_lock_state"])
        raise
    try:
        return action()
    except BaseException as cutover_error:
        recovery_error = None
        try:
            cutover_failure_recovery(docker, pg, authority_root, fence_state, tx_id, project=project)
        except Exception as exc:
            recovery_error = exc
        if recovery_error is not None:
            raise cutover_error from recovery_error
        raise



def cutover_image_precheck(docker, fence_state):
    """Every recorded local image id must be present before the cutover."""
    checked = {}
    for name in _present_services(fence_state):
        image_id = fence_state["services"][name]["image_id"]
        if not _fixed_image_id(image_id):
            raise BackupError("SHARED_LATEST_MUTATION", "%s has no fixed local image id: %r" % (name, image_id))
        status, inspected = _inspect_image_id(docker, image_id)
        if status == "uncertain":
            raise BackupError("ROLLBACK_TAG_INSPECT_UNCERTAIN", "image %s could not be inspected" % image_id)
        if status != "present" or inspected != image_id:
            raise BackupError("ROLLBACK_IMAGE_MISSING", "recorded local image %s for %s is missing" % (image_id, name))
        checked[name] = image_id
    return {"checked": checked, "missing": 0, "ok": True}



PG_IDENTITY_ARCHIVE_MEMBER = "pg-physical-identity.json"


PG_IDENTITY_CANONICAL_MEMBERS = (
    "pg-physical-identity.json",
    "runtime/pg-physical-identity.json",
)


PG_IDENTITY_BOOL_FIELDS = (
    "mst2_metadata_namespace",
    "mst2_metadata_family_identity",
    "has_mst2_physical_identity_binding",
)


REBIND_HELP_FLAGS = REBIND_REQUIRED_FLAGS


REBIND_HELP_MARKER = "rebind-storage-identity"


CLONE_REBIND_PHASE = "clone"


PRODUCTION_REBIND_PHASE = "production"


DEFAULT_DATABASE_URL_FD = 3


CONTAINER_DATABASE_URL_FD = 0


SQL_CATALOG_CURRENT_DB_SQL = "SELECT current_database() AS datname"


SQL_CATALOG_NAMESPACE_SQL = "SELECT to_regclass(%s) AS namespace_regclass"


SQL_CATALOG_DATABASE_OID_SQL = "SELECT oid FROM pg_database WHERE datname = %s"


SQL_CATALOG_SCHEMA_OID_SQL = (
    "SELECT n.oid AS oid FROM pg_namespace n "
    "JOIN pg_class c ON c.relnamespace = n.oid "
    "WHERE c.oid = to_regclass(%s)"
)


SQL_CATALOG_FUNCTION_SQL = "SELECT pg_get_functiondef(%s::regprocedure) AS functiondef"


SQL_CATALOG_FAMILY_SQL = "SELECT to_regclass(%s) AS family_regclass"


SQL_CATALOG_BINDING_SQL = (
    "SELECT database_oid, core_schema_oid, metadata_schema_oid, server_address, server_port "
    "FROM mst2_metadata_namespace"
)


SQL_CATALOG_FAMILY_BINDING_SQL = (
    "SELECT singleton, namespace_uuid, storage_uuid, core_schema_oid, metadata_schema_oid, "
    "family_identity FROM mst2_metadata_family_identity"
)


SQL_CATALOG_GRANT_SQL = "GRANT CONNECT ON DATABASE project TO PUBLIC"


SQL_CATALOG_REVOKE_SQL = "REVOKE CONNECT ON DATABASE project FROM PUBLIC"


RESTORE_SQL_ALLOWLIST = frozenset({
    SQL_CATALOG_CURRENT_DB_SQL,
    SQL_CATALOG_NAMESPACE_SQL,
    SQL_CATALOG_DATABASE_OID_SQL,
    SQL_CATALOG_SCHEMA_OID_SQL,
    SQL_CATALOG_FUNCTION_SQL,
    SQL_CATALOG_FAMILY_SQL,
    SQL_CATALOG_BINDING_SQL,
    SQL_CATALOG_FAMILY_BINDING_SQL,
    SQL_CATALOG_GRANT_SQL,
    SQL_CATALOG_REVOKE_SQL,
})


_RESTORE_CONNECT_SQL = re.compile(
    r"^(GRANT CONNECT ON DATABASE [A-Za-z0-9_]+ TO PUBLIC|"
    r"REVOKE CONNECT ON DATABASE [A-Za-z0-9_]+ FROM PUBLIC)$"
)


def _normalize_sql(statement):
    return " ".join(str(statement).split())


def _strict_bool(value, label):
    if type(value) is not bool:
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "%s must be a JSON boolean" % label,
        )
    return value


def _strict_identity_document(document):
    """Refuse identity evidence whose flags are not real booleans."""
    if not isinstance(document, dict):
        raise BackupError("PG_IDENTITY_SCHEMA", "pg-physical-identity.json must be an object")
    validate_pg_identity(document)
    _strict_bool(document.get("has_mst2_physical_identity_binding"), "has_mst2_physical_identity_binding")
    databases = document.get("databases") or {}
    flags = []
    for database, entry in databases.items():
        if not isinstance(entry, dict):
            raise BackupError("PG_IDENTITY_SCHEMA", "database %s identity is not an object" % database)
        if entry.get("datname") != database:
            raise BackupError(
                "PG_IDENTITY_METADATA_MISMATCH",
                "database key %r does not match datname %r" % (database, entry.get("datname")),
            )
        oid = entry.get("oid")
        if type(oid) is not int:
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "%s.oid must be an integer" % database)
        for field in PG_IDENTITY_BOOL_FIELDS:
            flags.append(_strict_bool(entry.get(field), "%s.%s" % (database, field)))
    aggregate = document.get("has_mst2_physical_identity_binding")
    if aggregate != any(flags[2::3]):
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "archive identity aggregate binding flag disagrees with the per-database flags",
        )
    return document


def _identity_binding_consistent(document):
    return _strict_identity_document(document)


def read_archive_identity(archive_path, *, member=None):
    """Read the unique canonical `pg-physical-identity.json` and validate it."""
    preflight = archive_preflight(archive_path)
    expected = {item["name"]: item for item in preflight.get("members") or ()}
    matches = []
    for name in expected:
        base = name.rsplit("/", 1)[-1]
        if base != PG_IDENTITY_ARCHIVE_MEMBER:
            continue
        if member is not None and name != member:
            continue
        matches.append(name)
    if not matches:
        raise BackupError("PG_IDENTITY_MISSING", "no %s in the archive" % PG_IDENTITY_ARCHIVE_MEMBER)
    if len(matches) != 1:
        raise BackupError("PG_IDENTITY_AMBIGUOUS", "archive carries more than one identity member")
    chosen = matches[0]
    if member is None and chosen not in PG_IDENTITY_CANONICAL_MEMBERS:
        raise BackupError(
            "PG_IDENTITY_MISSING",
            "identity member %s is not the canonical archive path" % chosen,
        )
    payload = None
    with tarfile.open(archive_path, "r:gz") as archive:
        for entry in archive:
            if entry.name != chosen:
                continue
            handle = archive.extractfile(entry)
            if handle is None:
                raise BackupError("PG_IDENTITY_MISSING", "identity member %s has no payload" % chosen)
            payload = handle.read()
            break
    if payload is None:
        raise BackupError("PG_IDENTITY_MISSING", "no %s in the archive" % chosen)
    digest = hashlib.sha256(payload).hexdigest()
    record = expected[chosen]
    if digest != record.get("sha256") or len(payload) != int(record.get("size")):
        raise BackupError("RESTORE_ARCHIVE_UNSAFE", "identity member %s changed after admission" % chosen)
    try:
        document = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("PG_IDENTITY_SCHEMA", "pg-physical-identity.json is unreadable: %s" % exc)
    if not isinstance(document, dict):
        raise BackupError("PG_IDENTITY_SCHEMA", "pg-physical-identity.json must be an object")
    return _strict_identity_document(document)


def verify_archive_identity(document, source_observed):
    """Compare the archive identity with independent source evidence."""
    if isinstance(document, dict) and isinstance(source_observed, dict):
        for key in ("system_identifier", "has_mst2_physical_identity_binding"):
            if (document.get(key) != source_observed.get(key)
                    or type(document.get(key)) is not type(source_observed.get(key))):
                raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "archive and source disagree on %s" % key)
    _strict_identity_document(document)
    if not isinstance(source_observed, dict):
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "source identity evidence is missing")
    _strict_identity_document(source_observed)
    archived_databases = document.get("databases") or {}
    seen = source_observed.get("databases") or {}
    if set(archived_databases) != set(seen):
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH",
            "archive and source evidence database sets differ",
        )
    for database, entry in sorted(archived_databases.items()):
        observed = seen.get(database)
        if not isinstance(observed, dict):
            raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "source evidence lacks database %s" % database)
        for field in PG_IDENTITY_DATABASE_FIELDS:
            if entry.get(field) != observed.get(field) or type(entry.get(field)) is not type(observed.get(field)):
                raise BackupError(
                    "PG_IDENTITY_METADATA_MISMATCH",
                    "%s.%s disagrees with the source evidence" % (database, field),
                )
    return True


def frozen_help_probe(runner, image):
    """Frozen offline DEP-DL-07 probe against the pinned image."""
    if not _fixed_image_id(image):
        raise BackupError(
            "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
            "the DEP-DL-07 probe requires an immutable sha256 image id",
        )
    argv = [
        "run", "--rm", "--network", "none", "--entrypoint", "mega2", str(image),
        "service", "rebind-storage-identity", "--help",
    ]
    rc, out, err = _runner_call(runner, argv)
    text = (out or "") + (err or "")
    missing = [
        flag for flag in REBIND_HELP_FLAGS
        if not re.search(r"(?<![A-Za-z0-9_-])%s(?![A-Za-z0-9_-])" % re.escape(flag), text)
    ]
    advertises = rc == 0 and REBIND_HELP_MARKER in text and not missing
    return {
        "image": str(image),
        "argv": argv,
        "rc": rc,
        "advertises_rebind": advertises,
        "missing_flags": missing,
        "help": text,
    }


def _runner_accepts_input(runner):
    run = getattr(runner, "run", None)
    if run is None:
        return False
    try:
        signature = inspect.signature(run)
    except (TypeError, ValueError):
        return True
    for parameter in signature.parameters.values():
        if parameter.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if parameter.name == "input":
            return True
    return False


def _runner_call(runner, argv, *, input=None):
    if input is None:
        return runner.run(argv)
    if not _runner_accepts_input(runner):
        raise BackupError(
            "IDENTITY_REBIND_FAILED",
            "the restore runner does not accept the database URL input channel",
        )
    return runner.run(argv, input=input)


def _read_database_url_fd(fd):
    """Read the selected host descriptor. Missing or empty input refuses.

    The caller's descriptor stays open: the payload is read from a duplicate
    so rewind and a later close of the original fd remain valid.
    """
    if type(fd) is not int or fd < 0:
        raise BackupError(
            "IDENTITY_REBIND_FAILED",
            "rebind requires a selected host database URL descriptor",
        )
    duplicate = None
    chunks = []
    try:
        duplicate = os.dup(fd)
        with os.fdopen(duplicate, "rb", closefd=True) as handle:
            duplicate = None
            position = handle.tell() if handle.seekable() else None
            try:
                while True:
                    block = handle.read(65536)
                    if not block:
                        break
                    chunks.append(block)
            finally:
                if position is not None:
                    handle.seek(position)
    except OSError:
        if duplicate is not None:
            try:
                os.close(duplicate)
            except OSError:
                pass
        raise BackupError(
            "IDENTITY_REBIND_FAILED",
            "the selected database URL descriptor is unavailable",
        )
    payload = b"".join(chunks)
    if not payload.strip():
        raise BackupError(
            "IDENTITY_REBIND_FAILED",
            "the selected database URL descriptor carried no input",
        )
    return payload


def _redact_secret(text, secret):
    rendered = "" if text is None else str(text)
    if not secret:
        return rendered
    needle = secret.decode("utf-8", "replace") if isinstance(secret, (bytes, bytearray)) else str(secret)
    if needle:
        rendered = rendered.replace(needle, "<redacted>")
        rendered = rendered.replace(needle.strip(), "<redacted>")
    return rendered


def _rebind_argv(image, *, target_server_address, target_server_port, expected_identity, mode, network="host"):
    return [
        "run", "--rm", "-i", "--network", str(network or "host"), "--entrypoint", "mega2", str(image),
        "service", "rebind-storage-identity",
        "--database-url-fd", str(CONTAINER_DATABASE_URL_FD),
        "--target-server-address", str(target_server_address),
        "--target-server-port", str(target_server_port),
        "--expected-identity-json", json.dumps(expected_identity, sort_keys=True),
        "--mode", str(mode),
    ]


def restore_identity_rebind(
    runner,
    identity_document,
    target,
    *,
    target_server_address,
    target_server_port=None,
    database_url_fd=None,
    image=None,
    phase=CLONE_REBIND_PHASE,
    mode="rebind",
):
    """DEP-DL-07 rebind on the restore path before `verify-clone`."""
    document = identity_document or {}
    if document:
        _strict_identity_document(document)
    if not document.get("has_mst2_physical_identity_binding"):
        return {"required": False, "phase": phase, "rebound": False, "probe": None}
    if not image:
        raise BackupError(
            "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
            "a bound archive requires the pinned image for the DEP-DL-07 probe",
        )
    probe = frozen_help_probe(runner, image)
    if not probe["advertises_rebind"]:
        raise BackupError(
            "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
            "image %s does not advertise the DEP-DL-07 rebind primitive" % image,
        )
    if mode not in ("rebind", "verify-only"):
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind mode must be rebind or verify-only")
    address = target_server_address or (target or {}).get("server_address")
    port = target_server_port if target_server_port is not None else (target or {}).get("server_port")
    if not address or port in (None, ""):
        raise BackupError(
            "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
            "rebind requires a separate target server address and port",
        )
    selected_fd = database_url_fd
    if selected_fd is None:
        selected_fd = (target or {}).get("database_url_fd", DEFAULT_DATABASE_URL_FD)
    payload = _read_database_url_fd(selected_fd)
    argv = _rebind_argv(
        image,
        target_server_address=address,
        target_server_port=port,
        expected_identity=document,
        mode=mode,
        network=(target or {}).get("network") or "host",
    )
    joined = " ".join(argv)
    secret_text = payload.decode("utf-8", "replace")
    if secret_text and secret_text in joined:
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind argv must not carry the database URL")
    rc, out, err = _runner_call(runner, argv, input=payload)
    err = _redact_secret(err, payload)
    out = _redact_secret(out, payload)
    if rc == 22:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "rebind refused the expected identity")
    if rc == 23:
        raise BackupError("REBIND_PRECONDITION_FAILED", "rebind precondition failed")
    if rc != 0:
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind refused")
    try:
        summary = json.loads(out) if out and out.strip() else None
    except json.JSONDecodeError:
        summary = None
    if not isinstance(summary, dict) or not summary:
        raise BackupError("IDENTITY_REBIND_FAILED", "rebind returned no JSON summary")
    return {
        "required": True,
        "phase": phase,
        "rebound": mode == "rebind",
        "probe": probe,
        "argv": argv,
        "target_server_address": address,
        "target_server_port": int(port),
        "document": summary,
        "image": str(image),
        "database_url_fd": selected_fd,
        "container_database_url_fd": CONTAINER_DATABASE_URL_FD,
    }


def restore_sql_statements_guard(statements):
    """Allow only this module's catalogue reads and CONNECT grant/revoke."""
    checked = []
    for statement in statements:
        text = _normalize_sql(statement)
        if not text or ";" in text or "--" in text or "/*" in text or "*/" in text:
            raise BackupError("IDENTITY_SQL_BYPASS_FORBIDDEN", "unsafe restore SQL")
        if text not in RESTORE_SQL_ALLOWLIST and not _RESTORE_CONNECT_SQL.fullmatch(text):
            raise BackupError(
                "IDENTITY_SQL_BYPASS_FORBIDDEN",
                "the restore path must not edit the metadata catalogue",
            )
        checked.append(text)
    return len(checked)


def restore_sql_query(pg, sql, params=()):
    restore_sql_statements_guard([sql])
    return pg.query(sql, params)


def restore_sql_execute(pg, sql, params=()):
    restore_sql_statements_guard([sql])
    return pg.execute(sql, params)


def _oracle_query(pg, sql, params):
    return restore_sql_query(pg, sql, params)


def _normalize_inet(value):
    text = "" if value is None else str(value).strip()
    if "/" in text:
        text = text.split("/", 1)[0]
    return text


def _exactly_one_row(rows):
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    return rows[0]


def sql_catalog_oracle(pg, database, *, expected=None):
    """Read live OIDs and the persisted physical binding for one database."""
    expected = dict(expected or {})
    current_rows = _oracle_query(pg, SQL_CATALOG_CURRENT_DB_SQL, ())
    current = _exactly_one_row(current_rows)
    current_name = None if current is None else current.get("datname")
    namespace_rows = _oracle_query(pg, SQL_CATALOG_NAMESPACE_SQL, ("mst2_metadata_namespace",))
    database_rows = _oracle_query(pg, SQL_CATALOG_DATABASE_OID_SQL, (database,))
    schema_rows = _oracle_query(pg, SQL_CATALOG_SCHEMA_OID_SQL, ("mst2_metadata_namespace",))
    function_rows = _oracle_query(pg, SQL_CATALOG_FUNCTION_SQL, ("mst2_route_scope_valid(text)",))
    family_rows = _oracle_query(pg, SQL_CATALOG_FAMILY_SQL, ("mst2_metadata_family_identity",))
    namespace = (namespace_rows[0] or {}).get("namespace_regclass") if namespace_rows else None
    database_oid = (database_rows[0] or {}).get("oid") if database_rows else None
    schema_oid = (schema_rows[0] or {}).get("oid") if schema_rows else None
    functiondef = (function_rows[0] or {}).get("functiondef") if function_rows else None
    family = (family_rows[0] or {}).get("family_regclass") if family_rows else None
    binding = None
    family_binding = None
    if namespace:
        binding = _exactly_one_row(_oracle_query(pg, SQL_CATALOG_BINDING_SQL, ()))
    family_required = expected.get("family_required", True) if expected else True
    if family and family_required:
        family_binding = _exactly_one_row(_oracle_query(pg, SQL_CATALOG_FAMILY_BINDING_SQL, ()))
    report = {
        "database": database,
        "present": bool(namespace) and database_oid is not None and schema_oid is not None and bool(functiondef),
        "namespace": namespace,
        "database_oid": database_oid,
        "schema_oid": schema_oid,
        "functiondef": functiondef,
        "family": family,
        "binding": binding,
        "family_binding": family_binding,
        "server_address": None if binding is None else binding.get("server_address"),
        "server_port": None if binding is None else binding.get("server_port"),
        "current_database": current_name,
    }
    if current_name != database:
        report["present"] = False
    if expected:
        embedded = expected.get("embedded_oid", expected.get("schema_oid"))
        required_values = (database_oid, schema_oid, embedded)
        if any(value is None for value in required_values):
            report["present"] = False
        if expected.get("database_oid") is not None and int(database_oid or -1) != int(expected["database_oid"]):
            report["present"] = False
        if expected.get("schema_oid") is not None and int(schema_oid or -1) != int(expected["schema_oid"]):
            report["present"] = False
        if not isinstance(binding, dict):
            report["present"] = False
        else:
            if binding.get("database_oid") != database_oid or binding.get("core_schema_oid") != schema_oid:
                report["present"] = False
            if expected.get("database_oid") is not None and binding.get("database_oid") != expected.get("database_oid"):
                report["present"] = False
            if expected.get("schema_oid") is not None and binding.get("core_schema_oid") != expected.get("schema_oid"):
                report["present"] = False
            wanted_address = expected.get("server_address")
            wanted_port = expected.get("server_port")
            if wanted_address is None or _normalize_inet(binding.get("server_address")) != _normalize_inet(wanted_address):
                report["present"] = False
            if wanted_port is None or int(binding.get("server_port") or -1) != int(wanted_port):
                report["present"] = False
        if embedded is None or not re.search(
            r"(?<![0-9])%s(?![0-9])" % re.escape(str(embedded)), str(functiondef or "")
        ):
            report["present"] = False
        metadata_oid = expected.get("metadata_schema_oid", schema_oid)
        if family_required:
            if not family or not isinstance(family_binding, dict):
                report["present"] = False
            else:
                if family_binding.get("core_schema_oid") != schema_oid:
                    report["present"] = False
                if metadata_oid is not None and family_binding.get("metadata_schema_oid") != metadata_oid:
                    report["present"] = False
                if binding and family_binding.get("metadata_schema_oid") != binding.get("metadata_schema_oid"):
                    report["present"] = False
    return report


def verify_identity_rebind_persisted(pg, database, *, expected=None):
    """Confirm the rebind through the SQL Catalog Oracle."""
    required = {"database_oid", "schema_oid", "server_address", "server_port"}
    if not isinstance(expected, dict) or any(expected.get(field) is None for field in required):
        raise BackupError("SQL_CATALOG_ORACLE_MISMATCH", "complete expected rebind evidence is required")
    oracle = sql_catalog_oracle(pg, database, expected=expected)
    if not oracle["present"]:
        raise BackupError(
            "SQL_CATALOG_ORACLE_MISMATCH",
            "the DEP-DL-07 rebind is not persisted on %s" % database,
        )
    return oracle


def _restart_update_arg(policy, retry_count):
    # `on-failure:0` is not accepted by Compose; no count means unlimited retries.
    if policy == "on-failure" and retry_count:
        return "on-failure:%d" % int(retry_count)
    return policy


def _require_bool_running(value, label):
    if type(value) is not bool:
        raise BackupError(
            "ROLLBACK_RUNTIME_MISMATCH",
            "%s running evidence is not a boolean" % label,
        )
    return value


def _live_running(raw, name):
    state = raw.get("State") if isinstance(raw, dict) else None
    if not isinstance(state, dict) or "Running" not in state:
        raise BackupError(
            "ROLLBACK_RUNTIME_MISMATCH",
            "%s inspect lacks boolean Running evidence" % name,
        )
    return _require_bool_running(state.get("Running"), name)


def _require_fence_runtime_evidence(fence_state):
    present = list(_present_services(fence_state))
    limits = fence_state.get("restart_retry_limits") or {}
    if limits and not isinstance(limits, dict):
        raise BackupError("ROLLBACK_RUNTIME_MISMATCH", "restart retry limits are not a mapping")
    for name in present:
        snapshot = fence_state["services"][name]
        _require_bool_running(snapshot.get("was_running"), name)
        policy = snapshot.get("restart_policy")
        if not isinstance(policy, str) or not policy:
            raise BackupError("ROLLBACK_RUNTIME_MISMATCH", "%s restart policy evidence is incomplete" % name)
        if policy == "on-failure":
            retry = limits.get(name)
            if type(retry) is not int:
                raise BackupError(
                    "ROLLBACK_RUNTIME_MISMATCH",
                    "%s on-failure retry limit is missing" % name,
                )
    return present


def rollback_restore_runtime(docker, fence_state):
    """Restore every recorded restart policy, then start only `was_running`."""
    present = _require_fence_runtime_evidence(fence_state)
    limits = dict(fence_state.get("restart_retry_limits") or {})
    policies = {}
    retries = {}
    for name in present:
        policy = fence_state["services"][name]["restart_policy"]
        retry = limits.get(name)
        rc, out, err = docker.run(["update", "--restart=%s" % _restart_update_arg(policy, retry), name])
        if rc != 0:
            raise BackupError(
                "ROLLBACK_RESTART_POLICY_FAILED",
                "restart policy restore failed for %s: %s" % (name, err.strip()),
            )
        policies[name] = policy
        retries[name] = retry
    started = []
    left_stopped = []
    for name in present:
        wanted = fence_state["services"][name]["was_running"]
        current_raw = _inspect_restore_container(docker, name)
        current_running = _live_running(current_raw, name)
        if wanted and not current_running:
            rc, out, err = docker.run(["start", name])
            if rc != 0:
                raise BackupError("ROLLBACK_RESTART_FAILED", "docker start failed for %s: %s" % (name, err.strip()))
            started.append(name)
        elif (not wanted) and current_running:
            rc, out, err = docker.run(["stop", name])
            if rc != 0:
                raise BackupError("ROLLBACK_REBUILD_FAILED", "docker stop failed for %s: %s" % (name, err.strip()))
        if not wanted:
            left_stopped.append(name)
    failures = 0
    created = []
    for name in present:
        final_raw = _inspect_restore_container(docker, name)
        final = service_snapshot(final_raw, docker=docker)
        wanted = fence_state["services"][name]["was_running"]
        policy = policies[name]
        observed_policy = ((final_raw.get("HostConfig") or {}).get("RestartPolicy") or {})
        if final.get("restart_policy") != policy:
            failures += 1
        retry = retries.get(name)
        if retry is not None and int(observed_policy.get("MaximumRetryCount") or 0) != int(retry):
            failures += 1
        if _live_running(final_raw, name) is not wanted:
            failures += 1
        if wanted and name not in started and _live_running(final_raw, name) is not True:
            failures += 1
    for name in fence_state.get("absent_services") or ():
        rc, out, err = docker.run(["inspect", name])
        if rc == 0:
            created.append(name)
            failures += 1
        elif not re.search(r"no such container|container[^\n]*not found|no such object", err or "", re.IGNORECASE):
            raise BackupError(
                "ROLLBACK_CONTAINER_MISSING",
                "cannot prove %s is absent: %s" % (name, (err or "").strip()),
            )
    if failures:
        raise BackupError(
            "ROLLBACK_RUNTIME_MISMATCH",
            "rollback runtime subset failures: %d" % failures,
        )
    return {
        "restart_policies": policies,
        "max_retry_counts": retries,
        "started": started,
        "left_stopped": left_stopped,
        "absent": sorted(fence_state.get("absent_services") or ()),
        "created": created,
        "subset_failures": failures,
    }


def current_started_ok(docker, name):
    return _live_running(_inspect_restore_container(docker, name), name) is True


def bound_databases(document):
    """Databases with a physical binding. The others have no catalog row to read back."""
    names = sorted(
        name for name, entry in (document.get("databases") or {}).items()
        if entry.get("has_mst2_physical_identity_binding") is True
    )
    if not names:
        raise BackupError("PG_IDENTITY_EMPTY", "bound archive names no bound database")
    return names


def _expected_oracle_for(expected_oracle, name, databases):
    if isinstance(expected_oracle, dict) and name in expected_oracle and isinstance(expected_oracle[name], dict):
        return dict(expected_oracle[name])
    if len(databases) != 1:
        raise BackupError(
            "SQL_CATALOG_ORACLE_MISMATCH",
            "multi-database restore requires expected oracle evidence for %s" % name,
        )
    if not isinstance(expected_oracle, dict):
        raise BackupError("SQL_CATALOG_ORACLE_MISMATCH", "complete expected rebind evidence is required")
    return dict(expected_oracle)


def _bind_oracle_to_target(expected, target):
    bound = dict(expected or {})
    address = (target or {}).get("server_address")
    port = (target or {}).get("server_port")
    if not address or port in (None, ""):
        raise BackupError(
            "SQL_CATALOG_ORACLE_MISMATCH",
            "oracle expectations must bind to the actual target endpoint",
        )
    if bound.get("server_address") is not None and _normalize_inet(bound.get("server_address")) != _normalize_inet(address):
        raise BackupError(
            "SQL_CATALOG_ORACLE_MISMATCH",
            "expected oracle address does not match the restore target",
        )
    if bound.get("server_port") is not None and int(bound.get("server_port")) != int(port):
        raise BackupError(
            "SQL_CATALOG_ORACLE_MISMATCH",
            "expected oracle port does not match the restore target",
        )
    bound["server_address"] = address
    bound["server_port"] = port
    return bound


def _database_client(pg, pg_factory, database):
    if pg_factory is not None:
        client = pg_factory(database)
        if client is None or not hasattr(client, "query"):
            raise BackupError(
                "SQL_CATALOG_ORACLE_MISMATCH",
                "a fresh database-specific client is required for %s" % database,
            )
        return client
    if pg is None or not hasattr(pg, "query"):
        raise BackupError("SQL_CATALOG_ORACLE_MISMATCH", "SQL Catalog Oracle client is missing")
    return pg


def prepare_restore_before_clone(
    runner,
    pg,
    docker,
    *,
    archive_path,
    source_identity,
    image,
    target,
    clone_kwargs,
    database,
    expected_oracle,
    start_target=None,
    pg_factory=None,
):
    """Rebind and read back the target identity before `verify-clone` starts."""
    document = read_archive_identity(archive_path)
    verify_archive_identity(document, source_identity)
    bound = document.get("has_mst2_physical_identity_binding") is True
    if bound:
        if not image:
            raise BackupError(
                "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
                "a bound archive requires the pinned image for the DEP-DL-07 probe",
            )
        probe = frozen_help_probe(runner, image)
        if not probe["advertises_rebind"]:
            raise BackupError(
                "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
                "image %s does not advertise the DEP-DL-07 rebind primitive" % image,
            )
        if start_target is None:
            raise BackupError(
                "SQL_CATALOG_ORACLE_MISMATCH",
                "two target starts and fresh catalog readbacks are required before verify-clone",
            )
    rebind = restore_identity_rebind(
        runner,
        document,
        target,
        target_server_address=(target or {}).get("server_address"),
        target_server_port=(target or {}).get("server_port"),
        database_url_fd=(target or {}).get("database_url_fd", DEFAULT_DATABASE_URL_FD),
        image=image,
        phase=CLONE_REBIND_PHASE,
    )
    first = None
    second = None
    first_by_database = {}
    second_by_database = {}
    if rebind.get("required"):
        databases = bound_databases(document)
        if len(databases) > 1 and pg_factory is None:
            raise BackupError(
                "SQL_CATALOG_ORACLE_MISMATCH",
                "multi-database restore requires a fresh client for each database",
            )

        start_target()
        for name in databases:
            expected = _bind_oracle_to_target(_expected_oracle_for(expected_oracle, name, databases), target)
            first_by_database[name] = verify_identity_rebind_persisted(
                _database_client(pg, pg_factory, name), name, expected=expected
            )
        start_target()
        for name in databases:
            expected = _bind_oracle_to_target(_expected_oracle_for(expected_oracle, name, databases), target)
            second_by_database[name] = verify_identity_rebind_persisted(
                _database_client(pg, pg_factory, name), name, expected=expected
            )
        first = first_by_database.get(database)
        second = second_by_database.get(database)
    clone = verify_clone(docker, **clone_kwargs)
    return {
        "identity": document,
        "rebind": rebind,
        "oracle_first": first,
        "oracle_second": second,
        "oracle_first_by_database": first_by_database,
        "oracle_second_by_database": second_by_database,
        "clone": clone,
    }



RESTORE_SQL_ALLOW_PREFIXES = (
    "SELECT ",
    "GRANT CONNECT ON DATABASE ",
    "REVOKE CONNECT ON DATABASE ",
)


AUTHORITY_SIGNATURE_SCHEMA = "mega2.authority-signature.v1"


PINNED_OVERRIDE_NAME = "pinned-images-override.yml"


ACTIVE_TAG_TEMPLATE = "mega2-active/%s/%s:current"


OLD_GENERATION_SUFFIX = ".gen"


CUTOVER_PROGRESS_NAME = ".restore-cutover-progress.json"


CUTOVER_LOCK_NAME = ".restore-cutover.lock"


def authority_artifact_path(mega2_root):
    return Path(mega2_root) / AUTHORITY_ARTIFACT


def authority_signature(manifest_document, *, generation, manifest_bytes=None):
    """Re-sign body. The digest is the SHA-256 of the committed manifest bytes."""
    if manifest_bytes is None:
        raise BackupError("AUTHORITY_SIGNATURE_BYTES", "authority signature requires the committed manifest bytes")
    payload = {
        "schema": AUTHORITY_SIGNATURE_SCHEMA,
        "project": manifest_document.get("project"),
        "deployment_id": manifest_document.get("deployment_id"),
        "generation": int(generation),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
    }
    return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def _atomic_write_preserving_parent(path, payload, *, mode=ARCHIVE_MODE):
    """Atomically replace a 0600 file without changing its data-directory mode."""
    path = Path(path)
    if path.is_symlink() or not path.parent.is_dir() or path.parent.is_symlink():
        raise BackupError("UNSAFE_PATH", "authority target parent is not a real directory: %s" % path.parent)
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    staged = path.with_name(path.name + ".tmp")
    handle = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, mode)
        os.replace(staged, path)
        parent = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        if staged.exists():
            staged.unlink()
    return path


def resign_authority_artifact(mega2_root, manifest_document, *, generation=None, manifest_bytes=None):
    """Atomically re-sign the target `.mega2-authority.json` from committed bytes."""
    generation = int(generation if generation is not None else (manifest_document or {}).get("generation") or 0)
    path = authority_artifact_path(mega2_root)
    payload = authority_signature(manifest_document, generation=generation, manifest_bytes=manifest_bytes)
    _atomic_write_preserving_parent(path, payload, mode=ARCHIVE_MODE)
    return {
        "path": str(path),
        "generation": generation,
        "mode": mode_of(path),
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
    }


def cleanup_old_generation_residue(mega2_root, generation):
    """Remove artefacts of earlier generations after the re-sign."""
    root = Path(mega2_root)
    removed = []
    prefix = AUTHORITY_ARTIFACT + OLD_GENERATION_SUFFIX
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if not path.name.startswith(prefix) or not path.is_file() or path.is_symlink():
                continue
            suffix = path.name[len(prefix):]
            if suffix.isdigit() and int(suffix) < int(generation):
                path.unlink()
                removed.append(str(path))
    return {
        "removed": removed,
        "generation": int(generation),
        "kept": str(authority_artifact_path(root)),
    }


def active_current_tag(project, service):
    """The dedicated per-project active tag; never the shared floating `:latest`."""
    return ACTIVE_TAG_TEMPLATE % (project, service)


def _require_cutover_image_ids(image_ids, services):
    if not isinstance(image_ids, dict) or not image_ids:
        raise BackupError("SHARED_LATEST_MUTATION", "cutover requires a non-empty pinned image map")
    if set(image_ids) != set(services):
        raise BackupError(
            "CUTOVER_IMAGE_SET_INVALID",
            "cutover image map must name every verified service",
        )
    pinned = {}
    for service, image_id in image_ids.items():
        text = str(image_id or "")
        if not text or ":latest" in text or not _fixed_image_id(text):
            raise BackupError("SHARED_LATEST_MUTATION", "%s has no pinned final image id: %r" % (service, image_id))
        pinned[service] = text
    return pinned


def reset_active_current_tags(docker, project, image_ids):
    """Set only `mega2-active/<project>/<service>:current` to the final image id."""
    pinned = _require_cutover_image_ids(image_ids, image_ids)
    tags = {}
    for service, image_id in sorted(pinned.items()):
        tag = active_current_tag(project, service)
        rc, out, err = docker.run(["tag", image_id, tag])
        if rc != 0:
            raise BackupError("ACTIVE_TAG_FAILED", "cannot set %s: %s" % (tag, err.strip()))
        tags[service] = tag
    return {"tags": tags, "project": project, "shared_latest_touched": False}


def render_pinned_images_override(image_ids, *, project="mega2"):
    """Render the established pin contract for a standalone image-id map."""
    entries = _pinned_images_from_ids({"project": project}, image_ids)
    return _manifest_module().render_pinned_override(
        project, entries, bypass_website_db_init="website-db-init" in entries
    )


def write_pinned_images_override(authority_root, image_ids, *, project="mega2", document=None):
    """Write `$AUTHORITY_ROOT/pinned-images-override.yml` using the existing renderer."""
    entries = _pinned_images_from_ids(document or {"project": project}, image_ids)
    path = _manifest_module().write_pinned_override(
        authority_root,
        project,
        entries,
        bypass_website_db_init="website-db-init" in entries,
    )
    return {
        "path": str(path),
        "pull_policy": "never",
        "services": sorted(entries),
        "mode": mode_of(path),
    }


def _cutover_progress_path(authority_root):
    return Path(authority_root) / CUTOVER_PROGRESS_NAME


def _read_cutover_progress(authority_root):
    path = _cutover_progress_path(authority_root)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("CUTOVER_PROGRESS_CORRUPT", "cutover progress is unreadable: %s" % exc)
    if not isinstance(document, dict):
        raise BackupError("CUTOVER_PROGRESS_CORRUPT", "cutover progress must be an object")
    return document


def _write_cutover_progress(authority_root, document):
    write_private_file(_cutover_progress_path(authority_root), json.dumps(document, sort_keys=True, indent=2) + "\n")


def _cutover_service_map(fence_state):
    containers = sorted((fence_state.get("services") or {}))
    mapping = dict(fence_state.get("compose_services") or {name: name for name in containers})
    if set(mapping) != set(containers) or any(not isinstance(value, str) or not value for value in mapping.values()):
        raise BackupError("CUTOVER_FENCE_REQUIRED", "restore fence has no complete Compose service mapping")
    return mapping


def _require_verified_cutover(authority_root, fence_state, tx_id, clone_evidence):
    if not isinstance(fence_state, dict) or not fence_state.get("tx_id"):
        raise BackupError("CUTOVER_FENCE_REQUIRED", "cutover commit requires the persisted restore fence")
    if fence_state.get("tx_id") != tx_id:
        raise BackupError("CUTOVER_TX_MISMATCH", "cutover tx_id does not match the restore fence")
    stored = load_persisted_restore_fence(authority_root, tx_id, fence_state)
    for field in ("services", "compose_services", "absent_services", "external_pg_lock_state", "restart_retry_limits"):
        if fence_state.get(field) != stored.get(field):
            raise BackupError("CUTOVER_FENCE_REQUIRED", "caller fence %s differs from durable evidence" % field)
    services = sorted(set(_cutover_service_map(stored).values()))
    if not isinstance(clone_evidence, dict) or clone_evidence.get("ready") is not True:
        raise BackupError("VERIFY_CLONE_REQUIRED", "cutover commit requires a green verify-clone result")
    if clone_evidence.get("tx_id") != tx_id:
        raise BackupError("CUTOVER_TX_MISMATCH", "verify-clone evidence belongs to another transaction")
    if sorted(clone_evidence.get("services") or []) != services:
        raise BackupError("VERIFY_CLONE_REQUIRED", "verify-clone service set does not match the persisted fence")
    if not isinstance(clone_evidence.get("probes"), list) or not clone_evidence["probes"]:
        raise BackupError("VERIFY_CLONE_REQUIRED", "verify-clone evidence has no successful probes")
    if clone_evidence.get("outbox_unchanged") is not True or clone_evidence.get("temp_stack_removed") is not True:
        raise BackupError("VERIFY_CLONE_REQUIRED", "verify-clone evidence is incomplete")
    return stored, services


def _pinned_images_from_ids(document, image_ids):
    previous = copy.deepcopy((document or {}).get("pinned_images") or {})
    pinned = previous if isinstance(previous, dict) else {}
    project = (document or {}).get("project") or "mega2"
    for service, image_id in sorted(image_ids.items()):
        prior = pinned.get(service) if isinstance(pinned.get(service), dict) else {}
        image_ref = prior.get("image_ref") or image_id
        if image_ref.startswith("sha256:"):
            digest_ref = image_id
        else:
            repository = image_ref.split("@", 1)[0]
            if ":" in repository.rsplit("/", 1)[-1]:
                repository = repository.rsplit(":", 1)[0]
            digest_ref = "%s@%s" % (repository, image_id)
        pinned[service] = {
            "image_ref": image_ref,
            "image_id": image_id,
            "digest": image_id,
            "digest_ref": digest_ref,
            "repo_digests": [digest_ref],
            "current_tag": active_current_tag(project, service),
        }
    return pinned


def _fsync_directory(path):
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _cutover_result(tx_id, document, *, bumped, rolled_forward, signature, residue, active, override):
    return {
        "stage": "restore-cutover-commit",
        "tx_id": tx_id,
        "generation": _manifest_module().current_generation(document),
        "bumped": bool(bumped),
        "rolled_forward": bool(rolled_forward),
        "manifest_sha256": signature["manifest_sha256"],
        "authority_artifact": signature,
        "residue_removed": residue["removed"],
        "active_tags": active["tags"],
        "pinned_override": override,
        "shared_latest_touched": False,
    }


COMMIT_STAMPED_FIELDS = ("generation", "updated_at", "authority_tx_id", "manifest_version")


def _require_committed_candidate(document, candidate):
    """The target generation on disk must be this transaction's own candidate."""
    def normalized(value):
        return {key: item for key, item in value.items() if key not in COMMIT_STAMPED_FIELDS}

    if normalized(document) != normalized(candidate):
        raise BackupError(
            "RESTORE_GENERATION_MISMATCH",
            "the target generation on disk was committed by another transaction",
        )


def commit_restore_cutover(
    docker,
    *,
    authority_root,
    mega2_root,
    manifest_path,
    manifest_document,
    fence_state,
    tx_id,
    image_ids,
    clone_evidence,
    project="mega2",
    dir_sync=None,
):
    """Commit and activate one verified restore generation under a single lock."""
    manifest_module = _manifest_module()
    lock_path = Path(authority_root) / CUTOVER_LOCK_NAME
    Path(authority_root).mkdir(parents=True, exist_ok=True)
    lock = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    generation_lock = None
    try:
        # Every other generation writer takes this lock, so the generation
        # cannot move between the check, the commit and the signature.
        if Path(manifest_path).parent.is_dir():
            generation_lock = manifest_module._generation_lock(manifest_path)
        on_disk = manifest_module.load_manifest(manifest_path)
        if not isinstance(on_disk, dict):
            raise BackupError("MANIFEST_MISSING", "cutover commit requires the deployment manifest")
        try:
            if manifest_document is not None:
                manifest_module.validate_manifest(manifest_document)
        except manifest_module.AuthorityError as exc:
            raise BackupError(exc.code, exc.message) from exc
        root_resolved = Path(authority_root).resolve()
        if Path(manifest_path).resolve().parent != root_resolved:
            raise BackupError("CUTOVER_PROJECT_MISMATCH", "manifest is outside the target authority root")
        if Path(on_disk.get("authority_root") or "").resolve() != root_resolved:
            raise BackupError("CUTOVER_PROJECT_MISMATCH", "on-disk authority root differs from the target")
        manifest_project = on_disk.get("project")
        if project and manifest_project and project != manifest_project:
            raise BackupError("CUTOVER_PROJECT_MISMATCH", "cutover project does not match the manifest")
        project = manifest_project or project
        for field in ("project", "deployment_id", "authority_root"):
            supplied = (manifest_document or {}).get(field)
            if field == "authority_root" and supplied is not None:
                if Path(supplied).resolve() != Path(on_disk.get(field) or "").resolve():
                    raise BackupError("CUTOVER_DEPLOYMENT_MISMATCH", "candidate %s differs from disk" % field)
            elif supplied is not None and supplied != on_disk.get(field):
                raise BackupError("CUTOVER_DEPLOYMENT_MISMATCH", "candidate %s differs from disk" % field)
        stored_fence, services = _require_verified_cutover(authority_root, fence_state, tx_id, clone_evidence)
        pinned_ids = _require_cutover_image_ids(image_ids, services)
        if clone_evidence.get("image_ids") != pinned_ids:
            raise BackupError("VERIFY_CLONE_REQUIRED", "verify-clone image map differs from the final image map")

        # Authority identity and state always come from disk, never from a
        # caller-supplied foreign candidate. Existing pins are retained. Only
        # descriptive, non-authority fields may be supplied by the caller.
        protected = {
            "schema_version", "manifest_version", "project", "deployment_id", "authority_root",
            "generation", "authority_tx_id", "challenge_state", "active_grant", "pinned_images", "updated_at",
        }
        candidate = copy.deepcopy(on_disk)
        for key, value in (manifest_document or {}).items():
            if key not in protected:
                candidate[key] = copy.deepcopy(value)
        candidate["project"] = project
        candidate["authority_root"] = str(root_resolved)
        candidate["pinned_images"] = _pinned_images_from_ids(on_disk, pinned_ids)
        try:
            manifest_module.validate_manifest(candidate)
        except manifest_module.AuthorityError as exc:
            raise BackupError(exc.code, exc.message) from exc
        digest = manifest_module.candidate_digest({
            "tx_id": tx_id,
            "deployment_id": on_disk.get("deployment_id"),
            "project": project,
            "image_ids": pinned_ids,
            "document": candidate,
        })
        progress = _read_cutover_progress(authority_root)
        if progress and progress.get("phase") == "done" and progress.get("tx_id") != tx_id:
            progress = None
        if progress and progress.get("tx_id") != tx_id:
            raise BackupError("CUTOVER_TX_MISMATCH", "another cutover transaction is still in progress")
        if progress and progress.get("phase") == "done":
            # A completed retry is a read-only report. It must never re-tag a
            # later re-pin or rewrite its override with stale caller images.
            document = manifest_module.load_manifest(manifest_path)
            generation = manifest_module.current_generation(document)
            if generation != int(progress.get("to_generation") or -1):
                raise BackupError("RESTORE_GENERATION_MISMATCH", "completed cutover generation drifted")
            manifest_bytes = Path(manifest_path).read_bytes()
            signature = {
                "path": str(authority_artifact_path(mega2_root)),
                "generation": generation,
                "mode": mode_of(authority_artifact_path(mega2_root)),
                "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            }
            active = {"tags": {name: active_current_tag(project, name) for name in services}}
            override = {
                "path": str(Path(authority_root) / PINNED_OVERRIDE_NAME),
                "pull_policy": "never",
                "services": sorted((document.get("pinned_images") or {}).keys()),
                "mode": mode_of(Path(authority_root) / PINNED_OVERRIDE_NAME),
            }
            result = _cutover_result(
                tx_id, document, bumped=False, rolled_forward=True,
                signature=signature, residue={"removed": []}, active=active, override=override,
            )
            result["manifest"] = str(manifest_path)
            return result
        if progress:
            if pinned_ids != (progress.get("image_ids") or {}):
                raise BackupError("CUTOVER_CANDIDATE_MISMATCH", "cutover retry changed the final image map")
            candidate = copy.deepcopy(progress.get("candidate_document") or candidate)
            digest = progress.get("candidate_sha256") or digest
            try:
                manifest_module.validate_manifest(candidate)
            except manifest_module.AuthorityError as exc:
                raise BackupError(exc.code, exc.message) from exc
        else:
            progress = {
                "tx_id": tx_id,
                "candidate_sha256": digest,
                "candidate_document": candidate,
                "from_generation": manifest_module.current_generation(on_disk),
                "to_generation": manifest_module.current_generation(on_disk) + 1,
                "project": project,
                "deployment_id": on_disk.get("deployment_id"),
                "image_ids": pinned_ids,
                "phase": "started",
            }
            _write_cutover_progress(authority_root, progress)

        disk_document = manifest_module.load_manifest(manifest_path)
        disk_generation = manifest_module.current_generation(disk_document)
        if disk_generation == int(progress["to_generation"]):
            if manifest_module.pending_sync(manifest_path):
                committed = manifest_module.commit_generation(
                    manifest_path,
                    candidate,
                    dir_sync=dir_sync,
                    expected_generation=progress["from_generation"],
                    tx_id=tx_id,
                    candidate_sha256=digest,
                    held_lock=True,
                )
            else:
                committed = {
                    "generation": disk_generation,
                    "bumped": False,
                    "rolled_forward": True,
                    "document": disk_document,
                }
        elif disk_generation == int(progress["from_generation"]):
            committed = manifest_module.commit_generation(
                manifest_path,
                candidate,
                dir_sync=dir_sync,
                expected_generation=progress["from_generation"],
                tx_id=tx_id,
                candidate_sha256=digest,
                held_lock=True,
            )
        else:
            raise BackupError(
                "RESTORE_GENERATION_MISMATCH",
                "on-disk generation %s is neither the cutover source nor the recorded target" % disk_generation,
            )
        document = committed["document"]
        generation = committed["generation"]
        _require_committed_candidate(document, candidate)
        if int(generation) != int(progress["to_generation"]):
            raise BackupError("RESTORE_GENERATION_MISMATCH", "cutover generation did not reach the recorded target")
        progress["phase"] = "manifest"
        progress["generation"] = generation
        _write_cutover_progress(authority_root, progress)
        manifest_bytes = Path(manifest_path).read_bytes()
        signature = resign_authority_artifact(
            mega2_root, document, generation=generation, manifest_bytes=manifest_bytes,
        )
        progress["phase"] = "signed"
        _write_cutover_progress(authority_root, progress)
        active = reset_active_current_tags(docker, project, pinned_ids)
        progress["phase"] = "tagged"
        _write_cutover_progress(authority_root, progress)
        override = write_pinned_images_override(
            authority_root, pinned_ids, project=project, document=document,
        )
        progress["phase"] = "override"
        _write_cutover_progress(authority_root, progress)
        residue = cleanup_old_generation_residue(mega2_root, generation)
        _fsync_directory(mega2_root)
        progress["phase"] = "done"
        _write_cutover_progress(authority_root, progress)
        result = _cutover_result(
            tx_id, document, bumped=committed["bumped"], rolled_forward=committed["rolled_forward"],
            signature=signature, residue=residue, active=active, override=override,
        )
        result["manifest"] = str(manifest_path)
        return result
    finally:
        if generation_lock is not None:
            generation_lock.close()
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def roll_forward_manifest_commit(manifest_path, *, dir_sync=None, tx_id=None, candidate_sha256=None):
    """Restart path: finish a matching pending commit without bumping again.

    The cutover progress file stays in place until `commit_restore_cutover`
    finishes re-sign, cleanup and both pin operations.
    """
    return _manifest_module().activate_generation(
        manifest_path, dir_sync=dir_sync, tx_id=tx_id, candidate_sha256=candidate_sha256,
    )



PRODUCTION_REBIND_MISSING = "PRODUCTION_REBIND_MISSING"


PAYLOAD_PROGRESS_NAME = ".restore-payload-progress.json"


RUN_PROGRESS_NAME = ".restore-run-progress.json"


PROMOTABLE_OWNER_NAME = ".restore-owner"


class LiveDocker:
    """Host `docker` CLI driver used when a live deployment is present."""

    def run(self, argv, *, input=None, stdin=None, env=None, timeout=600):
        binary = isinstance(input, (bytes, bytearray))
        channel = {"stdin": input} if hasattr(input, "read") else {"input": input if input is not None else stdin}
        try:
            completed = subprocess.run(
                ["docker", *[str(part) for part in argv]],
                capture_output=True,
                text=not (binary or hasattr(input, "read")),
                timeout=timeout,
                env=None if env is None else {**os.environ, **env},
                **channel,
            )
        except subprocess.TimeoutExpired as exc:
            raise BackupError("RESTORE_DOCKER_TIMEOUT", "docker %s timed out" % (argv[0] if argv else "run")) from exc
        except OSError as exc:
            raise BackupError("RESTORE_DOCKER_FAILED", "docker %s failed: %s" % (argv[0] if argv else "run", exc)) from exc
        out, err = completed.stdout, completed.stderr
        if isinstance(out, bytes):
            out, err = out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
        return completed.returncode, out, err


def _pg_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        if value and all(isinstance(item, int) and not isinstance(item, bool) for item in value):
            return "ARRAY[%s]" % ",".join(str(item) for item in value)
        return "ARRAY[%s]::text[]" % ",".join(_pg_literal(str(item)) for item in value)
    text = str(value)
    if "\x00" in text:
        raise BackupError("EXTERNAL_PG_BIND_INVALID", "a SQL parameter carries a NUL byte")
    return "'%s'" % text.replace("'", "''")


def bind_pg_params(sql, params):
    """Render `%s` placeholders as literals; the counts must agree exactly."""
    parts = str(sql).split("%s")
    values = list(params or ())
    if len(parts) - 1 != len(values):
        raise BackupError(
            "EXTERNAL_PG_BIND_INVALID",
            "SQL has %d placeholder(s) but %d parameter(s)" % (len(parts) - 1, len(values)),
        )
    out = [parts[0]]
    for value, tail in zip(values, parts[1:]):
        out.extend((_pg_literal(value), tail))
    return "".join(out)


PSQL_CONNECT_TIMEOUT = 10


PSQL_STATEMENT_TIMEOUT = 600


class LivePg:
    """`psql` driver for a live restore. Rows are typed mappings keyed by column.

    SQL travels on stdin, never argv. Each `query` or `execute` is one session;
    `connect` returns a client that keeps a single session until `close`.
    """

    def __init__(self, *, host, port, user, database="postgres", readonly=False, search_path=(), extra_env=None):
        self.extra_env = dict(extra_env or {})
        self.host = host
        self.port = str(port)
        self.user = user
        self.database = database
        self.readonly = readonly
        self.search_path = tuple(search_path)

    def _clone(self, database, **overrides):
        options = {"readonly": self.readonly, "search_path": self.search_path, "extra_env": self.extra_env}
        options.update(overrides)
        return LivePg(host=self.host, port=self.port, user=self.user, database=database, **options)

    def command(self, program="psql", *extra):
        argv = [program, "-w", "-h", str(self.host), "-p", self.port, "-U", str(self.user), "-d", str(self.database)]
        if program == "psql":
            argv.extend(["-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"])
        return argv + [str(item) for item in extra]

    def environment(self):
        env = dict(os.environ, **self.extra_env)
        env.setdefault("PGCONNECT_TIMEOUT", str(PSQL_CONNECT_TIMEOUT))
        options = [env.get("PGOPTIONS") or ""]
        if self.readonly:
            options.append("-c default_transaction_read_only=on")
        if self.search_path:
            path = ",".join(quote_pg_ident(name) for name in self.search_path)
            options.append("-c search_path=%s" % path.replace("\\", "\\\\").replace(" ", "\\ "))
        env["PGOPTIONS"] = " ".join(item for item in options if item)
        return env

    def _run(self, script):
        try:
            completed = subprocess.run(
                self.command(), input=script, capture_output=True, text=True,
                env=self.environment(), timeout=PSQL_STATEMENT_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", "psql timed out") from exc
        except OSError as exc:
            raise BackupError("RESTORE_PG_CLIENT_MISSING", "psql cannot be started: %s" % exc) from exc
        if completed.returncode != 0:
            raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", completed.stderr.strip() or "psql failed")
        return completed.stdout

    @staticmethod
    def _query_script(sql, params, marker):
        bound = bind_pg_params(sql, params).strip().rstrip(";")
        return (
            "%s \\gdesc\n\\echo %s\n"
            "SELECT COALESCE(json_agg(row_to_json(q)), '[]'::json) FROM (%s) q;\n" % (bound, marker, bound)
        )

    @staticmethod
    def _decode_rows(text, marker):
        described, found, payload = text.partition(marker + "\n")
        if not found:
            raise BackupError("EXTERNAL_PG_CATALOG_UNREADABLE", "psql returned no row document")
        oids = set()
        for line in described.splitlines():
            name, _sep, kind = line.rpartition("|")
            if kind.strip() == "oid":
                oids.add(name)
        try:
            rows = json.loads(payload)
        except ValueError as exc:
            raise BackupError("EXTERNAL_PG_CATALOG_UNREADABLE", "psql returned an invalid row document") from exc
        for row in rows:
            for name in oids:
                # PostgreSQL renders an OID as a JSON string.
                if isinstance(row.get(name), str):
                    row[name] = int(row[name])
        return rows

    def query(self, sql, params=()):
        marker = "rows-%s" % secrets.token_hex(12)
        return self._decode_rows(self._run(self._query_script(sql, params, marker)), marker)

    def execute(self, sql, params=()):
        self._run(bind_pg_params(sql, params).strip().rstrip(";") + ";\n")
        return 1

    def read(self, database, sql, params=()):
        return self._clone(database).query(sql, params)

    def connect(self, database):
        return LivePgSession(self._clone(database))

    def connect_readonly(self, database):
        return LivePgSession(self._clone(database, readonly=True))

    def control_connect(self, maintenance_db):
        rows = self._clone(maintenance_db).query("SELECT current_database() AS datname", ())
        return rows == [{"datname": maintenance_db}]


class LivePgSession:
    """One persistent `psql` session, so BEGIN and TEMP objects survive between calls."""

    def __init__(self, target):
        self.database = target.database
        self._errors = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(
                target.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._errors,
                text=True, env=target.environment(),
            )
        except OSError as exc:
            self._errors.close()
            raise BackupError("RESTORE_PG_CLIENT_MISSING", "psql cannot be started: %s" % exc) from exc
        try:
            rows = self.query("SELECT current_database() AS datname", ())
            if rows != [{"datname": target.database}]:
                raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", "psql session reached %r" % (rows,))
        except BaseException:
            self.close()
            raise

    def _exchange(self, script):
        end = "end-%s" % secrets.token_hex(12)
        timer = threading.Timer(PSQL_STATEMENT_TIMEOUT, self._process.kill)
        timer.daemon = True
        timer.start()
        lines = []
        try:
            self._process.stdin.write("%s\\echo %s\n" % (script, end))
            self._process.stdin.flush()
            for line in self._process.stdout:
                if line == end + "\n":
                    return "".join(lines)
                lines.append(line)
        except (OSError, ValueError):
            pass
        finally:
            timer.cancel()
        self._errors.seek(0)
        detail = self._errors.read().decode("utf-8", "replace").strip()
        raise BackupError("EXTERNAL_PG_CONTROL_UNREACHABLE", detail or "psql session ended")

    def query(self, sql, params=()):
        marker = "rows-%s" % secrets.token_hex(12)
        return LivePg._decode_rows(self._exchange(LivePg._query_script(sql, params, marker)), marker)

    def execute(self, sql, params=()):
        self._exchange(bind_pg_params(sql, params).strip().rstrip(";") + ";\n")
        return 1

    def close(self):
        process = self._process
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            process.wait(timeout=PSQL_CONNECT_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        process.stdout.close()
        self._errors.close()


DATABASE_SWAP_NAME = ".restore-database-swap.json"


DATABASE_SHAPE_SQL = (
    "SELECT d.datname, d.oid::bigint AS oid, pg_get_userbyid(d.datdba) AS owner, "
    "pg_encoding_to_char(d.encoding) AS encoding, t.spcname AS tablespace, to_jsonb(d) AS record, "
    "(pg_get_userbyid(d.datdba) = current_user OR r.rolsuper) AS owned, "
    "(r.rolcreatedb OR r.rolsuper) AS createdb "
    "FROM pg_database d JOIN pg_tablespace t ON t.oid = d.dattablespace "
    "JOIN pg_roles r ON r.rolname = current_user WHERE d.datname = %s"
)


DATABASE_PRIVILEGES_SQL = (
    "SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee, "
    "a.privilege_type AS privilege, a.is_grantable AS grantable FROM pg_database d, "
    "LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a "
    "WHERE d.oid = %s AND a.grantee <> d.datdba AND a.privilege_type <> 'CONNECT' ORDER BY 1, 2"
)


DATABASE_SETTINGS_SQL = (
    "SELECT CASE WHEN s.setrole = 0 THEN 'ALL' ELSE pg_get_userbyid(s.setrole) END AS role, "
    "s.setconfig AS settings, s.setdatabase::bigint AS setdatabase "
    "FROM pg_db_role_setting s WHERE s.setdatabase = %s ORDER BY 1"
)


_PG_URL_ENVIRONMENT = {"sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT", "connect_timeout": "PGCONNECT_TIMEOUT"}


def live_pg_from_url(url):
    """A `psql` driver for one postgres URL; the password travels in the environment."""
    host, port = _dsn_endpoint(url)
    parts = urllib.parse.urlsplit(str(url))
    env = {}
    if parts.password is not None:
        env["PGPASSWORD"] = urllib.parse.unquote(parts.password)
    for name, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
        if name not in _PG_URL_ENVIRONMENT:
            raise BackupError("TRIAL_TARGET_NOT_ISOLATED", "unsupported database URL option %s" % name)
        env[_PG_URL_ENVIRONMENT[name]] = value
    if not parts.username:
        raise BackupError("MISSING_VALUE", "the database URL names no user")
    return LivePg(
        host=host, port=port, user=urllib.parse.unquote(parts.username),
        database=urllib.parse.unquote(parts.path.lstrip("/")) or "postgres", extra_env=env,
    )


def run_dump_loader(target, database, dump, custom, *, code):
    """Load one dump file through `target` in a single transaction."""
    if custom:
        argv = target.command("pg_restore", "--exit-on-error", "--single-transaction", dump)
    else:
        argv = target.command("psql", "--single-transaction", "-o", os.devnull, "-f", dump)
    try:
        loaded = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=target.environment())
    except OSError as exc:
        raise BackupError("RESTORE_PG_CLIENT_MISSING", "cannot load the dump: %s" % exc) from exc
    if loaded.returncode != 0:
        raise BackupError(code, "loading %s failed: %s" % (database, loaded.stderr.strip()[-2000:]))


class RestoreDatabaseLoader:
    """Load the archived dumps so that a failed restore can put the old databases back.

    Each managed database is renamed aside and recreated empty before its dump
    is loaded. The original keeps its OID and contents until the restore has
    committed: `revert` drops the replacement and renames the original back,
    `commit` drops the originals. The journal is written before each rename, so
    either step can be repeated after a crash.
    """

    def __init__(self, pg, authority_root, tx_id, archive_path, databases):
        self.pg = pg
        self.authority_root = Path(authority_root)
        self.tx_id = tx_id
        self.archive_path = Path(archive_path)
        self.databases = list(databases)
        self.journal_path = self.authority_root / DATABASE_SWAP_NAME

    def _journal(self):
        document = _read_json_file(self.journal_path)
        if document is not None and document.get("tx_id") != self.tx_id:
            raise BackupError("RESTORE_DATABASE_JOURNAL", "the database swap journal belongs to another transaction")
        return document

    def _aside(self, database):
        digest = hashlib.sha256(("%s\0%s" % (self.tx_id, database)).encode("utf-8")).hexdigest()[:16]
        return "restore_aside_%s" % digest

    def _shape(self, database):
        rows = self.pg.query(DATABASE_SHAPE_SQL, (database,))
        return rows[0] if rows else None

    def _create_sql(self, database, shape):
        record = shape["record"]
        provider = record.get("datlocprovider") or "c"
        parts = [
            "CREATE DATABASE %s OWNER %s TEMPLATE template0" % (quote_pg_ident(database), quote_pg_ident(shape["owner"])),
            "ENCODING %s" % _pg_literal(shape["encoding"]),
            "LC_COLLATE %s" % _pg_literal(record["datcollate"]),
            "LC_CTYPE %s" % _pg_literal(record["datctype"]),
        ]
        locale = record.get("datlocale") or record.get("daticulocale")
        if provider == "i":
            parts.append("LOCALE_PROVIDER icu ICU_LOCALE %s" % _pg_literal(locale))
            if record.get("daticurules"):
                parts.append("ICU_RULES %s" % _pg_literal(record["daticurules"]))
        elif provider == "b":
            parts.append("LOCALE_PROVIDER builtin BUILTIN_LOCALE %s" % _pg_literal(locale))
        if shape["tablespace"] != "pg_default":
            # Naming the default would need an explicit CREATE privilege on it.
            parts.append("TABLESPACE %s" % quote_pg_ident(shape["tablespace"]))
        parts.append("CONNECTION LIMIT %d" % int(record.get("datconnlimit", -1)))
        return " ".join(parts)

    def preflight(self):
        """Read-only proof that every managed database can be swapped and loaded."""
        members = {item["name"]: item for item in archive_preflight(self.archive_path).get("members") or ()}
        missing = [name for name in self.databases if managed_export_name(name) not in members]
        if missing:
            raise BackupError("RESTORE_DUMP_MISSING", "the archive has no dump for %s" % ",".join(missing))
        journal = self._journal()
        custom = False
        with tarfile.open(self.archive_path, "r:gz") as archive:
            for database in self.databases:
                with archive.extractfile(managed_export_name(database)) as handle:
                    custom = custom or handle.read(5) == b"PGDMP"
        for program in ["psql"] + (["pg_restore"] if custom else []):
            if shutil.which(program) is None:
                raise BackupError("RESTORE_PG_CLIENT_MISSING", "%s is required to load the archived dumps" % program)
        for database in self.databases:
            shape = self._shape(database)
            if shape is None:
                if journal is None:
                    raise BackupError("EXTERNAL_PG_DATABASE_MISSING", "managed database %s is not visible" % database)
                continue
            if shape["owned"] is not True or shape["createdb"] is not True:
                raise BackupError(
                    "EXTERNAL_PG_CREATEDB_REQUIRED",
                    "loading %s needs its owner with CREATEDB, or a superuser" % database,
                )
        return True

    def load(self):
        """Swap in and load every managed database; returns the live oracle evidence."""
        if self._journal() is not None:
            self.revert()
        journal = {"tx_id": self.tx_id, "databases": {}}
        work = reserve_exclusive_dir(self.authority_root / (".restore-dumps-%s" % self.tx_id))
        try:
            for database in self.databases:
                shape = self._shape(database)
                if shape is None:
                    raise BackupError("EXTERNAL_PG_DATABASE_MISSING", "managed database %s is not visible" % database)
                aside = self._aside(database)
                journal["databases"][database] = {"aside": aside, "oid": shape["oid"]}
                _write_json_file(self.journal_path, journal)
                self.pg.execute("ALTER DATABASE %s RENAME TO %s" % (quote_pg_ident(database), quote_pg_ident(aside)), ())
                self.pg.execute(self._create_sql(database, shape), ())
                self.pg.execute("REVOKE ALL ON DATABASE %s FROM PUBLIC" % quote_pg_ident(database), ())
                self._load_dump(database, work)
                self._copy_database_state(database, shape["oid"])
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return self.oracle()

    def _load_dump(self, database, work):
        name = managed_export_name(database)
        recorded = {item["name"]: item for item in archive_preflight(self.archive_path)["members"]}[name]
        dump = Path(work) / "dump"
        if extract_archive_member(self.archive_path, name, dump) != recorded["sha256"]:
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "the dump of %s changed after admission" % database)
        with open(dump, "rb") as handle:
            custom = handle.read(5) == b"PGDMP"
        try:
            run_dump_loader(self.pg._clone(database), database, dump, custom, code="RESTORE_DUMP_LOAD_FAILED")
        finally:
            dump.unlink()

    def _copy_database_state(self, database, source_oid):
        for row in self.pg.query(DATABASE_PRIVILEGES_SQL, (source_oid,)):
            grantee = row["grantee"] if row["grantee"] == "PUBLIC" else quote_pg_ident(row["grantee"])
            self.pg.execute("GRANT %s ON DATABASE %s TO %s%s" % (
                row["privilege"], quote_pg_ident(database), grantee,
                " WITH GRANT OPTION" if row["grantable"] else "",
            ), ())
        rows = self.pg.query(DATABASE_SETTINGS_SQL, (source_oid,))
        _restore_settings(self.pg, database, rows, [row["role"] for row in rows])

    def oracle(self):
        """Live OIDs of every loaded database that carries a physical binding."""
        evidence = {}
        for database in self.databases:
            schemas = binding_schemas(self.pg, database)
            if not schemas:
                continue
            oids = {}
            for schema in schemas:
                rows = self.pg.read(database, "SELECT oid::bigint AS oid FROM pg_namespace WHERE nspname = %s", (schema,))
                oids[schema] = rows[0]["oid"]
            evidence[database] = {
                "database_oid": self._shape(database)["oid"],
                "schema_oid": oids[schemas[0]],
                "metadata_schema_oid": oids[schemas[-1]],
                "family_required": len(schemas) > 1,
            }
        return evidence

    def revert(self):
        """Put every renamed original back. Idempotent; False when nothing was swapped."""
        journal = self._journal()
        if journal is None:
            return False
        for database, entry in sorted((journal.get("databases") or {}).items()):
            original = self._shape(entry["aside"])
            if original is None:
                current = self._shape(database)
                if current is None or current["oid"] != entry["oid"]:
                    raise BackupError("RESTORE_DATABASE_REVERT_FAILED", "the original of %s is missing" % database)
                continue
            if original["oid"] != entry["oid"]:
                raise BackupError("RESTORE_DATABASE_REVERT_FAILED", "%s is not the recorded original" % entry["aside"])
            self.pg.execute("DROP DATABASE IF EXISTS %s WITH (FORCE)" % quote_pg_ident(database), ())
            self.pg.execute(
                "ALTER DATABASE %s RENAME TO %s" % (quote_pg_ident(entry["aside"]), quote_pg_ident(database)), ()
            )
        self.journal_path.unlink()
        return True

    def commit(self):
        """Drop the originals after the restored generation has committed."""
        journal = self._journal()
        if journal is None:
            return False
        for database, entry in sorted((journal.get("databases") or {}).items()):
            original = self._shape(entry["aside"])
            if original is None:
                continue
            if original["oid"] != entry["oid"] or self._shape(database) is None:
                raise BackupError("RESTORE_DATABASE_JOURNAL", "refusing to drop %s" % entry["aside"])
            self.pg.execute("DROP DATABASE %s" % quote_pg_ident(entry["aside"]), ())
        self.journal_path.unlink()
        return True


def binding_schemas(pg, database):
    """`[core_schema, metadata_schema]` of a bound database, `[]` when unbound."""
    rows = pg.read(database, PG_RELATION_SCHEMA_SQL, ("mst2_metadata_namespace",))
    if not rows:
        return []
    if len(rows) != 1:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "%s has more than one mst2_metadata_namespace" % database)
    core = rows[0]["schema_name"]
    named = pg.read(database, "SELECT metadata_schema FROM %s.mst2_metadata_namespace" % quote_pg_ident(core), ())
    metadata = named[0].get("metadata_schema") if named else None
    return [core] + ([metadata] if metadata and metadata != core else [])


def _split_env_list(name, default=""):
    return [item.strip() for item in (os.environ.get(name) or default).split(",") if item.strip()]


def _require_restore_env(names):
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise BackupError("RESTORE_DRIVERS_REQUIRED", "live restore needs %s" % ", ".join(missing))


def default_restore_drivers(archive=None, *, target_server_address=None):
    """Live restore drivers, built and checked before anything is changed.

    Returns `None` when no deployment manifest is present, so the entry refuses
    with `RESTORE_DRIVERS_REQUIRED`. `MEGA2_PG_HOST`, `MEGA2_PG_PORT`,
    `MEGA2_PG_USER` and `MEGA2_RESTORE_UNRELATED_DB` are required. A physically
    bound archive also needs `MEGA2_PRODUCTION_ADDRESS`,
    `MEGA2_PRODUCTION_PORT`, `MEGA2_CLONE_ADDRESS`, `MEGA2_CLONE_PORT` and
    `MEGA2_RESTORE_DATABASE_URL`. A retry reuses the persisted fence, because
    the live CONNECT state is already revoked by then.
    """
    root = os.environ.get("MEGA2_AUTHORITY_ROOT") or os.environ.get("MEGA2_DEPLOY_DIR")
    if not root:
        return None
    authority_root = Path(root).expanduser().absolute()
    manifest_path = authority_root / "deployment-manifest.json"
    if not manifest_path.is_file():
        return None
    _require_restore_env(("MEGA2_PG_HOST", "MEGA2_PG_PORT", "MEGA2_PG_USER", "MEGA2_RESTORE_UNRELATED_DB"))
    identity = None if archive is None else read_archive_identity(archive)
    bound = bool(identity and identity["has_mst2_physical_identity_binding"])
    if bound:
        _require_restore_env((
            "MEGA2_PRODUCTION_ADDRESS", "MEGA2_PRODUCTION_PORT", "MEGA2_CLONE_ADDRESS", "MEGA2_CLONE_PORT",
            "MEGA2_RESTORE_DATABASE_URL",
        ))
    maintenance_db = os.environ.get("MEGA2_PG_MAINTENANCE") or "postgres"
    document = _manifest_module().load_manifest(manifest_path)
    docker = LiveDocker()
    pg = LivePg(
        host=os.environ["MEGA2_PG_HOST"], port=os.environ["MEGA2_PG_PORT"], user=os.environ["MEGA2_PG_USER"],
        database=maintenance_db,
    )
    project = (document or {}).get("project") or "mega2"
    managed_dbs = _split_env_list("MEGA2_RESTORE_DATABASES") or sorted((identity or {}).get("databases") or ["project"])
    managed_roles = _split_env_list("MEGA2_RESTORE_ROLES")
    if not managed_roles:
        raise BackupError("RESTORE_DRIVERS_REQUIRED", "live restore needs MEGA2_RESTORE_ROLES")
    if os.path.lexists(restore_fence_state_path(authority_root)):
        fence = read_restore_fence_state(authority_root)
    else:
        fence = _live_restore_fence(docker, pg, project, managed_dbs, managed_roles, maintenance_db)
    names = fence.get("compose_services") or {}
    if "postgres" in names.values():
        raise BackupError(
            "RESTORE_DRIVERS_REQUIRED",
            "the live restore drivers support an external PostgreSQL only; %s runs its own" % project,
        )
    image_ids = {names.get(name, name): fence["services"][name]["image_id"] for name in _present_services(fence)}
    core_database = os.environ.get("MEGA2_RESTORE_OUTBOX_DB") or (
        "mega2" if "mega2" in managed_dbs else managed_dbs[0]
    )
    drivers = {
        "manifest_path": str(manifest_path),
        "authority_root": str(authority_root),
        "tx_id": fence["tx_id"],
        "docker": docker,
        "pg": pg,
        "fence_state": fence,
        "managed_dbs": managed_dbs,
        "managed_roles": managed_roles,
        "maintenance_db": maintenance_db,
        "unrelated_db": os.environ["MEGA2_RESTORE_UNRELATED_DB"],
        "mega2_root": os.environ.get("MEGA2_RESTORE_MEGA2_ROOT") or str(authority_root / "var-lib-mega2"),
        "image_ids": image_ids,
        "manifest_document": document,
        "existing_data": True,
        "project": project,
        "runner": docker,
        # The plan's "project" is the probed Git repository, whose default is
        # right here; it is not the Compose project name.
        "plan": {},
        "transport": CloneExecTransport(),
        # Resolved only when a clone is about to run: a roll-forward needs none.
        "clone_images": lambda: resolve_clone_images(docker, pg, image_ids),
        "pg_factory": lambda database: pg._clone(database, search_path=binding_schemas(pg, database)),
        "outbox_database": core_database,
    }
    recorded_identity = authority_root / PG_IDENTITY_FILE
    if recorded_identity.is_file():
        drivers["source_identity"] = read_pg_physical_identity(recorded_identity)
    if archive is not None:
        drivers["database_loader"] = RestoreDatabaseLoader(pg, authority_root, fence["tx_id"], archive, managed_dbs)
    if bound:
        clone_address = target_server_address or os.environ["MEGA2_CLONE_ADDRESS"]
        clone_port = int(os.environ["MEGA2_CLONE_PORT"])
        production_port = int(os.environ["MEGA2_PRODUCTION_PORT"])
        # `restore_entry` closes it once the restore has ended.
        channel = tempfile.TemporaryFile()
        channel.write(os.environ["MEGA2_RESTORE_DATABASE_URL"].encode("utf-8"))
        channel.seek(0)
        drivers.update({
            "production_server_address": os.environ["MEGA2_PRODUCTION_ADDRESS"],
            "production_server_port": production_port,
            "target_server_address": clone_address,
            "target_server_port": clone_port,
            # The open file keeps the descriptor alive for the whole restore.
            "target": {"database_url_fd": channel.fileno(), "database_url_channel": channel},
        })

        def start_target():
            # Each start is a new mega2 process that validates the rebound
            # identity on the target without writing to it.
            return restore_identity_rebind(
                docker, identity, drivers["target"], target_server_address=clone_address,
                target_server_port=clone_port, image=_restore_image(image_ids), mode="verify-only",
            )

        drivers["start_target"] = start_target
    return drivers


def _live_restore_fence(docker, pg, project, managed_dbs, managed_roles, maintenance_db):
    rc, out, err = docker.run([
        "ps", "-a", "--filter", "label=com.docker.compose.project=%s" % project, "--format", "{{.Names}}",
    ])
    if rc != 0:
        raise BackupError("RESTORE_DRIVERS_REQUIRED", "cannot list live restore containers: %s" % (err or out).strip())
    containers = [_inspect_restore_container(docker, line.strip()) for line in out.splitlines() if line.strip()]
    if not containers:
        raise BackupError("RESTORE_DRIVERS_REQUIRED", "live restore found no compose containers")
    lock_state = capture_lock_preimage(
        pg, managed_dbs, managed_dbs, managed_roles=managed_roles, maintenance_db=maintenance_db,
    )
    return restore_fence_document(
        os.environ.get("MEGA2_RESTORE_TX") or ("tx-live-%s" % secrets.token_hex(8)),
        containers,
        lock_state,
        expected_services=[compose_service_name(item) for item in containers],
        docker=docker,
    )


def _payload_progress_path(authority_root):
    return Path(authority_root) / PAYLOAD_PROGRESS_NAME


def _run_progress_path(authority_root):
    return Path(authority_root) / RUN_PROGRESS_NAME


def _read_json_file(path):
    path = Path(path)
    if not path.is_file() or path.is_symlink():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BackupError("CUTOVER_PROGRESS_CORRUPT", "restore progress is unreadable: %s" % exc)
    if not isinstance(document, dict):
        raise BackupError("CUTOVER_PROGRESS_CORRUPT", "restore progress must be an object")
    return document


def _write_json_file(path, document):
    write_private_file(path, json.dumps(document, sort_keys=True, indent=2) + "\n")


def _payload_backup_path(authority_root, tx_id):
    return Path(authority_root) / (".restore-previous-var-lib-mega2-%s" % tx_id)


def _canonical_payload_path(path):
    """Resolve parent aliases without dereferencing the entry we rename."""
    p = Path(os.path.expanduser(str(path))).absolute()
    if not p.name:
        return os.path.realpath(str(p))
    return os.path.join(os.path.realpath(str(p.parent)), p.name)


def _payload_binding_error():
    return BackupError(
        "RESTORE_PAYLOAD_ROLLBACK_FAILED",
        "payload destination or backup does not match the bound restore transaction",
    )


def _read_bound_progress(path):
    try:
        progress = _read_json_file(path)
    except (BackupError, OSError, ValueError, RecursionError) as exc:
        raise _payload_binding_error() from exc
    if progress is None and os.path.lexists(path):
        raise _payload_binding_error()
    return progress


def _validate_bound_payload_paths(authority_root, mega2_root, tx_id, *, prior_fence=None,
                                  run_progress=None, payload_progress=None, require_payload_binding=False):
    backup = _payload_backup_path(authority_root, tx_id)
    expected_target = _canonical_payload_path(mega2_root)
    expected_backup = _canonical_payload_path(backup)

    def check(value, expected):
        if not isinstance(value, str) or not value or "\x00" in value:
            raise _payload_binding_error()
        try:
            actual = _canonical_payload_path(value)
        except (OSError, ValueError) as exc:
            raise _payload_binding_error() from exc
        if actual != expected:
            raise _payload_binding_error()

    def check_record(record):
        # Older fences and run journals may predate these fields.
        if "mega2_root" in record:
            check(record["mega2_root"], expected_target)
        if "payload_backup" in record:
            check(record["payload_backup"], expected_backup)

    if isinstance(prior_fence, dict):
        check_record(prior_fence)
    if isinstance(run_progress, dict) and run_progress.get("tx_id") == tx_id:
        check_record(run_progress)
    if (require_payload_binding or backup.exists() or backup.is_symlink()
            or os.path.lexists(_payload_progress_path(authority_root))):
        if not isinstance(payload_progress, dict) or payload_progress.get("tx_id") != tx_id:
            raise _payload_binding_error()
        check(payload_progress.get("target"), expected_target)
        check(payload_progress.get("backup"), expected_backup)


def _disk_generation(manifest_path):
    document = _manifest_module().load_manifest(manifest_path)
    return int(_manifest_module().current_generation(document))


def cleanup_fence_residue(docker, authority_root, fence_state, tx_id):
    """Idempotently remove one transaction's fence, never a newer fence."""
    lock_path = Path(authority_root) / CUTOVER_LOCK_NAME
    lock = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    try:
        stored = load_persisted_restore_fence(authority_root, tx_id, fence_state)
        removed = {
            "rollback_tags": [],
            "rollback_compose": False,
            "fence_state": False,
            "rollback_recovery": False,
        }
        for service, tag in sorted((stored.get("rollback_tags") or {}).items()):
            rc, out, err = docker.run(["image", "rm", tag])
            if rc != 0:
                detail = (err or out or "").strip()
                if not re.search(r"no such image|image[^\n]*not found", detail, re.IGNORECASE):
                    raise BackupError("ROLLBACK_TAG_CLEANUP_FAILED", "cannot drop rollback tag %s: %s" % (tag, detail))
                continue
            removed["rollback_tags"].append(tag)
        compose = rollback_compose_path(authority_root, tx_id)
        if compose.exists():
            compose.unlink()
            removed["rollback_compose"] = True
        recovery = Path(authority_root) / ("%s%s.yml" % (ROLLBACK_RECOVERY_PREFIX, tx_id))
        if recovery.exists():
            recovery.unlink()
            removed["rollback_recovery"] = True
        _fsync_directory(authority_root)
        current = read_restore_fence_state(authority_root)
        if current.get("tx_id") != tx_id:
            raise BackupError("RESTORE_FENCE_TX_MISMATCH", "refusing to clean another transaction's fence")
        fence = restore_fence_state_path(authority_root)
        if fence.exists():
            fence.unlink()
            removed["fence_state"] = True
        _fsync_directory(authority_root)
        return removed
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def count_fence_residue(docker, authority_root, tx_id, rollback_tags=()):
    """Leftovers after a cutover: fence record, rollback file, recovery file, tags."""
    residue = {
        "fence_state": int(restore_fence_state_path(authority_root).exists()),
        "rollback_compose": int(rollback_compose_path(authority_root, tx_id).exists()),
        "rollback_recovery": int(
            (Path(authority_root) / ("%s%s.yml" % (ROLLBACK_RECOVERY_PREFIX, tx_id))).exists()
        ),
        "rollback_tag": 0,
    }
    for tag in rollback_tags:
        rc, out, err = docker.run(["image", "inspect", tag])
        if rc == 0:
            residue["rollback_tag"] += 1
    return residue


def final_production_rebind(
    runner,
    identity_document,
    target,
    *,
    target_server_address,
    target_server_port=None,
    image=None,
):
    """The last rebind before production `mega2` starts on its official address."""
    return restore_identity_rebind(
        runner,
        identity_document,
        target,
        target_server_address=target_server_address,
        target_server_port=target_server_port,
        image=image,
        phase=PRODUCTION_REBIND_PHASE,
    )


def assert_final_production_rebind(identity_document, final_result, *, target_server_address=None, target_server_port=None):
    """Require official-address production evidence for every bound restore."""
    if not (identity_document or {}).get("has_mst2_physical_identity_binding"):
        return True
    if not isinstance(final_result, dict) or final_result.get("phase") != PRODUCTION_REBIND_PHASE or not final_result.get("rebound"):
        raise BackupError(PRODUCTION_REBIND_MISSING, "production mega2 would start without the final official-address rebind")
    if target_server_address is not None and final_result.get("target_server_address") != target_server_address:
        raise BackupError(PRODUCTION_REBIND_MISSING, "production rebind used the wrong server address")
    if target_server_port is not None and int(final_result.get("target_server_port") or 0) != int(target_server_port):
        raise BackupError(PRODUCTION_REBIND_MISSING, "production rebind used the wrong server port")
    return True


def _verify_production_oracles(pg, identity, expected_oracle, *, server_address, server_port, pg_factory=None):
    databases = bound_databases(identity)
    reports = {}
    for name in databases:
        expected = _expected_oracle_for(expected_oracle, name, databases)
        expected["server_address"] = server_address
        expected["server_port"] = int(server_port)
        client = _database_client(pg, pg_factory, name)
        reports[name] = verify_identity_rebind_persisted(client, name, expected=expected)
    return reports


def _promote_verified_payload(authority_root, mega2_root, tx_id, *, source_generation=None):
    source = promotable_root(authority_root) / "var-lib-mega2"
    target = Path(mega2_root)
    if not source.is_dir() or source.is_symlink():
        raise BackupError("RESTORE_PAYLOAD_MISSING", "verified promotable payload is missing")
    backup = _payload_backup_path(authority_root, tx_id)
    if backup.exists() or backup.is_symlink():
        raise BackupError("RESTORE_PAYLOAD_CONFLICT", "previous payload backup already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    had_live_payload = target.exists() or target.is_symlink()
    progress = {
        "tx_id": tx_id,
        "phase": "promoting",
        "source_generation": source_generation,
        "target": _canonical_payload_path(target),
        "backup": _canonical_payload_path(backup),
        "had_live_payload": had_live_payload,
    }
    _write_json_file(_payload_progress_path(authority_root), progress)
    _fsync_directory(authority_root)
    if target.exists() or target.is_symlink():
        os.replace(target, backup)
        _fsync_directory(target.parent)
        _fsync_directory(authority_root)
        progress["phase"] = "promoting_backup"
        _write_json_file(_payload_progress_path(authority_root), progress)
    os.replace(source, target)
    _fsync_directory(target.parent)
    _fsync_directory(authority_root)
    progress["phase"] = "promoted"
    _write_json_file(_payload_progress_path(authority_root), progress)
    return {"target": target, "backup": backup}


def _restore_payload_backup(authority_root, mega2_root, tx_id):
    backup = _payload_backup_path(authority_root, tx_id)
    target = Path(mega2_root)
    progress = _read_bound_progress(_payload_progress_path(authority_root))
    _validate_bound_payload_paths(
        authority_root, mega2_root, tx_id, payload_progress=progress, require_payload_binding=True,
    )
    if backup.exists():
        if target.exists() or target.is_symlink():
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
        os.replace(backup, target)
        _fsync_directory(target.parent)
        _fsync_directory(authority_root)
        progress["phase"] = "rolled_back"
        _write_json_file(_payload_progress_path(authority_root), progress)
        return True
    if progress.get("tx_id") == tx_id and progress.get("had_live_payload") is False:
        if target.exists() or target.is_symlink():
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
            _fsync_directory(target.parent)
            _fsync_directory(authority_root)
        progress["phase"] = "rolled_back"
        _write_json_file(_payload_progress_path(authority_root), progress)
        return True
    return False


def _restore_must_roll_forward(authority_root, manifest_path, tx_id):
    progress = _read_cutover_progress(authority_root)
    payload = _read_json_file(_payload_progress_path(authority_root))
    run = _read_json_file(_run_progress_path(authority_root))
    disk = _disk_generation(manifest_path)
    if progress and progress.get("tx_id") == tx_id:
        if progress.get("phase") in ("manifest", "signed", "tagged", "override", "done"):
            return True
        if disk == int(progress.get("to_generation") or -1):
            return True
        if _manifest_module().pending_sync(manifest_path):
            return True
    if payload and payload.get("tx_id") == tx_id and payload.get("phase") in ("promoted", "promoting", "promoting_backup"):
        source = payload.get("source_generation")
        if source is not None and disk != int(source):
            return True
    if run and run.get("tx_id") == tx_id:
        source = run.get("source_generation")
        if source is not None and disk == int(source) + 1:
            return True
    return False


def _reconcile_restore_retry(authority_root, manifest_path, mega2_root, tx_id, *, dir_sync=None):
    """Repair interrupted promotion or generation+1 before admission or rollback."""
    prior_fence = (read_restore_fence_state(authority_root)
                   if os.path.lexists(restore_fence_state_path(authority_root)) else None)
    backup = _payload_backup_path(authority_root, tx_id)
    payload_path = _payload_progress_path(authority_root)
    payload = _read_bound_progress(payload_path)
    _validate_bound_payload_paths(
        authority_root, mega2_root, tx_id, prior_fence=prior_fence,
        run_progress=_read_bound_progress(_run_progress_path(authority_root)), payload_progress=payload,
        require_payload_binding=bool(backup.exists() or backup.is_symlink() or os.path.lexists(payload_path)),
    )
    if _manifest_module().pending_sync(manifest_path):
        progress = _read_cutover_progress(authority_root)
        if progress and progress.get("tx_id") == tx_id:
            roll_forward_manifest_commit(manifest_path, dir_sync=dir_sync, tx_id=tx_id)
    if _restore_must_roll_forward(authority_root, manifest_path, tx_id):
        return "roll_forward"
    if (backup.exists() or backup.is_symlink()
            or (payload and payload.get("tx_id") == tx_id
                and payload.get("phase") in ("promoting", "promoting_backup", "promoted"))):
        source = None if not payload else payload.get("source_generation")
        disk = _disk_generation(manifest_path)
        failure = BackupError(
            "RESTORE_PAYLOAD_ROLLBACK_FAILED",
            "retry refused before database revert because payload rollback is unproven",
        )
        if source is not None and disk != int(source):
            raise failure
        try:
            restored = bool(_restore_payload_backup(authority_root, mega2_root, tx_id))
        except Exception as rollback_exc:
            raise failure from rollback_exc
        if not restored:
            raise failure
        return "rolled_back"
    return "clean"


def _promotable_owner(authority_root):
    owner = promotable_root(authority_root) / PROMOTABLE_OWNER_NAME
    if owner.is_file() and not owner.is_symlink():
        return owner.read_text(encoding="utf-8").strip()
    return None


def _quarantine_same_tx_promotable(authority_root, tx_id):
    root = promotable_root(authority_root)
    if not _promotable_has_residue(root):
        return None
    owner = _promotable_owner(authority_root)
    fence_tx = None
    if restore_fence_state_path(authority_root).exists():
        fence_tx = read_restore_fence_state(authority_root).get("tx_id")
    if owner not in (None, tx_id) and fence_tx not in (None, tx_id):
        raise BackupError("STAGING_RESIDUE", "promotable already holds another transaction's staging attempt")
    if owner == tx_id or fence_tx == tx_id:
        return quarantine_failed_promotable(authority_root, tx_id)
    raise BackupError("STAGING_RESIDUE", "promotable already holds a previous staging attempt")


def _cleanup_owned_promotable(authority_root, tx_id):
    lock_path = Path(authority_root) / CUTOVER_LOCK_NAME
    lock = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    try:
        if restore_fence_state_path(authority_root).exists():
            stored = read_restore_fence_state(authority_root)
            if stored.get("tx_id") != tx_id:
                raise BackupError("RESTORE_FENCE_TX_MISMATCH", "refusing to clean another transaction's promotable tree")
        owner = _promotable_owner(authority_root)
        root = promotable_root(authority_root)
        if root.exists():
            if owner not in (None, tx_id):
                raise BackupError("STAGING_RESIDUE", "promotable belongs to another transaction")
            shutil.rmtree(root)
            _fsync_directory(authority_root)
        return True
    finally:
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        lock.close()


def _find_production_compose(authority_root, compose_file=None):
    if compose_file:
        path = Path(compose_file)
        if path.is_file():
            return path
    for name in ("deploy-local.compose.yml", "docker-compose.yml", "compose.yml"):
        path = Path(authority_root) / name
        if path.is_file() and not path.is_symlink():
            return path
    return None


def _recreate_production_from_pinned(docker, authority_root, fence_state, image_ids, *, project="mega2", compose_file=None):
    override = Path(authority_root) / PINNED_OVERRIDE_NAME
    if not override.is_file():
        raise BackupError("PINNED_OVERRIDE_MISSING", "production recreate requires pinned-images-override.yml")
    compose = _find_production_compose(authority_root, compose_file)
    mapping = _cutover_service_map(fence_state)
    recreated = []
    for name in _present_services(fence_state):
        service = mapping[name]
        recorded = (image_ids or {}).get(service)
        if not recorded:
            raise BackupError("SHARED_LATEST_MUTATION", "production recreate requires a fixed image id for %s" % service)
        argv = ["compose"]
        if compose is not None:
            argv.extend(["-f", str(compose)])
        argv.extend(["-f", str(override), "-p", project, "up", "--no-start", "--force-recreate", "--pull", "never", service])
        rc, out, err = docker.run(argv)
        if rc != 0:
            raise BackupError("PRODUCTION_RECREATE_FAILED", "compose recreate failed for %s: %s" % (name, (err or out or "").strip()))
        verify_container_image(docker, name, recorded)
        recreated.append(name)
    return recreated


def _restore_production_restart_policies(docker, fence_state):
    present = list(_present_services(fence_state))
    limits = dict(fence_state.get("restart_retry_limits") or {})
    policies = {}
    retries = {}
    for name in present:
        policy = fence_state["services"][name]["restart_policy"] or "no"
        retry = limits.get(name)
        rc, out, err = docker.run(["update", "--restart=%s" % _restart_update_arg(policy, retry), name])
        if rc != 0:
            raise BackupError(
                "ROLLBACK_RESTART_POLICY_FAILED",
                "restart policy restore failed for %s: %s" % (name, (err or "").strip()),
            )
        policies[name] = policy
        retries[name] = retry
    return {"restart_policies": policies, "max_retry_counts": retries}


def _start_production_services(docker, fence_state, image_ids=None):
    started = []
    mapping = dict(fence_state.get("compose_services") or {})
    for name in _present_services(fence_state):
        snapshot = fence_state["services"][name]
        if not snapshot.get("was_running"):
            continue
        rc, out, err = docker.run(["start", name])
        if rc != 0:
            raise BackupError("PRODUCTION_START_FAILED", "cannot start %s: %s" % (name, (err or "").strip()))
        raw = _inspect_restore_container(docker, name)
        current = service_snapshot(raw, docker=docker)
        if not current.get("was_running"):
            raise BackupError("PRODUCTION_START_FAILED", "%s is not running after start" % name)
        if current.get("restart_policy") != (snapshot.get("restart_policy") or "no"):
            raise BackupError("PRODUCTION_START_FAILED", "%s restart policy was not restored" % name)
        service = mapping.get(name) or name
        wanted = (image_ids or {}).get(service)
        if wanted and current.get("image_id") != wanted:
            raise BackupError("PRODUCTION_START_FAILED", "%s is not running the restored image" % name)
        started.append(name)
    return started


def _restore_image(image_ids):
    images = dict(image_ids or {})
    return images.get("mega2") or next(iter(images.values()), None)


def _rebind_official_before_recovery(
    runner, pg, identity, target, *, production_server_address, production_server_port, image, expected_oracle,
    pg_factory=None,
):
    final = final_production_rebind(
        runner,
        identity,
        target,
        target_server_address=production_server_address,
        target_server_port=production_server_port,
        image=image,
    )
    reports = _verify_production_oracles(
        pg, identity, expected_oracle, pg_factory=pg_factory,
        server_address=production_server_address,
        server_port=production_server_port,
    )
    assert_final_production_rebind(
        identity, final,
        target_server_address=production_server_address,
        target_server_port=production_server_port,
    )
    return final, reports


def _require_resume_evidence(run, *, tx_id, identity, archive_sha256, production_server_address, production_server_port):
    """A retry may finish a restore only for the transaction, archive and endpoint it proved."""
    if not isinstance(run, dict):
        raise BackupError("RESTORE_EVIDENCE_MISSING", "completed restore has no durable production evidence")
    if run.get("tx_id") != tx_id:
        raise BackupError("RESTORE_EVIDENCE_MISMATCH", "resume evidence belongs to another transaction")
    if run.get("archive_sha256") != archive_sha256:
        raise BackupError("RESTORE_EVIDENCE_MISMATCH", "resume archive digest differs from the completed restore")
    if production_server_address is not None and run.get("production_server_address") != production_server_address:
        raise BackupError("RESTORE_EVIDENCE_MISMATCH", "resume official endpoint differs from the completed restore")
    if production_server_port is not None and int(run.get("production_server_port") or 0) != int(production_server_port):
        raise BackupError("RESTORE_EVIDENCE_MISMATCH", "resume official port differs from the completed restore")
    if run.get("needs_rebind") and not run.get("final_rebind"):
        raise BackupError(PRODUCTION_REBIND_MISSING, "completed restore has no official-address readback")
    return assert_final_production_rebind(
        identity, run.get("final_rebind"),
        target_server_address=production_server_address, target_server_port=production_server_port,
    )


def _verify_resume_readback(pg, identity, run, *, server_address, server_port, pg_factory=None):
    """Read every bound database again before a resumed restore starts production."""
    if not identity.get("has_mst2_physical_identity_binding"):
        return {}
    expected = {}
    for name in bound_databases(identity):
        recorded = (run.get("final_readback") or {}).get(name)
        if not isinstance(recorded, dict) or not isinstance(recorded.get("binding"), dict):
            raise BackupError("RESTORE_EVIDENCE_MISSING", "the restore recorded no production readback of %s" % name)
        expected[name] = {
            "database_oid": recorded.get("database_oid"),
            "schema_oid": recorded.get("schema_oid"),
            "metadata_schema_oid": recorded["binding"].get("metadata_schema_oid"),
            "family_required": recorded.get("family_binding") is not None,
        }
    return _verify_production_oracles(
        pg, identity, expected, server_address=server_address, server_port=server_port, pg_factory=pg_factory,
    )


def _finish_committed_restore(
    docker, pg, authority_root, document, tx_id, *,
    maintenance_db, image_ids, project, compose_file, fence_state, database_loader=None,
):
    _recreate_production_from_pinned(
        docker, authority_root, document, image_ids, project=project, compose_file=compose_file,
    )
    _restore_production_restart_policies(docker, document)
    acl = restore_external_pg_lock_state(
        pg, document.get("external_pg_lock_state") or {}, maintenance_db=maintenance_db,
    )
    production_started = _start_production_services(docker, document, image_ids=image_ids)
    if database_loader is not None:
        database_loader.commit()
    cleanup = cleanup_fence_residue(docker, authority_root, document, tx_id)
    backup = _payload_backup_path(authority_root, tx_id)
    if backup.exists():
        shutil.rmtree(backup)
    _cleanup_owned_promotable(authority_root, tx_id)
    payload_progress = _payload_progress_path(authority_root)
    if payload_progress.exists():
        payload_progress.unlink()
    return acl, production_started, cleanup


RESTORE_RUN_LOCK_NAME = ".restore-run.lock"


def run_restore(*, authority_root, **options):
    """Run one restore per authority root; see `_run_restore_locked` for the stages.

    The lock spans admission through cleanup, so tags, the rollback compose and
    the fence of one transaction can never interleave with another process.
    """
    authority_root = str(Path(authority_root).expanduser().absolute())
    ensure_private_dir(authority_root)
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    handle = os.open(str(Path(authority_root) / RESTORE_RUN_LOCK_NAME), flags, ARCHIVE_MODE)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise BackupError("RESTORE_IN_PROGRESS", "another restore is running for %s" % authority_root) from exc
        return _run_restore_locked(authority_root=authority_root, **options)
    finally:
        os.close(handle)


def _admitted_source_identity(archive_path, identity, source_identity):
    """Independent evidence for the archived identity document.

    Without a caller document the evidence is the index record, which the
    writer took from the capture and the sidecar anchors. Comparing the
    document with itself would accept any forgery.
    """
    if source_identity is not None:
        verify_archive_identity(identity, source_identity)
        return source_identity
    record = verify_archive(archive_path)
    if (record.get("identity_evidence") or {}).get("legacy") or record.get("identity") != identity:
        raise BackupError(
            "PG_IDENTITY_METADATA_MISMATCH", "the archive carries no independent source identity evidence",
        )
    return identity


def _require_restore_prerequisites(
    pg, *, transport, managed_dbs, managed_roles, identity, needs_rebind, runner, expected_oracle, pg_factory,
    database_loader,
):
    """Refuse a missing driver before the first tag, fence or drain."""
    missing = [name for name in ("query", "execute", "connect", "connect_readonly", "control_connect")
               if not callable(getattr(pg, name, None))]
    missing = ["pg.%s" % name for name in missing]
    for name, value in (("transport", transport), ("managed_dbs", managed_dbs), ("managed_roles", managed_roles)):
        if not value:
            missing.append(name)
    if needs_rebind:
        if not callable(getattr(runner, "run", None)) or not _runner_accepts_input(runner):
            missing.append("runner")
        if expected_oracle is None and database_loader is None:
            missing.append("expected_oracle")
        if len(bound_databases(identity)) > 1 and pg_factory is None:
            missing.append("pg_factory")
    if missing:
        raise BackupError("RESTORE_DRIVERS_REQUIRED", "restore drivers lack %s" % ", ".join(missing))


def _run_restore_locked(
    *,
    manifest_path,
    authority_root,
    archive_path,
    tx_id,
    docker,
    pg,
    fence_state,
    managed_dbs=(),
    managed_roles=(),
    maintenance_db=None,
    unrelated_db=None,
    mega2_root=None,
    image_ids=None,
    manifest_document=None,
    identity_document=None,
    source_identity=None,
    target=None,
    target_server_address=None,
    target_server_port=None,
    production_server_address=None,
    production_server_port=None,
    pg_factory=None,
    expected_oracle=None,
    runner=None,
    plan=None,
    transport=None,
    clone_work_root=None,
    project="mega2",
    existing_data=False,
    confirm_destroy=False,
    assume_yes=False,
    dir_sync=None,
    start_target=None,
    ready_interval=None,
    compose_file=None,
    database_loader=None,
    outbox_database=None,
    clone_images=None,
):
    """The whole opened restore: admission, fence, drain, staging, clone, commit.

    The order is fixed: reconcile any interrupted promotion or generation+1,
    read-only admission, rollback tags and the fixed rollback compose, the
    fence record, the unified drain, `promotable` staging bound to the admitted
    archive, the clone-address rebind and readback, exclusive `verify-clone`,
    the official-address production rebind with per-database oracle evidence,
    journalled payload promotion, the `generation + 1` cutover commit, pinned
    recreate with the original restart policy, and finally fence residue
    cleanup. Once generation+1 may have occurred the restore strictly rolls
    forward. The shared floating `:latest` tag is never rewritten. SQL dumps in
    the archive are loaded by `database_loader`, which keeps the old databases
    until the commit; without one, the caller loads them in `start_target`.
    `clone_images` holds the `verify-clone` images production does not run, or a
    callable that resolves them; they never enter the production pin set.
    """
    image_ids = dict(image_ids or {})
    target = dict(target or {})
    authority_root = str(Path(authority_root).expanduser().absolute())
    mega2_root = Path(mega2_root or (Path(authority_root) / "var-lib-mega2")).expanduser()
    # A project can own more than one transaction over its lifetime. Bind
    # the retry to its durable fence before touching the promotion journal.
    if os.path.lexists(restore_fence_state_path(authority_root)):
        prior = load_persisted_restore_fence(authority_root, tx_id, fence_state)
        _validate_bound_payload_paths(
            authority_root, mega2_root, tx_id, prior_fence=prior,
            run_progress=_read_bound_progress(_run_progress_path(authority_root)),
            payload_progress=_read_bound_progress(_payload_progress_path(authority_root)),
        )
        if prior.get("project") != project or not _same_authority_root(prior.get("authority_root"), authority_root):
            raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "restore fence belongs to another destination")
        _archive_still_admitted(archive_path, prior.get("admitted_archive") or {})
    retry = _reconcile_restore_retry(
        authority_root, manifest_path, mega2_root, tx_id, dir_sync=dir_sync,
    )
    if (database_loader is not None and retry != "roll_forward"
            and not _restore_must_roll_forward(authority_root, manifest_path, tx_id)):
        # A killed attempt may have left the replacements in place.
        database_loader.revert()
    admission = restore_admission(
        manifest_path,
        docker=docker,
        authority_root=authority_root,
        archive_path=archive_path,
        existing_data=existing_data,
        confirm_destroy=confirm_destroy,
        assume_yes=assume_yes,
        pg=pg,
        managed_dbs=managed_dbs,
        managed_roles=managed_roles,
        maintenance_db=maintenance_db,
        unrelated_db=unrelated_db,
        project=project,
    )
    admitted = dict(admission["archive"])
    identity = read_archive_identity(archive_path)
    current = archive_preflight(archive_path)
    if current.get("sha256") != admitted.get("sha256"):
        raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive digest changed after admission")
    if identity_document is not None and identity_document != identity:
        raise BackupError("PG_IDENTITY_METADATA_MISMATCH", "caller identity differs from the admitted archive")
    source_identity = _admitted_source_identity(archive_path, identity, source_identity)
    needs_rebind = bool(identity.get("has_mst2_physical_identity_binding"))
    if needs_rebind:
        if not production_server_address or production_server_port in (None, ""):
            raise BackupError(PRODUCTION_REBIND_MISSING, "bound restore requires the official production address and port")
        if not (target_server_address or target.get("server_address")):
            raise BackupError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "bound restore requires a clone target address")
        if start_target is None:
            raise BackupError("SQL_CATALOG_ORACLE_MISMATCH", "bound restore requires two target starts before verify-clone")
        probe = frozen_help_probe(runner, _restore_image(image_ids))
        if not probe["advertises_rebind"]:
            raise BackupError("MEGA2_IDENTITY_REBIND_UNSUPPORTED", "the target image lacks DEP-DL-07 before the drain")
    _require_restore_prerequisites(
        pg, transport=transport, managed_dbs=managed_dbs, managed_roles=managed_roles, identity=identity,
        needs_rebind=needs_rebind, runner=runner, expected_oracle=expected_oracle, pg_factory=pg_factory,
        database_loader=database_loader,
    )

    source_generation = _disk_generation(manifest_path)
    run_progress = _read_json_file(_run_progress_path(authority_root))
    prior_progress = _read_cutover_progress(authority_root)
    committed_before = bool(
        prior_progress and prior_progress.get("phase") == "done" and prior_progress.get("tx_id") == tx_id
    )
    rolling_forward = retry == "roll_forward" or _restore_must_roll_forward(authority_root, manifest_path, tx_id)
    if committed_before or rolling_forward:
        _require_resume_evidence(
            run_progress,
            tx_id=tx_id,
            identity=identity,
            archive_sha256=admitted.get("sha256"),
            production_server_address=production_server_address,
            production_server_port=production_server_port,
        )
        if not committed_before or restore_fence_state_path(authority_root).exists():
            _verify_resume_readback(
                pg, identity, run_progress, pg_factory=pg_factory,
                server_address=production_server_address, server_port=production_server_port,
            )
    if committed_before:
        cleanup = {
            "rollback_tags": [], "rollback_compose": False, "rollback_recovery": False, "fence_state": False,
        }
        production_started = []
        acl_restored = []
        if restore_fence_state_path(authority_root).exists():
            document = load_persisted_restore_fence(authority_root, tx_id, fence_state)
            acl, production_started, cleanup = _finish_committed_restore(
                docker, pg, authority_root, document, tx_id,
                maintenance_db=maintenance_db, image_ids=image_ids, project=project,
                compose_file=compose_file, fence_state=fence_state,
                database_loader=database_loader,
            )
            acl_restored = acl["restored"]
        else:
            backup = _payload_backup_path(authority_root, tx_id)
            if backup.exists():
                shutil.rmtree(backup)
            if promotable_root(authority_root).exists():
                _cleanup_owned_promotable(authority_root, tx_id)
        return {
            "ok": True,
            "tx_id": tx_id,
            "resumed_cleanup": True,
            "commit": {"generation": int(prior_progress["to_generation"])},
            "production_rebind": None if not run_progress else run_progress.get("final_rebind"),
            "final_rebind_missing": 0,
            "acl_restored": acl_restored,
            "production_started": production_started,
            "cleanup": cleanup,
            "shared_latest_touched": False,
        }

    if rolling_forward:
        document = load_persisted_restore_fence(authority_root, tx_id, fence_state)
        evidence = dict((run_progress or {}).get("clone_evidence") or {})
        if not evidence:
            raise BackupError("VERIFY_CLONE_REQUIRED", "roll-forward requires the recorded verify-clone evidence")
        commit = commit_restore_cutover(
            docker,
            authority_root=authority_root,
            mega2_root=mega2_root,
            manifest_path=manifest_path,
            manifest_document=manifest_document,
            fence_state=document,
            tx_id=tx_id,
            image_ids=image_ids,
            clone_evidence=evidence,
            project=project,
            dir_sync=dir_sync,
        )
        acl, production_started, cleanup = _finish_committed_restore(
            docker, pg, authority_root, document, tx_id,
            maintenance_db=maintenance_db, image_ids=image_ids, project=project,
            compose_file=compose_file, fence_state=fence_state,
            database_loader=database_loader,
        )
        return {
            "ok": True,
            "tx_id": tx_id,
            "rolled_forward": True,
            "commit": commit,
            "production_rebind": None if not run_progress else run_progress.get("final_rebind"),
            "final_rebind_missing": 0,
            "acl_restored": acl["restored"],
            "production_started": production_started,
            "cleanup": cleanup,
            "shared_latest_touched": False,
        }

    if database_loader is not None:
        database_loader.preflight()
    if callable(clone_images):
        clone_images = clone_images()
    clone_images = {
        name: image for name, image in {**image_ids, **(clone_images or {})}.items() if name in CLONE_SERVICES
    }
    core_database = outbox_database or ("mega2" if "mega2" in managed_dbs else list(managed_dbs)[0])
    # Every image must exist before the first tag is written.
    cutover_image_precheck(docker, fence_state)
    clone_precheck(docker, clone_images, archive_path, core_database)
    _quarantine_same_tx_promotable(authority_root, tx_id)
    tag_restore_containers(docker, fence_state, tx_id, project=project, authority_root=authority_root)
    write_restore_rollback_compose(authority_root, fence_state, tx_id, project=project)
    binding = {
        "mega2_root": _canonical_payload_path(mega2_root),
        "payload_backup": _canonical_payload_path(_payload_backup_path(authority_root, tx_id)),
    }
    opened = open_restore_fence_after_preflight(admission, authority_root, {**fence_state, **binding})
    document = opened["document"]
    _write_json_file(_run_progress_path(authority_root), {
        **binding,
        "tx_id": tx_id,
        "archive_sha256": admitted.get("sha256"),
        "archive_identity": admitted.get("identity"),
        "production_server_address": production_server_address,
        "production_server_port": None if production_server_port in (None, "") else int(production_server_port),
        "source_generation": source_generation,
        "needs_rebind": needs_rebind,
        "phase": "admitted",
    })
    drain = None
    staged = None
    committed = False
    promoted = False
    clone_rebound = False
    rebind = None
    clone = None
    final = None
    try:
        drain = drain_old_generation(
            docker,
            pg,
            document,
            managed_dbs,
            managed_roles,
            maintenance_db=maintenance_db,
            unrelated_db=unrelated_db,
            authority_root=authority_root,
            tx_id=tx_id,
            project=project,
        )
        staged = stage_promotable(
            docker, pg, authority_root, document, tx_id, archive_path,
            project=project, admitted=admitted, recover=False,
        )
        current = archive_preflight(archive_path)
        if current.get("sha256") != admitted.get("sha256"):
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive digest changed after staging")
        _archive_still_admitted(archive_path, current)
        if database_loader is not None:
            expected_oracle = database_loader.load() or expected_oracle
        clone_kwargs = {
            "work_root": clone_work_root or (Path(authority_root) / "clone"),
            "images": clone_images,
            "archive_path": archive_path,
            "database": core_database,
            "identity": identity,
            "runner": runner,
            "promotable_root": promotable_root(authority_root),
            "project": project,
            "plan": plan,
            "transport": transport,
            "pg": pg if outbox_database is None else _database_client(pg, pg_factory, outbox_database),
            "token": tx_id,
        }
        if ready_interval is not None:
            clone_kwargs["ready_interval"] = ready_interval
        if needs_rebind:
            clone_rebound = True
            clone_target = {
                "server_address": target_server_address or target.get("server_address"),
                "server_port": target_server_port if target_server_port is not None else target.get("server_port"),
                "database_url_fd": target.get("database_url_fd", 0),
            }
            prepared = prepare_restore_before_clone(
                runner,
                pg,
                docker,
                archive_path=archive_path,
                source_identity=source_identity,
                image=_restore_image(image_ids),
                target=clone_target,
                clone_kwargs=clone_kwargs,
                pg_factory=pg_factory,
                database=target.get("database") or "project",
                expected_oracle=expected_oracle,
                start_target=start_target,
            )
            rebind = prepared["rebind"]
            clone = prepared["clone"]
            clone_rebound = True
        else:
            clone = verify_clone(docker, **clone_kwargs)
        evidence = dict(clone)
        evidence.update({
            "ready": bool(clone.get("ready")),
            "tx_id": tx_id,
            "services": sorted(image_ids),
            "image_ids": image_ids,
        })
        production_readback = None
        if needs_rebind:
            final = final_production_rebind(
                runner,
                identity,
                target,
                target_server_address=production_server_address,
                target_server_port=production_server_port,
                image=_restore_image(image_ids),
            )
            production_readback = _verify_production_oracles(
                pg, identity, expected_oracle, pg_factory=pg_factory,
                server_address=production_server_address,
                server_port=production_server_port,
            )
        assert_final_production_rebind(
            identity,
            final,
            target_server_address=production_server_address,
            target_server_port=production_server_port,
        )
        run_progress = _read_json_file(_run_progress_path(authority_root)) or {}
        run_progress.update({
            "clone_evidence": evidence,
            "final_rebind": final,
            "final_readback": production_readback,
            "phase": "verified",
        })
        _write_json_file(_run_progress_path(authority_root), run_progress)
        _promote_verified_payload(
            authority_root, mega2_root, tx_id, source_generation=source_generation,
        )
        promoted = True
        commit = commit_restore_cutover(
            docker,
            authority_root=authority_root,
            mega2_root=mega2_root,
            manifest_path=manifest_path,
            manifest_document=manifest_document,
            fence_state=document,
            tx_id=tx_id,
            image_ids=image_ids,
            clone_evidence=evidence,
            project=project,
            dir_sync=dir_sync,
        )
        committed = True
        acl, production_started, cleanup = _finish_committed_restore(
            docker, pg, authority_root, document, tx_id,
            maintenance_db=maintenance_db, image_ids=image_ids, project=project,
            compose_file=compose_file, fence_state=fence_state,
            database_loader=database_loader,
        )
        run_progress["phase"] = "done"
        _write_json_file(_run_progress_path(authority_root), run_progress)
        return {
            "ok": True,
            "tx_id": tx_id,
            "admission": {"committed": admission["committed"], "writes": admission["writes"]},
            "fence": {"written": opened["written"], "reused": opened["reused"]},
            "drain": {
                "stopped": drain["stopped"],
                "prepared_xacts": drain["prepared_xacts"],
                "backends": drain["backends"],
            },
            "staged": {
                "promotable": staged["staged"]["promotable"],
                "quarantined": len(staged["staged"]["quarantined"]),
            },
            "clone": {
                "ready": clone["ready"],
                "outbox_unchanged": clone["outbox_unchanged"],
                "probes": clone["probes"],
                "temp_stack_removed": clone["temp_stack_removed"],
            },
            "rebind": rebind,
            "production_rebind": final,
            "final_rebind_missing": int(needs_rebind and final is None),
            "commit": commit,
            "payload_promoted": str(mega2_root),
            "acl_restored": acl["restored"],
            "production_started": production_started,
            "cleanup": cleanup,
            "shared_latest_touched": False,
        }
    except BaseException as exc:
        roll_forward = committed or _restore_must_roll_forward(authority_root, manifest_path, tx_id)
        if roll_forward:
            recovery_error = None
            try:
                if _manifest_module().pending_sync(manifest_path):
                    roll_forward_manifest_commit(manifest_path, dir_sync=dir_sync, tx_id=tx_id)
                evidence = dict(((_read_json_file(_run_progress_path(authority_root)) or {}).get("clone_evidence")) or {})
                if evidence:
                    commit_restore_cutover(
                        docker,
                        authority_root=authority_root,
                        mega2_root=mega2_root,
                        manifest_path=manifest_path,
                        manifest_document=manifest_document,
                        fence_state=document,
                        tx_id=tx_id,
                        image_ids=image_ids,
                        clone_evidence=evidence,
                        project=project,
                        dir_sync=dir_sync,
                    )
                    _finish_committed_restore(
                        docker, pg, authority_root, document, tx_id,
                        maintenance_db=maintenance_db, image_ids=image_ids, project=project,
                        compose_file=compose_file, fence_state=fence_state,
                        database_loader=database_loader,
                    )
            except Exception as recovery_exc:
                recovery_error = recovery_exc
            original = exc if isinstance(exc, BackupError) else BackupError("RESTORE_FAILED", str(exc))
            if recovery_error is not None:
                raise original from recovery_error
            raise original
        recovery_error = None
        payload_progress = _read_json_file(_payload_progress_path(authority_root))
        payload_moved = bool(
            promoted
            or _payload_backup_path(authority_root, tx_id).exists()
            or (
                payload_progress
                and payload_progress.get("tx_id") == tx_id
                and payload_progress.get("phase") in ("promoting", "promoting_backup", "promoted")
            )
        )
        payload_rollback_proven = not payload_moved
        payload_exc = None
        if payload_moved:
            try:
                if _disk_generation(manifest_path) == int(source_generation):
                    payload_rollback_proven = bool(_restore_payload_backup(authority_root, mega2_root, tx_id))
            except Exception as rollback_exc:
                payload_exc = rollback_exc
                recovery_error = payload_exc
        if payload_moved and not payload_rollback_proven:
            # Reverting the database swap consumes its journal. Keep it for retry.
            raise BackupError(
                "RESTORE_PAYLOAD_ROLLBACK_FAILED",
                "old containers stay stopped and access stays closed because payload rollback is unproven",
            ) from (payload_exc or exc)
        originals_kept = False
        if database_loader is not None:
            try:
                database_loader.revert()
                originals_kept = True
            except Exception as revert_exc:
                original = exc if isinstance(exc, BackupError) else BackupError("RESTORE_FAILED", str(exc))
                raise BackupError(
                    "RESTORE_DATABASE_REVERT_FAILED",
                    "%s; the old containers stay stopped because their databases were not put back: %s"
                    % (original, revert_exc),
                ) from exc
        # The renamed originals were never rebound, so they need no second rebind.
        if needs_rebind and clone_rebound and not originals_kept:
            try:
                _rebind_official_before_recovery(
                    runner, pg, identity, target,
                    production_server_address=production_server_address,
                    production_server_port=production_server_port,
                    image=_restore_image(image_ids),
                    expected_oracle=expected_oracle,
                    pg_factory=pg_factory,
                )
            except Exception as rebind_exc:
                original = exc if isinstance(exc, BackupError) else BackupError("RESTORE_FAILED", str(exc))
                raise BackupError(
                    PRODUCTION_REBIND_MISSING,
                    "recovery refused to start old containers without the official-address rebind",
                ) from rebind_exc
        try:
            if drain is None:
                restore_external_pg_lock_state(
                    pg, document.get("external_pg_lock_state") or {}, maintenance_db=maintenance_db,
                )
                _assert_live_container_ids(docker, document)
                rollback_restore_runtime(docker, document)
            else:
                cutover_failure_recovery(
                    docker, pg, authority_root, document, tx_id, project=project, maintenance_db=maintenance_db,
                )
        except Exception as recovery_exc:
            recovery_error = recovery_error or recovery_exc
        original = exc if isinstance(exc, BackupError) else BackupError("RESTORE_FAILED", str(exc))
        if recovery_error is not None:
            raise original from recovery_error
        raise original



ARCHIVE_MAX_MEMBER_BYTES = 32 * 1024 * 1024


ARCHIVE_MAX_RATIO = 200


CONTROL_CONNECT_SQL = "SELECT 1 AS control_connect"


RESTORE_INSTALLER_ROLE = "postgres"


STAGING_DIR_MODE = 0o700


CUTOVER_RECOVERY_PREFIX = "cutover-recovery-"


def webhook_outbox_statuses(pg):
    """`cl_webhook_outbox` statuses of the promotable database, in row order."""
    rows = pg.query(CLONE_OUTBOX_SQL, ())
    return [(row.get("id"), row.get("status")) for row in rows]


def render_cutover_recovery_compose(fence_state, tx_id):
    """Recovery compose pinned to the locally recorded `image_id` of every service."""
    lines = [
        "# %s%s.yml" % (CUTOVER_RECOVERY_PREFIX, tx_id),
        "# pre-cutover recovery; every image is the locally recorded image id",
        "services:",
    ]
    for name in _present_services(fence_state):
        image_id = fence_state["services"][name]["image_id"]
        if not image_id or ":latest" in str(image_id):
            raise BackupError(
                "SHARED_LATEST_MUTATION",
                "%s has no fixed local image id: %r" % (name, image_id),
            )
        lines.append("  %s:" % name)
        lines.append("    image: %s" % image_id)
        lines.append("    network_mode: none")
    return "\n".join(lines) + "\n"


SQL_CATALOG_ORACLE_TRIGGER = "mst2_metadata_identity_immutable"


SQL_CATALOG_ORACLE_SQL = (
    "SELECT c.relname AS relation, t.tgname AS trigger_name "
    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "WHERE t.tgname = ANY(%s)"
)


# --- DL-121 promotable staging (rebased) ---

def _dl_yaml_scalar(value):
    text = "" if value is None else str(value)
    if text == "" or any(char in text for char in ":#{}[],&*?|>!%@`'\"\\ \t"):
        return json.dumps(text)
    return text

DRAIN_SQL_PREDICATES = (
    "datname = ANY(%s)",
    "usename = ANY(%s)",
    "pid <> pg_backend_pid()",
)


def _drain_sql_is_scoped(sql):
    """The terminate statement must keep the managed database, role and self predicates."""
    if not isinstance(sql, str):
        return False
    if " IN (" in sql or "<> ALL" in sql or "datname <>" in sql:
        return False
    return all(predicate in sql for predicate in DRAIN_SQL_PREDICATES)


def _inspected_image_id(docker, ref):
    rc, out, err = docker.run(["image", "inspect", ref])
    if rc != 0:
        return None
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        return None
    raw = payload[0] if isinstance(payload, list) and payload else payload
    if isinstance(raw, dict):
        return raw.get("Id") or raw.get("id") or raw.get("image_id")
    return None


PROMOTABLE_PAYLOAD_PREFIX = "runtime/var-lib-mega2"


QUARANTINE_DIR = ".quarantine"


STAGING_FILE_FLOOR = 0o600


STAGING_FAILED_PREFIX = "promotable-failed-"


ROLLBACK_RECOVERY_PREFIX = "rollback-recovery-"


def promotable_root(authority_root):
    return Path(authority_root) / PROMOTABLE_DIR


def staging_relative(member_name):
    """Map a canonical archive member name onto a relative staging path.

    Names are already canonical after admission. Leading dots are part of the
    name: `.env` stays `.env` and is never collapsed onto `env`.
    """
    name = str(member_name).replace("\\", "/")
    if name.startswith("/") or _drive_prefix(name) or ".." in name.split("/"):
        raise BackupError(RESTORE_ARCHIVE_UNSAFE, "member %s leaves the staging root" % name)
    if not _member_name_is_canonical(name):
        raise BackupError(RESTORE_ARCHIVE_UNSAFE, "member %s is not canonical" % name)
    return name


def is_authority_artifact_member(member_name):
    """True for the archive source `.mega2-authority.json` and its provenance copy."""
    name = str(member_name).replace("\\", "/")
    base = name.rsplit("/", 1)[-1]
    return base == AUTHORITY_ARTIFACT or name == PROVENANCE_DIR or name.startswith(PROVENANCE_DIR + "/")


def staging_mode(mode):
    """Preserve the recorded POSIX bits and keep the owner write bit for staging."""
    return (int(mode) & 0o777) | STAGING_FILE_FLOOR


def _staging_open_flags():
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    return flags


def _refuse_symlink_path(path, stop_at):
    """Refuse a symlink on `path` or any parent up to and including `stop_at`."""
    current = Path(path)
    stop = Path(stop_at)
    while True:
        if current.is_symlink():
            raise BackupError("UNSAFE_PATH", "staging refuses a symlink at %s" % current)
        if current == stop or current.parent == current:
            break
        current = current.parent


def _write_staging_bytes(target, blocks, mode, *, stop_at):
    """Create one staging file without following or replacing an existing path."""
    target = Path(target)
    _refuse_symlink_path(target.parent, stop_at)
    missing = []
    parent = target.parent
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    for directory in reversed(missing):
        # `mkdir(parents=True)` would leave the intermediate levels to the umask.
        ensure_private_dir(directory)
    ensure_private_dir(target.parent)
    _refuse_symlink_path(target, stop_at)
    digest = hashlib.sha256()
    size = 0
    handle = os.open(str(target), _staging_open_flags(), 0o600)
    try:
        with os.fdopen(handle, "wb") as stream:
            for block in blocks:
                stream.write(block)
                digest.update(block)
                size += len(block)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(target, mode)
    except Exception:
        try:
            if target.exists() and not target.is_symlink():
                target.unlink()
        except OSError:
            pass
        raise
    return digest.hexdigest(), size


def _archive_still_admitted(archive_path, preflight):
    """Refuse when the admitted archive path or digest changed after preflight."""
    identity = preflight.get("identity") or {}
    try:
        current = os.lstat(archive_path)
    except OSError:
        raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive path changed after admission")
    if current.st_dev != identity.get("dev") or current.st_ino != identity.get("ino"):
        raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive was replaced after admission")
    digest, _peak = file_sha256(archive_path)
    if digest != preflight.get("sha256"):
        raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive digest changed after admission")
    return current


def _promotable_has_residue(root):
    root = Path(root)
    if root.is_symlink():
        raise BackupError("UNSAFE_PATH", "promotable must not be a symlink")
    if not root.exists():
        return False
    if not root.is_dir():
        raise BackupError("STAGING_RESIDUE", "promotable path is not a directory")
    return any(root.iterdir())


def quarantine_failed_promotable(authority_root, tx_id):
    """Move a failed staging tree aside so the next attempt starts clean."""
    root = promotable_root(authority_root)
    if not root.exists() and not root.is_symlink():
        return None
    if root.is_symlink():
        raise BackupError("UNSAFE_PATH", "promotable must not be a symlink")
    dest = Path(authority_root) / ("%s%s" % (STAGING_FAILED_PREFIX, tx_id))
    if dest.exists() or dest.is_symlink():
        dest = Path(authority_root) / ("%s%s-%s" % (STAGING_FAILED_PREFIX, tx_id, os.urandom(4).hex()))
    os.rename(root, dest)
    return str(dest)


def _staging_destination(root, payload_root, quarantine, member_name):
    rel = staging_relative(member_name)
    if is_authority_artifact_member(member_name):
        return quarantine / rel, "quarantine"
    if member_name == PROMOTABLE_PAYLOAD_PREFIX or member_name.startswith(PROMOTABLE_PAYLOAD_PREFIX + "/"):
        local = member_name[len(PROMOTABLE_PAYLOAD_PREFIX):].lstrip("/")
        target = payload_root / local if local else payload_root
        return target, "payload"
    return root / "payload" / rel, "other"


def extract_promotable(archive_path, authority_root, *, chunk=STREAM_CHUNK, admitted=None):
    """Stage the archive payload into `promotable/` and isolate the source anchor.

    Extraction is bound to the archive admitted by `archive_preflight`: the
    path identity, file digest and every streamed member digest must still
    match that admission before the staging tree is published. A non-empty
    `promotable/` refuses with `STAGING_RESIDUE` instead of mixing generations.
    """
    preflight = archive_preflight(archive_path)
    if admitted and preflight.get("sha256") != admitted.get("sha256"):
        raise BackupError("ARCHIVE_IDENTITY_CHANGED", "archive digest differs from the admitted archive")
    _archive_still_admitted(archive_path, preflight)
    expected = {item["name"]: item for item in preflight.get("members") or ()}
    root = promotable_root(authority_root)
    if _promotable_has_residue(root):
        raise BackupError("STAGING_RESIDUE", "promotable already holds a previous staging attempt")
    root = ensure_private_dir(root)
    payload_root = ensure_private_dir(root / "var-lib-mega2")
    quarantine = ensure_private_dir(root / QUARANTINE_DIR)
    host_anchor = Path(authority_root) / AUTHORITY_ARTIFACT
    host_before = host_anchor.read_bytes() if host_anchor.is_file() else None
    planned = {}
    files = []
    quarantined = []
    seen = set()
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(archive_path), flags)
    try:
        opened = os.fstat(fd)
        identity = preflight.get("identity") or {}
        if opened.st_dev != identity.get("dev") or opened.st_ino != identity.get("ino"):
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive changed before extraction")
        with os.fdopen(os.dup(fd), "rb") as handle:
            with tarfile.open(fileobj=handle, mode="r:gz") as archive:
                for member in archive:
                    if member.name == "manifest.json":
                        continue
                    if member.name in seen:
                        raise BackupError(RESTORE_ARCHIVE_UNSAFE, "duplicate member %s" % member.name)
                    seen.add(member.name)
                    record = expected.get(member.name)
                    if record is None:
                        raise BackupError(RESTORE_ARCHIVE_UNSAFE, "member %s was not admitted" % member.name)
                    target, kind = _staging_destination(root, payload_root, quarantine, member.name)
                    key = str(target)
                    if key in planned:
                        raise BackupError(
                            RESTORE_ARCHIVE_UNSAFE,
                            "members %s and %s map to the same staging path" % (planned[key], member.name),
                        )
                    planned[key] = member.name
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise BackupError(RESTORE_ARCHIVE_UNSAFE, "member %s has no payload" % member.name)

                    def _blocks(stream=extracted):
                        while True:
                            block = stream.read(chunk)
                            if not block:
                                break
                            yield block

                    mode = READ_ONLY_MEMBER_MODE if kind == "quarantine" else staging_mode(member.mode)
                    digest, size = _write_staging_bytes(target, _blocks(), mode, stop_at=authority_root)
                    if digest != record.get("sha256") or size != int(record.get("size")):
                        raise BackupError(
                            RESTORE_ARCHIVE_UNSAFE,
                            "member %s changed after admission" % member.name,
                        )
                    if kind == "quarantine":
                        quarantined.append({
                            "member": member.name,
                            "target": str(target),
                            "classification": PROVENANCE_ONLY,
                            "adopted": False,
                        })
                    else:
                        files.append({"member": member.name, "target": str(target), "mode": mode})
        finished = os.fstat(fd)
        if (finished.st_dev, finished.st_ino, finished.st_size) != (opened.st_dev, opened.st_ino, opened.st_size):
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "restore archive changed during extraction")
    finally:
        os.close(fd)
    if seen != set(expected):
        raise BackupError(RESTORE_ARCHIVE_UNSAFE, "extracted members do not match the admitted archive")
    _archive_still_admitted(archive_path, preflight)
    host_after = host_anchor.read_bytes() if host_anchor.is_file() else None
    if host_before != host_after:
        raise BackupError("HOST_AUTHORITY_MUTATED", "staging must never write the host authority anchor")
    return {
        "root": str(root),
        "promotable": str(payload_root),
        "quarantine": str(quarantine),
        "files": files,
        "quarantined": quarantined,
        "source_anchor_isolated": bool(quarantined),
        "host_authority_anchor": str(host_anchor),
        "host_authority_untouched": host_before == host_after,
        "archive_members": preflight["member_count"],
        "archive_sha256": preflight["sha256"],
    }


def _require_complete_pg_preimages(lock_state):
    """Refuse a lock state whose reverse order cannot restore every preimage."""
    if not isinstance(lock_state, dict) or not lock_state:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "the fence state carries no external_pg_lock_state")
    order = list(lock_state.get("apply_order") or ())
    if not order:
        raise BackupError("EXTERNAL_PG_LOCK_STATE_MISSING", "the fence state carries no apply_order")
    preimage = lock_state.get("preimage")
    if not isinstance(preimage, dict):
        raise BackupError("EXTERNAL_PG_PREIMAGE_MISSING", "the fence state carries no PG preimage")
    if len(order) != len(set(order)) or set(order) != set(preimage):
        raise BackupError("EXTERNAL_PG_PREIMAGE_MISSING", "apply_order and preimage keys must match exactly")
    for db in order:
        entry = preimage.get(db)
        if not isinstance(entry, dict) or type(entry.get("public_connect")) is not bool:
            raise BackupError(
                "EXTERNAL_PG_PREIMAGE_MISSING",
                "database %s has no recorded CONNECT preimage" % db,
            )
    return lock_state


def load_persisted_restore_fence(authority_root, tx_id, fence_state=None):
    """Load the durable restore fence and refuse a caller override."""
    stored = read_restore_fence_state(authority_root)
    if stored.get("tx_id") != tx_id:
        raise BackupError(
            "RESTORE_FENCE_TX_MISMATCH",
            "persisted restore fence tx_id %s does not match %s" % (stored.get("tx_id"), tx_id),
        )
    if fence_state is not None:
        if not isinstance(fence_state, dict) or fence_state.get("tx_id") not in (None, tx_id):
            raise BackupError("RESTORE_FENCE_TX_MISMATCH", "caller fence tx_id does not match %s" % tx_id)
        if _fence_inventory(stored) != _fence_inventory(fence_state):
            raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "caller fence diverges from the persisted fence")
        if (stored.get("external_pg_lock_state") or {}).get("apply_order") != (fence_state.get("external_pg_lock_state") or {}).get("apply_order"):
            raise BackupError("RESTORE_FENCE_STATE_SCHEMA", "caller fence apply_order diverges from the persisted fence")
    _require_complete_pg_preimages(stored.get("external_pg_lock_state") or {})
    return stored


def _require_fixed_rollback_compose(authority_root, fence_state, tx_id, *, project="mega2"):
    path = rollback_compose_path(authority_root, tx_id)
    if path.is_symlink() or not path.is_file():
        raise BackupError("ROLLBACK_COMPOSE_MISSING", "missing fixed rollback file %s" % path.name)
    text = path.read_text(encoding="utf-8")
    if ":latest" in text:
        raise BackupError("SHARED_LATEST_MUTATION", "rollback compose must not reference the shared :latest tag")
    entries = _rollback_entries(text)
    if any(entry.get("pull_policy") != "never" for entry in entries.values()):
        raise BackupError("ROLLBACK_COMPOSE_DRIFT", "recovery must never pull images")
    pinned = {name: entry.get("image") for name, entry in entries.items()}
    present = list(_present_services(fence_state))
    if sorted(name for name, ref in pinned.items() if ref) != sorted(present):
        raise BackupError(
            "ROLLBACK_COMPOSE_DRIFT",
            "rollback compose service set %s does not match the fence %s" % (sorted(pinned), present),
        )
    tags = fence_state.get("rollback_tags") or {}
    for name in present:
        expected = tags.get(name) or restore_rollback_tag(project, name, tx_id)
        ref = pinned.get(name)
        if ref != expected:
            raise BackupError(
                "ROLLBACK_COMPOSE_DRIFT",
                "%s pins %s but the recorded rollback tag is %s" % (name, ref, expected),
            )
        if not ref or ":latest" in ref or ref.endswith("/latest"):
            raise BackupError("SHARED_LATEST_MUTATION", "rollback image must not be the shared :latest tag")
    return path, pinned


def _inspect_restore_container(docker, name):
    rc, out, err = docker.run(["inspect", name])
    if rc != 0:
        raise BackupError("ROLLBACK_CONTAINER_MISSING", "docker inspect failed for %s: %s" % (name, err.strip()))
    try:
        payload = json.loads(out)
    except json.JSONDecodeError:
        raise BackupError("ROLLBACK_CONTAINER_MISSING", "docker inspect returned no document for %s" % name)
    raw = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(raw, dict):
        raise BackupError("ROLLBACK_CONTAINER_MISSING", "docker inspect returned no document for %s" % name)
    return raw


def _recovery_service_name(raw, fallback):
    labels = ((raw.get("Config") or {}).get("Labels") or {})
    return str(labels.get("com.docker.compose.service") or fallback)


def _recovery_env_value(value):
    return str(value).replace("$", "$$")


def _recovery_ports(host):
    lines = []
    for container_port, bindings in sorted((host.get("PortBindings") or {}).items()):
        protocol = "tcp"
        port = container_port
        if "/" in container_port:
            port, protocol = container_port.split("/", 1)
        for binding in bindings or ():
            binding = binding or {}
            host_port = binding.get("HostPort")
            if not host_port:
                continue
            host_ip = binding.get("HostIp") or ""
            prefix = host_ip + ":" if host_ip else ""
            lines.append("      - %s" % _dl_yaml_scalar("%s%s:%s/%s" % (prefix, host_port, port, protocol)))
    return lines


def _recovery_volumes(raw, volumes):
    """Mount lines; every named volume used is added to `volumes`."""
    lines = []
    for mount in raw.get("Mounts") or ():
        source = mount.get("Source") or mount.get("Name")
        if mount.get("Type") == "volume" and mount.get("Name"):
            source = mount["Name"]
            volumes.add(source)
        destination = mount.get("Destination")
        if not source or not destination:
            continue
        suffix = ":ro" if mount.get("RW") is False else ""
        lines.append("      - %s" % _dl_yaml_scalar("%s:%s%s" % (source, destination, suffix)))
    return lines


def _recovery_healthcheck(config):
    health = config.get("Healthcheck")
    if not isinstance(health, dict):
        return None
    result = {}
    if health.get("Test"):
        result["test"] = list(health["Test"])
    for source, dest in HEALTHCHECK_DURATIONS:
        duration = compose_duration(health.get(source))
        if duration:
            result[dest] = duration
    retries = health.get("Retries")
    if isinstance(retries, int) and not isinstance(retries, bool) and retries > 0:
        result["retries"] = retries
    return result or None


def _recovery_networks(raw, networks):
    """`networks:` with aliases, or `network_mode` when the container joins no network.

    Docker also reports the first Compose network as `NetworkMode`; rendering
    that as `network_mode` would drop the aliases other services resolve.
    """
    mode = str((raw.get("HostConfig") or {}).get("NetworkMode") or "")
    if mode in ("host", "none") or mode.startswith(("container:", "service:")):
        return ["    network_mode: %s" % _dl_yaml_scalar(mode)]
    attached = dict((raw.get("NetworkSettings") or {}).get("Networks") or {})
    attached.pop("bridge", None)
    if not attached:
        if mode in ("", "default", "bridge"):
            return ["    network_mode: bridge"] if mode == "bridge" else []
        attached = {mode: {}}
    lines = ["    networks:"]
    for name, settings in sorted(attached.items()):
        networks.add(name)
        settings = settings or {}
        lines.append("      %s:" % _dl_yaml_scalar(name))
        # Older engines list the short id of the replaced container as an alias.
        old_id = str(raw.get("Id") or "")[:12]
        aliases = [str(alias) for alias in settings.get("Aliases") or () if str(alias) != old_id]
        address = (settings.get("IPAMConfig") or {}).get("IPv4Address")
        if aliases:
            lines.append("        aliases: %s" % json.dumps(aliases))
        if address:
            lines.append("        ipv4_address: %s" % address)
        if not aliases and not address:
            lines[-1] += " {}"
    return lines


def render_restore_recovery_compose(fence_state, tx_id, inspected, *, project="mega2"):
    """Keep the inspected definition; only the image is replaced by the rollback tag."""
    used_volumes, used_networks = set(), set()
    lines = [
        "# %s%s.yml" % (ROLLBACK_RECOVERY_PREFIX, tx_id),
        "# old-generation definition; only image is pinned",
        "services:",
    ]
    for name in _present_services(fence_state):
        raw = inspected[name]
        snapshot = fence_state["services"][name]
        tag = (fence_state.get("rollback_tags") or {}).get(name) or restore_rollback_tag(project, name, tx_id)
        if tag.endswith(":latest") or tag.endswith("/latest"):
            raise BackupError("SHARED_LATEST_MUTATION", "rollback image must not be the shared :latest tag")
        config = raw.get("Config") or {}
        host = raw.get("HostConfig") or {}
        service = _recovery_service_name(raw, name)
        lines.append("  %s:" % service)
        lines.append("    container_name: %s" % _dl_yaml_scalar(_container_name(raw)))
        lines.append("    image: %s" % tag)
        lines.append("    restart: %s" % _dl_yaml_scalar(
            _restart_update_arg(snapshot.get("restart_policy") or "no", snapshot.get("max_retry_count"))))
        lines.extend(_recovery_networks(raw, used_networks))
        labels = {str(key): str(value) for key, value in (config.get("Labels") or {}).items()
                  if not str(key).startswith("com.docker.compose.")}
        if labels:
            lines.append("    labels:")
            lines.extend("      %s: %s" % (json.dumps(key), json.dumps(_recovery_env_value(labels[key])))
                         for key in sorted(labels))
        volumes = _recovery_volumes(raw, used_volumes)
        if volumes:
            lines.append("    volumes:")
            lines.extend(volumes)
        env = config.get("Env") or []
        if env:
            lines.append("    environment:")
            for item in env:
                lines.append("      - %s" % _dl_yaml_scalar(_recovery_env_value(item)))
        if config.get("User"):
            lines.append("    user: %s" % _dl_yaml_scalar(config["User"]))
        if config.get("WorkingDir"):
            lines.append("    working_dir: %s" % _dl_yaml_scalar(config["WorkingDir"]))
        if config.get("Hostname"):
            lines.append("    hostname: %s" % _dl_yaml_scalar(config["Hostname"]))
        if config.get("Domainname"):
            lines.append("    domainname: %s" % _dl_yaml_scalar(config["Domainname"]))
        if config.get("Cmd"):
            lines.append("    command: %s" % json.dumps(list(config["Cmd"])))
        if config.get("Entrypoint"):
            lines.append("    entrypoint: %s" % json.dumps(list(config["Entrypoint"])))
        health = _recovery_healthcheck(config)
        if health:
            lines.append("    healthcheck: %s" % json.dumps(health, sort_keys=True))
        ports = _recovery_ports(host)
        if ports:
            lines.append("    ports:")
            lines.extend(ports)
    for field, names in (("volumes", used_volumes), ("networks", used_networks)):
        if names:
            lines.append("%s:" % field)
            for name in sorted(names):
                lines.extend(["  %s:" % _dl_yaml_scalar(name), "    external: true"])
    return "\n".join(lines) + "\n"


def _require_local_rollback_image(docker, name, ref, recorded):
    status, current = _inspect_image_id(docker, ref)
    if status == "uncertain":
        raise BackupError("ROLLBACK_TAG_INSPECT_UNCERTAIN", "rollback image %s could not be inspected" % ref)
    if status != "present":
        raise BackupError("ROLLBACK_IMAGE_MISSING", "missing local rollback image for %s: %s" % (name, ref))
    if current != recorded:
        raise BackupError("ROLLBACK_IMAGE_MISSING", "rollback tag %s points at %s, fence recorded %s" % (ref, current, recorded))


def _restore_recorded_runtime(docker, name, snapshot):
    """Restore restart policy and recorded running state without starting stopped services."""
    policy = snapshot.get("restart_policy") or "no"
    retry = snapshot.get("max_retry_count")
    rc, out, err = docker.run(["update", "--restart=%s" % _restart_update_arg(policy, retry), name])
    if rc != 0:
        raise BackupError("ROLLBACK_RESTART_POLICY_FAILED", "restart policy restore failed for %s: %s" % (name, err.strip()))
    wanted_running = bool(snapshot.get("was_running"))
    current = service_snapshot(_inspect_restore_container(docker, name), docker=docker)
    if wanted_running and not current.get("was_running"):
        rc, out, err = docker.run(["start", name])
        if rc != 0:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "docker start failed for %s: %s" % (name, err.strip()))
    if not wanted_running and current.get("was_running"):
        rc, out, err = docker.run(["stop", name])
        if rc != 0:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "docker stop failed for %s: %s" % (name, err.strip()))
    final = service_snapshot(_inspect_restore_container(docker, name), docker=docker)
    if final.get("restart_policy") != policy:
        raise BackupError("ROLLBACK_RESTART_POLICY_FAILED", "%s restart policy is %s, recorded %s" % (name, final.get("restart_policy"), policy))
    if policy == "on-failure" and final.get("max_retry_count") != retry:
        raise BackupError("ROLLBACK_RESTART_POLICY_FAILED", "%s retry limit is %s, recorded %s" % (name, final.get("max_retry_count"), retry))
    if bool(final.get("was_running")) != wanted_running:
        raise BackupError("ROLLBACK_REBUILD_FAILED", "%s running state is %s, recorded %s" % (name, final.get("was_running"), wanted_running))
    return {"restart_policy": policy, "running": wanted_running}


def rebuild_restore_containers(docker, authority_root, fence_state, tx_id, *, project="mega2"):
    """Recreate old containers from pinned images without changing shared :latest."""
    stored = fence_state
    path, pinned = _require_fixed_rollback_compose(authority_root, stored, tx_id, project=project)
    present = list(_present_services(stored))
    inspected = {}
    for name in present:
        ref = pinned[name]
        recorded = stored["services"][name]["image_id"]
        _require_local_rollback_image(docker, name, ref, recorded)
        inspected[name] = _inspect_restore_container(docker, name)
    recovery = Path(authority_root) / ("%s%s.yml" % (ROLLBACK_RECOVERY_PREFIX, tx_id))
    write_private_file(recovery, render_restore_recovery_compose(stored, tx_id, inspected, project=project))
    rebuilt = []
    images = {}
    runtime = {}
    for name in sorted(present):
        ref = pinned[name]
        recorded = stored["services"][name]["image_id"]
        snapshot = stored["services"][name]
        raw = inspected[name]
        old_id = raw.get("Id") or snapshot.get("cid")
        service = _recovery_service_name(raw, name)
        argv = ["compose", "-f", str(recovery), "-p", project, "up", "--no-start",
                "--force-recreate", "--pull", "never", service]
        rc, out, err = docker.run(argv)
        if rc != 0:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "compose rebuild failed for %s: %s" % (name, err.strip()))
        verify_container_image(docker, name, recorded)
        current = _inspect_restore_container(docker, name)
        if current.get("Id") == old_id:
            raise BackupError("ROLLBACK_REBUILD_FAILED", "container %s was not recreated" % name)
        runtime[name] = _restore_recorded_runtime(docker, name, snapshot)
        rebuilt.append(name)
        images[name] = ref
    return {
        "rebuilt": rebuilt,
        "images": images,
        "compose": path.name,
        "recovery_compose": recovery.name,
        "started": sorted(name for name, state in runtime.items() if state["running"]),
        "left_stopped": sorted(name for name, state in runtime.items() if not state["running"]),
        "subset_failures": sum(state["running"] != stored["services"][name]["was_running"]
                               for name, state in runtime.items()),
        "runtime": runtime,
        "pull": "never",
        "shared_latest_touched": False,
    }


def abort_restore_staging(docker, pg, authority_root, fence_state, tx_id, *, project="mega2", apply_order=None):
    """Staged abort: return the persisted PG preimage, then rebuild the old generation.

    The reverse `apply_order` and every CONNECT preimage come only from the
    persisted `restore-fence-state.json`. A caller override is refused. Both
    recovery halves are attempted, and a failure in either half is reported.
    """
    if apply_order is not None:
        raise BackupError(
            "RESTORE_APPLY_ORDER_OVERRIDE",
            "staging abort uses only the persisted restore fence apply_order",
        )
    stored = load_persisted_restore_fence(authority_root, tx_id, fence_state)
    lock_state = dict(stored.get("external_pg_lock_state") or {})
    errors = []
    restored = None
    rebuild = None
    try:
        restored = restore_external_pg_lock_state(pg, lock_state)
    except Exception as exc:
        errors.append(exc)
    try:
        rebuild = rebuild_restore_containers(docker, authority_root, stored, tx_id, project=project)
    except Exception as exc:
        errors.append(exc)
    if len(errors) == 1 and isinstance(errors[0], BackupError):
        raise errors[0]
    if errors:
        detail = "; ".join(str(item) for item in errors)
        raise BackupError("RESTORE_STAGING_RECOVERY_FAILED", detail) from errors[0]
    return {
        "stage": "promotable-staging-abort",
        "restored": restored["restored"],
        "order": restored["order"],
        "maintenance_untouched": restored["maintenance_untouched"],
        "rebuilt": rebuild["rebuilt"],
        "images": rebuild["images"],
        "compose": rebuild["compose"],
        "recovery_compose": rebuild["recovery_compose"],
        "runtime": rebuild["runtime"],
        "promotable": str(promotable_root(authority_root)),
        "shared_latest_touched": False,
        "fence_tx_id": stored["tx_id"],
    }


def _claim_promotable_root(authority_root):
    """Atomically claim this attempt's staging directory; never rename another attempt's tree."""
    root = promotable_root(authority_root)
    if root.is_symlink():
        raise BackupError("UNSAFE_PATH", "promotable must not be a symlink")
    try:
        os.mkdir(root, 0o700)
    except FileExistsError:
        raise BackupError("STAGING_RESIDUE", "promotable already holds a previous staging attempt")
    os.chmod(root, 0o700)
    return True


def stage_promotable(
    docker,
    pg,
    authority_root,
    fence_state,
    tx_id,
    archive_path,
    *,
    payload_phase=None,
    admitted=None,
    project="mega2",
    apply_order=None,
    recover=True,
):
    """Unpack into `promotable`; any staging failure rolls the old generation back.

    `recover=False` leaves that rollback to the caller, so exactly one layer
    replays the PG preimage and recreates the containers.

    Extraction, the final identity checks and the optional `payload_phase`
    callback share one recovery boundary. A failure returns the persisted PG
    preimage, rebuilds the old generation and moves the failed staging tree
    aside before the original error is re-raised.
    """
    if apply_order is not None:
        raise BackupError(
            "RESTORE_APPLY_ORDER_OVERRIDE",
            "staging uses only the persisted restore fence apply_order",
        )
    stored = load_persisted_restore_fence(authority_root, tx_id, fence_state)
    claimed = _claim_promotable_root(authority_root)
    try:
        frozen = stored.get("admitted_archive")
        if frozen is not None and admitted is not None and any(
                frozen.get(field) != admitted.get(field) for field in ("sha256", "identity")):
            raise BackupError("ARCHIVE_IDENTITY_CHANGED", "staging admission differs from the fence")
        if frozen or admitted:
            _archive_still_admitted(archive_path, frozen or admitted)
        staged = extract_promotable(archive_path, authority_root, admitted=frozen or admitted)
        if payload_phase is not None:
            payload_phase(staged)
    except BaseException as staging_error:
        recovery_error = None
        try:
            if recover:
                abort_restore_staging(docker, pg, authority_root, fence_state, tx_id, project=project)
        except Exception as exc:
            recovery_error = exc
        try:
            if claimed:
                quarantine_failed_promotable(authority_root, tx_id)
        except Exception as exc:
            if recovery_error is None:
                recovery_error = exc
        if recovery_error is not None:
            raise staging_error from recovery_error
        raise
    return {"staged": staged, "aborted": False, "recovery": None}


if __name__ == "__main__":
    sys.exit(main())
