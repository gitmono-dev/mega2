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

# Closed until the card that opens the entry lands; the unlock card rebinds
# the matching flag, so every earlier snapshot keeps the refusal.
BACKUP_CLI_OPEN = False
BACKUP_VERIFY_CLI_OPEN = False


class BackupError(RuntimeError):
    """A backup refusal with a stable machine readable code."""

    def __init__(self, code, message=""):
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
        if not snapshot["repo_digests"]:
            raise _snapshot_incomplete("existing service %s has no repo_digests" % service)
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


def _explicit_digests(raw, metadata):
    if "repo_digests" in metadata:
        return metadata["repo_digests"]
    if "repo_digests" in raw:
        return raw["repo_digests"]
    if "RepoDigests" in raw:
        return raw["RepoDigests"]
    raise _snapshot_incomplete("missing repo_digests; an image lookup is required")


def service_snapshot(raw, metadata=None):
    """Normalize a complete Docker inspect record into the canonical 11 fields.

    The service name is ``com.docker.compose.service``. Container names such as
    ``mega2-mega2-1`` are not service identities. Recovery-only metadata may be
    supplied by the prepared-transaction builder. Direct conversion of a
    complete inspect record is accepted so callers can feed the result to
    ``manifest.snapshot_baseline``; persistence separately requires rollback
    metadata for services that actually exist.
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
        raise _snapshot_incomplete("missing State.Running for %s" % service)
    if not isinstance(restart_policy, str) or not restart_policy:
        raise _snapshot_incomplete("missing RestartPolicy.Name for %s" % service)
    if not isinstance(retry, int) or isinstance(retry, bool) or retry < 0:
        raise _snapshot_incomplete("missing RestartPolicy.MaximumRetryCount for %s" % service)
    digests = _explicit_digests(raw, metadata)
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
):
    """Build and fully validate a prepared transaction before persistence."""
    if not isinstance(tx_id, str) or _TX_ID_RE.fullmatch(tx_id) is None or ".." in tx_id:
        raise BackupError("FENCE_STATE_TX_INVALID", "tx_id must be a filename-safe token")
    metadata = service_metadata or {}
    services = {}
    for raw in containers:
        if isinstance(raw, dict) and all(field in raw for field in SERVICE_SNAPSHOT_FIELDS):
            meta = metadata.get(raw.get("service"), {})
        else:
            service_name = compose_service_name(raw)
            meta = metadata.get(service_name, {})
        snapshot = service_snapshot(raw, meta)
        if snapshot["service"] in services:
            raise _snapshot_incomplete("duplicate service snapshot: %s" % snapshot["service"])
        services[snapshot["service"]] = snapshot
    for service in sorted(set(expected_services) - set(services)):
        services[service] = absent_service_snapshot(service, metadata.get(service))
    document = {
        "schema": FENCE_SCHEMA,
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
    return {"backup": BACKUP_CLI_OPEN, "backup verify": BACKUP_VERIFY_CLI_OPEN}


def gate_refusal_code(entry):
    """Refusal code for a CLI entry that is still closed, else ``None``."""
    if entry == "backup":
        return None if BACKUP_CLI_OPEN else "BACKUP_NOT_YET_ENABLED"
    if entry == "backup verify":
        return None if BACKUP_VERIFY_CLI_OPEN else "BACKUP_VERIFY_NOT_YET_ENABLED"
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


def preflight_gate(manifest_path, authority_root=None, *, docker=None, project=None, op=BACKUP_OP):
    """Canonical (2): operation-indexed authority inspection, read-only.

    The operation/state decision is made before any Docker call. If it admits
    the operation and a driver was supplied, a second read-only inspection also
    verifies residual tags and both authority anchors. Authority failures never
    leak as a different exception family.
    """
    manifest = _manifest_module()
    try:
        info = manifest.inspect_local_write_authority(
            manifest_path,
            op,
            read_only=True,
            authority_root=authority_root,
            project=project,
        )
        if info.get("allowed"):
            if docker is None:
                raise BackupError(
                    "DOCKER_DRIVER_REQUIRED",
                    "canonical backup preflight requires a Docker driver for full authority inspection",
                )
            info = manifest.inspect_local_write_authority(
                manifest_path,
                op,
                read_only=True,
                docker=docker,
                authority_root=authority_root,
                project=project,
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
    "ELSE pg_get_userbyid(s.setrole) END, 'settings', s.setconfig, 'setdatabase', s.setdatabase) "
    "ORDER BY s.setdatabase, s.setrole) "
    "FROM pg_db_role_setting s WHERE s.setdatabase = d.oid OR s.setdatabase = 0), '[]'::jsonb) AS settings "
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
        row = databases[db]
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
):
    """Canonical (1)-(2): residual/authority gate and all read-only prechecks.

    `project` is forwarded to both authority inspections so a legacy or
    schema-0 site with a claim intent can be admitted. Adoption itself is
    Canonical (3) and does not run here. Prepared persistence is (4), and
    rollback tags plus rollback-compose-<tx_id>.yml are (5).
    """
    authority = preflight_gate(
        manifest_path, authority_root=authority_root, docker=docker, project=project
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


def _docker_run(docker, *args):
    """Call the authority driver with separate arguments, never one list."""
    return docker.run(*[str(part) for part in args])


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


def write_rollback_compose(authority_root, document):
    """Write the fixed `rollback-compose-<tx_id>.yml` before any stop; drift refuses."""
    validate_fence_state(document)
    tx_id = document["tx_id"]
    path = Path(authority_root) / (ROLLBACK_COMPOSE_PREFIX + tx_id + ".yml")
    payload = _rollback_compose_bytes(document)
    if os.path.lexists(path):
        existing = _read_private_regular(path)
        if existing != payload:
            raise BackupError("FENCE_COMPOSE_DRIFT", "existing rollback Compose differs: %s" % path)
        return path
    return publish_exclusive(path, payload)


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
        name: (state["running"] is False and state["restart_policy"] == "no" and state["status"] == "exited")
        for name, state in fields.items()
    }
    open_names = sorted(name for name, ok in locked.items() if not ok)
    if open_names:
        raise BackupError("BACKUP_BARRIER_OPEN", "stop barrier left open: %s" % ",".join(open_names))
    return {"fields": fields, "locked": locked, "open": open_names}


def main(argv=None):
    """Closed DL-19 script entry; every refusal uses the DL-42 exit code 78."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    entry = "backup verify" if arguments and arguments[0] in ("verify", "--trial-restore") else "backup"
    code = gate_refusal_code(entry) or "ROUTE_HANDLER_NOT_REGISTERED"
    refusal = BackupError(code, "%s entry is not wired in this snapshot" % entry)
    print(json.dumps(refusal.as_dict()), file=sys.stderr)
    return 78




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
    return docker.run(*args)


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
    """Read the service -> image map out of the fixed rollback compose file."""
    services = {}
    current = None
    for line in text.splitlines():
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


def render_rollback_compose(tx_id, fence_state, project):
    """Tag-only override: image is the rollback tag and pull_policy is never."""
    validate_tx_id(tx_id)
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


def _inspect_image_id(docker, ref):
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
        if _inspect_image_id(docker, tag) != snapshot.get("image_id"):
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
        acl[db] = _require_datacl(rows[0].get("datacl"))
    limits = {role: -1 for role in roles}
    return {
        "topology": "external",
        "mechanism": "revoke_connect",
        "lock_phase": "unmodified",
        "apply_order": order,
        "orig_managed_db_acl": acl,
        "orig_managed_db_settings": {db: [] for db in order},
        "orig_role_connlimits": limits,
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


def _restore_connlimits(pg, limits):
    statements = []
    for role in sorted(limits):
        sql = "ALTER ROLE %s CONNECTION LIMIT %d" % (quote_pg_ident(role), int(limits[role]))
        pg.execute(sql, ())
        statements.append(sql)
    return statements


def _pg_literal(value):
    if not isinstance(value, str):
        raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "setting value must be a string")
    return "'" + value.replace("'", "''") + "'"


def _restore_settings(pg, db, rows):
    statements = []
    for row in rows:
        role = row["role"]
        # setrole 0 is stored as ALL. Quoting it would name a role, not the default.
        target = "ALL" if role == "ALL" else quote_pg_ident(role)
        for item in row["settings"]:
            name, sep, value = item.partition("=")
            if not sep or not name:
                raise BackupError("EXTERNAL_PG_LOCK_STATE_INCOMPLETE", "setting row is malformed")
            literal = _pg_literal(value) if value else "''"
            # setdatabase is the database OID. Zero means the role-level default.
            if row["setdatabase"]:
                sql = "ALTER ROLE %s IN DATABASE %s SET %s TO %s" % (
                    target, quote_pg_ident(db), quote_pg_ident(name), literal,
                )
            else:
                sql = "ALTER ROLE %s SET %s TO %s" % (
                    target, quote_pg_ident(name), literal,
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
        if observation.get("status") != "exited" or observation.get("restart_policy") != "no":
            return False
    return True


def drain_external_pg_sessions(pg, managed_dbs, managed_roles, *, barrier, maintenance_db=None, services=None):
    """Drain only after a closed stop barrier. A false or null terminate is a refusal."""
    managed_dbs = list(managed_dbs)
    managed_roles = list(managed_roles)
    if maintenance_db and maintenance_db in set(managed_dbs):
        raise BackupError("EXTERNAL_PG_MAINTENANCE_SCOPE", "drain scope must exclude the maintenance database")
    if not managed_dbs or not managed_roles:
        raise BackupError("EXTERNAL_PG_DRAIN_INCOMPLETE", "drain scope is empty")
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
    """Restore the full preimage in reverse apply_order. Validate before SQL."""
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
            for sql in _restore_settings(pg, db, state["orig_managed_db_settings"][db]):
                statements.append(sql)
        for sql in _restore_connlimits(pg, state["orig_role_connlimits"]):
            statements.append(sql)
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
    pinned = parse_rollback_compose(text)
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

if __name__ == "__main__":
    sys.exit(main())
