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
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import secrets
import socket
import subprocess
import sys
import uuid
from contextlib import contextmanager, nullcontext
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
    "revoking",
    "revoke_pending",
    "fenced",
    "locked",
    "revoked",
    "disabled",
    "freezing_failed",
)

WRITE_DISABLED_CHALLENGE_STATES = ("fenced", "locked", "revoked", "disabled")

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
    "migrate_unfreeze": {"states": {"cutover-frozen", "freezing_failed"}, "grant": "none"},
    "migrate_unfreeze_revoke": {"states": {"migrated-out", "revoke_unfreezing"}, "grant": "required"},
    "migrate_authorize_cutover": {"states": {"cutover-frozen", "migrated-out"}, "grant": "any"},
    "migrate_prepare_target": {"states": {"clean", "active", "REVOKED"}, "grant": "any"},
    "migrate_import_cutover": {
        "states": {"clean", "active", "PENDING", "committing", "COMMITTED", "REVOKED"},
        "grant": "any",
    },
    "migrate_revoke_cutover": {"states": {"PENDING"}, "grant": "none"},
    "migrate_import_drill": {"states": {"clean", "active", "cutover_committed"}, "grant": "any"},
    "migrate_drill_cleanup": {"states": CHALLENGE_STATES, "grant": "any"},
    "wipe": {"states": frozenset({"clean", "active", "cutover_committed", "REVOKED"}), "grant": "none"},
    "test": {"states": WRITE_AUTHORITY_STATES, "grant": "none"},
}

FENCE_SUFFIX = "-fence-state.json"
FENCE_BY_OP = {
    "backup": "backup-fence-state.json",
    "update": "update-fence-state.json",
    "restore": "restore-fence-state.json",
}
PRE_FREEZE_FENCE = "pre_freeze_state.json"
PRE_FREEZE_WRITER_OPS = frozenset({"migrate_export"})
PRE_FREEZE_RECOVERY_OPS = frozenset({"migrate_unfreeze", "migrate_unfreeze_revoke"})
# Authorization may hold the export fence but must never acquire recovery rights.
PRE_FREEZE_HOLDER_OPS = frozenset({"migrate_authorize_cutover"})
BARRIER_PHASES = frozenset(
    {
        "stop_barrier_started",
        "fencing_services_and_db",
        "backup_ready",
        "stage_a_clone",
        "stage_b_mutating",
    }
)
PRE_BARRIER_PHASES = frozenset({"prepared", "updating_intent"})
SNAPSHOT_RECOVERY_PHASES = frozenset(
    {
        "stop_barrier_started",
        "fencing_services_and_db",
        "backup_ready",
        "stage_a_clone",
    }
)
RESTART_POLICIES = frozenset({"no", "always", "unless-stopped", "on-failure"})
OWNER_PID_MAX = 2**31 - 1

CREDENTIAL_KEY_RE = re.compile(
    r"(?i)(password|passwd|(?:^|_)pass$|pwd|pgpass|secret|token|passphrase|api[_-]?key|private[_-]?key|access[_-]?key)"
)
DSN_CREDENTIAL_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9+.-]*://(?:[^\s/@]*:[^\s@]+@|[^\s/?#]*\?[^\s]*password=)"
)
LIBPQ_PASSWORD_RE = re.compile(r"(?i)(?:^|[\s])password\s*=\s*\S+")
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
    """Use F_FULLFSYNC when supported, falling back only when it is unavailable."""
    if hasattr(fcntl, "F_FULLFSYNC"):
        try:
            fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            return
        except OSError as exc:
            if exc.errno not in (errno.ENOTSUP, errno.ENOSYS):
                raise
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


def _stat_path(path, *, follow_symlinks=True):
    """Stat path, falling back to dir_fd lookup when full path hits ENAMETOOLONG."""
    p = Path(path)
    try:
        return os.stat(str(p)) if follow_symlinks else os.lstat(str(p))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None
        if exc.errno != errno.ENAMETOOLONG:
            raise
        try:
            dfd = os.open(str(p.parent), os.O_RDONLY | os.O_DIRECTORY)
        except OSError as dir_exc:
            if dir_exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG, errno.ELOOP):
                return None
            raise
        try:
            return os.stat(p.name, dir_fd=dfd, follow_symlinks=follow_symlinks)
        except OSError as leaf_exc:
            if leaf_exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ENAMETOOLONG):
                return None
            raise
        finally:
            os.close(dfd)


def _read_text_utf8(path):
    """Read UTF-8 text, falling back to dir_fd open when full path hits ENAMETOOLONG."""
    p = Path(path)
    try:
        return p.read_text(encoding="utf-8")
    except OSError as exc:
        if exc.errno != errno.ENAMETOOLONG:
            raise
        dfd = os.open(str(p.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            fd = os.open(p.name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dfd)
        finally:
            os.close(dfd)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            return handle.read()


def manifest_sync_pending(manifest_file):
    return _stat_path(pending_sync_path(manifest_file), follow_symlinks=True) is not None


def _write_private_file(path, payload, mode=0o600):
    path = Path(path)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
        handle.flush()
        _full_fsync(handle.fileno())
    os.chmod(str(path), mode)
    return path


def _write_pending_marker(manifest_file, fsync_parent=fsync_dir, intent=None):
    marker = pending_sync_path(manifest_file)
    document = {"target": str(manifest_file), "pid": os.getpid()}
    if intent:
        document.update(intent)
    payload = json.dumps(document, sort_keys=True).encode("utf-8") + b"\n"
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


class ManifestSyncError(RuntimeError):
    """Durability not yet proven; the intent marker stays for recovery."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


MANIFEST_VERSION = SCHEMA_VERSION
MANIFEST_MODE = 0o600
SYNC_MARKER_SUFFIX = ".sync-pending"


def read_pending_marker(manifest_file):
    """Return the pending-marker object, or None when the marker is absent or unreadable."""
    marker = pending_sync_path(manifest_file)
    if not marker.is_file() or marker.is_symlink():
        return None
    try:
        document = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return document if isinstance(document, dict) else None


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


def _durable_write(path, payload, mode=0o600, fsync_parent=fsync_dir, replace=None):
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
        try:
            (replace or os.replace)(str(tmp), str(path))
        except OSError as exc:
            # A replace hook can publish the inode and then report an error.
            # The old destination alone is never evidence of publication.
            if not os.path.lexists(tmp):
                raise _DirSyncError("replacement outcome uncertain") from exc
            raise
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


def sync_manifest_durable(manifest_file, manifest=None, *, fsync_parent=None, dir_sync=None, now=None, ownership_guard=None, replace=None, pending_intent=None):
    """Atomically persist a 0600 manifest with parent directory fsync.

    With ``manifest=None`` the existing file is re-synced (file and parent
    directory) and the pending marker is cleared, completing a durable write
    whose directory sync failed before a restart. A pre-replace interruption
    leaves no committed manifest; reconcile then sweeps stale temps and clears
    the uncommitted marker so Prefix 0a can resume.
    """
    path = Path(manifest_file)
    if fsync_parent is None:
        fsync_parent = dir_sync or fsync_dir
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
    # The migration writer stages legacy manifest_version records without a
    # schema_version. Do not silently turn them into incomplete v1 records.
    legacy = candidate.get("schema_version") is None and candidate.get("manifest_version") == MANIFEST_VERSION
    if legacy:
        previous = load_manifest(path)
        if (not previous or previous.get("schema_version") is not None
                or previous.get("manifest_version") != MANIFEST_VERSION
                or any(previous.get(key) != candidate.get(key) for key in ("project", "deployment_id"))
                or any(not _same_root(doc.get("authority_root", path.parent), path.parent)
                       for doc in (previous, candidate))):
            raise AuthorityError("AUTHORITY_CONFLICT", "legacy manifest identity does not match the existing deployment")
    else:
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
    # The legacy migration writer can supply the next transaction itself.
    # An unchanged forward-state replay must use the reconciliation branch,
    # never republish or consume a transaction on behalf of the caller.
    if legacy and candidate == previous:
        raise AuthorityError("MANIFEST_STALE", "use manifest reconciliation for an unchanged legacy record")
    if legacy and durable_tx is not None and current_tx > durable_tx + 1:
        raise AuthorityError("MANIFEST_STALE", "legacy manifest transaction skips the next generation")
    candidate["authority_tx_id"] = (durable_tx if durable_tx is not None else current_tx) + 1
    candidate["updated_at"] = utc_now(now)
    validate_manifest(candidate)
    payload = (json.dumps(candidate, sort_keys=True, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    # dir_sync is the publication barrier supplied by generation callers.
    # Their durable intent must reach disk before the replace is attempted.
    marker_sync = fsync_dir if dir_sync is not None else fsync_parent
    _write_pending_marker(path, fsync_parent=marker_sync, intent=pending_intent)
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
        _durable_write(path, payload, mode=0o600, fsync_parent=fsync_parent, replace=replace)
    except _DirSyncError as exc:
        raise AuthorityError("MANIFEST_DIR_SYNC_PENDING", f"parent directory sync failed after replace: {exc}")
    except OSError as exc:
        if pending_intent is not None:
            # Generation recovery compares this intent with the on-disk
            # generation. Do not misreport the old generation as committed.
            raise ManifestSyncError("MANIFEST_REPLACE_FAILED", str(exc)) from exc
        _remove_pending_marker(path, fsync_parent)
        # The updater has already persisted its writes-open fence. Signal a
        # failed commit to its recovery handler, without claiming publication.
        if candidate.get("writes_open_tx") and candidate.get("writes_open_unlocked") is False:
            raise ManifestSyncError("MANIFEST_REPLACE_FAILED", str(exc)) from exc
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
            # A post-deploy result has a numeric pass counter, not a password.
            pass_count = (
                name == "pass" and type(item) is int and item >= 0
                and re.fullmatch(r"(?:\$|manifest)\.tests(?:\.history\[\d+\])?\.counts", pointer)
            )
            if not pass_count and CREDENTIAL_KEY_RE.search(name):
                hits.append(child)
            hits.extend(find_plaintext_credentials(item, child))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            hits.extend(find_plaintext_credentials(item, f"{pointer}[{index}]"))
    elif isinstance(value, str):
        if (
            DSN_CREDENTIAL_RE.search(value)
            or BEARER_RE.search(value)
            or FLAG_PASSWORD_RE.search(value)
            or LIBPQ_PASSWORD_RE.search(value)
            or URL_QUERY_PASSWORD_RE.search(value)
        ):
            hits.append(pointer)
        else:
            for match in CREDENTIAL_ASSIGN_RE.finditer(value):
                if CREDENTIAL_KEY_RE.search(match.group(1)):
                    hits.append(pointer)
                    break
    return hits


def reject_secrets(node, trail="manifest"):
    """Refuse plaintext credentials in a manifest document."""
    hits = find_plaintext_credentials(node, trail)
    if hits:
        raise AuthorityError(
            "MANIFEST_SECRET",
            "authority manifest must not contain plaintext credentials: " + ", ".join(sorted(hits)),
        )
    return True


CUTOVER_BINDING_SECTION = "cutover_binding"
CUTOVER_BINDING_HISTORY_SECTION = "cutover_binding_history"
CUTOVER_BINDING_FIELDS = (
    "grant_tx_id",
    "issued_at_utc",
    "expires_at_utc",
    "receipt_sha256",
    "promotable_id",
)


def retire_cutover_binding(staged):
    """Move a persisted binding into `cutover_binding_history` in the same write.

    Shared by `--reprepare` and by the `REVOKED -> clean` exits (`--abandon`,
    `wipe --confirm-wipe`): a fresh prepare must not inherit the previous
    challenge's 5-tuple, or the first acceptance of the new grant is judged
    against a revoked one.
    """
    previous = (staged or {}).get(CUTOVER_BINDING_SECTION)
    if previous:
        history = list((staged or {}).get(CUTOVER_BINDING_HISTORY_SECTION) or [])
        history.append(previous)
        staged[CUTOVER_BINDING_HISTORY_SECTION] = history
    staged[CUTOVER_BINDING_SECTION] = None
    return staged


def validate_cutover_binding(value, pointer="cutover_binding", *, allow_null=True):
    """A persisted binding is either explicitly null or a non-empty object.

    The structural check only: an empty object or a non-object is corrupt. Older
    records carry a smaller shape, so `migrator.stored_cutover_binding()` is the
    layer that requires the complete five-field tuple before a first acceptance.
    """
    if value is None:
        if allow_null:
            return None
        raise AuthorityError("MANIFEST_CORRUPT", f"{pointer} must be an object")
    if not isinstance(value, dict):
        raise AuthorityError("MANIFEST_CORRUPT", f"{pointer} must be an object or null")
    if not value:
        raise AuthorityError("MANIFEST_CORRUPT", f"{pointer} must not be an empty object")
    return value


def validate_manifest(manifest):
    if not isinstance(manifest, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "manifest must be an object")
    legacy = manifest.get("schema_version") is None and manifest.get("manifest_version") is not None
    if not legacy and manifest.get("schema_version") != SCHEMA_VERSION:
        raise AuthorityError("MANIFEST_CORRUPT", "unsupported manifest schema_version")
    required = ("deployment_id", "project") if legacy else ("deployment_id", "project", "authority_root")
    for key in required:
        value = manifest.get(key)
        if not isinstance(value, str) or not value:
            raise AuthorityError("MANIFEST_CORRUPT", f"missing {key}")
    generation = manifest.get("generation", 0)
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
        raise AuthorityError("MANIFEST_CORRUPT", "generation must be a non-negative integer")
    tx = manifest.get("authority_tx_id", 0)
    if not isinstance(tx, int) or isinstance(tx, bool) or tx < 0:
        raise AuthorityError("MANIFEST_CORRUPT", "authority_tx_id must be a non-negative integer")
    state = manifest.get("challenge_state", "clean")
    if state not in CHALLENGE_STATES:
        raise AuthorityError("MANIFEST_CORRUPT", f"unknown challenge_state {state!r}")
    grant = manifest.get("active_grant")
    if grant is not None and not isinstance(grant, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "active_grant must be an object or null")
    validate_cutover_binding(manifest.get("cutover_binding"))
    history = manifest.get("cutover_binding_history")
    if history is not None:
        if not isinstance(history, list):
            raise AuthorityError("MANIFEST_CORRUPT", "cutover_binding_history must be a list")
        for index, entry in enumerate(history):
            validate_cutover_binding(entry, f"cutover_binding_history[{index}]", allow_null=False)
    hits = find_plaintext_credentials(manifest)
    if hits:
        raise AuthorityError(
            "MANIFEST_PLAINTEXT_CREDENTIAL",
            "authority manifest must not contain plaintext credentials: " + ", ".join(sorted(hits)),
        )
    # Compact v1 restore and pin records omit explicit null grants.
    # Only clean records without the full authority envelope use this form.
    compact_clean = state == "clean" and not any(
        key in manifest for key in ("maintenance_fence", "created_at", "cutover_binding", "target_prepare")
    )
    if not legacy and ("env" in manifest or "challenge_state" not in manifest
                       or ("active_grant" not in manifest and not compact_clean)):
        raise AuthorityError("MANIFEST_CORRUPT", "invalid manifest environment or missing authority decision fields")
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
    lst = _stat_path(path, follow_symlinks=False)
    if lst is None:
        return None
    if stat.S_ISLNK(lst.st_mode):
        raise AuthorityError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    try:
        data = json.loads(_read_text_utf8(path))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthorityError("MANIFEST_CORRUPT", str(exc))
    return validate_manifest(data)


# ---------------------------------------------------------------------------
# Docker CLI adapter
# ---------------------------------------------------------------------------


class DockerClient:
    """Thin docker CLI adapter. Tests inject an object exposing ``run``."""

    def __init__(self, environ=None):
        self.environ = None if environ is None else dict(environ)

    def run(self, *args):
        try:
            proc = subprocess.run(
                ["docker", *[str(a) for a in args]],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL, env=self.environ,
            )
        except OSError as exc:
            raise AuthorityError(
                "DAEMON_UNREACHABLE",
                f"Docker daemon is unreachable: {exc}",
            )
        return proc.returncode, proc.stdout, proc.stderr


REAL_DOCKER_CLIENT = DockerClient


DAEMON_ERROR_MARKERS = (
    "cannot connect to the docker daemon",
    "is the docker daemon running",
    "error during connect",
    "dial unix",
    "connection refused",
    "connection reset", "deadline exceeded", "i/o timeout", "timed out",
    "failed to connect to the docker api", "tls: failed to verify", "broken pipe", "unexpected eof",
)


def is_daemon_error(stderr):
    text = (stderr or "").lower()
    return any(marker in text for marker in DAEMON_ERROR_MARKERS)


def is_positive_absence(stderr):
    text = (stderr or "").lower()
    return any(marker in text for marker in ABSENCE_MARKERS)


def _check_rc(rc, out, err, action):
    if rc == 0:
        return
    if is_daemon_error(err):
        raise AuthorityError("DAEMON_UNREACHABLE", f"{action}: Docker daemon is unreachable: {(err or out).strip()}")
    if action.startswith("image pull "):
        raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", f"{action} failed: {(err or out).strip()}")
    raise AuthorityError("DOCKER_COMMAND_FAILED", f"{action} failed: {(err or out).strip()}")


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
    raise AuthorityError("DAEMON_UNREACHABLE", f"{action}: Docker daemon is unreachable: {(err or out).strip()}")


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
    for key, value in expected.items():
        actual = labels.get(key)
        if key == LABEL_AUTHORITY_ROOT:
            if not _same_root(actual, value):
                return False
        elif str(actual) != str(value):
            return False
    return True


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


def parse_owner_pid(raw_pid):
    """Return a positive owner PID, or raise when the label cannot prove identity."""
    if isinstance(raw_pid, bool) or raw_pid in (None, ""):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock owner pid label is missing")
    if isinstance(raw_pid, int):
        pid = raw_pid
    elif isinstance(raw_pid, str) and raw_pid.isdigit():
        pid = int(raw_pid)
    else:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock owner pid label is not a positive integer")
    if pid < 1 or pid > OWNER_PID_MAX:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock owner pid label is out of range")
    return pid


def process_lost(labels, owner, probe=None):
    """True only when kernel evidence proves the recorded lock owner exited."""
    probe = probe or process_state
    recorded_boot = labels.get(LABEL_OWNER_BOOT) or ""
    current_boot = str(owner.get("boot_id") or "")
    if recorded_boot and current_boot and recorded_boot != current_boot:
        machine = labels.get("com.mega2.owner_machine_id")
        return bool(machine and machine == owner.get("machine_id"))
    try:
        pid = parse_owner_pid(labels.get(LABEL_OWNER_PID))
    except AuthorityError:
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


def host_identity():
    host_id = ""
    boot_id = ""
    boot = Path("/proc/sys/kernel/random/boot_id")
    if boot.exists():
        try:
            boot_id = boot.read_text(encoding="utf-8").strip()
        except OSError:
            boot_id = ""
    if not boot_id:
        proc = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], capture_output=True, text=True)
        if proc.returncode == 0:
            boot_id = proc.stdout.strip()
    node = Path("/etc/hostname")
    if node.exists():
        try:
            host_id = node.read_text(encoding="utf-8").strip()
        except OSError:
            host_id = ""
    if not host_id:
        host_id = socket.gethostname()
    return {"host_id": host_id, "boot_id": boot_id}


def current_owner(authority_root):
    identity = host_identity()
    exists, starttime = process_state(os.getpid())
    if not exists or starttime is None:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "cannot establish the local lock owner identity")
    identity["pid"] = os.getpid()
    identity["pid_starttime"] = str(starttime)
    identity["authority_root"] = str(authority_root)
    return identity


def lock_owner_is_local(labels, owner):
    recorded_boot = str(labels.get(LABEL_OWNER_BOOT) or "")
    current_boot = str(owner.get("boot_id") or "")
    if recorded_boot and current_boot and recorded_boot == current_boot:
        return True
    machine = labels.get("com.mega2.owner_machine_id")
    return bool(machine and machine == owner.get("machine_id"))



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


def _pull_anchor(docker, ref):
    repo, tag, digest = _split_ref(ref)
    if not digest:
        digest = resolve_remote_digest(DockerCliRegistry(docker), repo, resolve_daemon_platform(docker), tag)
    target = f"{repo}@sha256:{digest}"
    rc, out, err = docker.run("image", "pull", target)
    _check_rc(rc, out, err, f"image pull {target}")
    return target


def resolve_anchor_image(project, docker, *, explicit=None, deploy_images=None, allow_pull=True):
    """Ordered anchor image resolution: explicit, mega2-auth-*, nginx, redis, postgres, mega2."""
    images = dict(DEFAULT_DEPLOY_IMAGES)
    if deploy_images:
        images.update(deploy_images)
    if explicit:
        if inspect_image(docker, explicit) is None:
            if not allow_pull:
                raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", f"anchor image {explicit} is not present locally")
            explicit = _pull_anchor(docker, explicit)
        if not supports_posix_shell(docker, explicit):
            raise AuthorityError("ANCHOR_IMAGE_UNSUPPORTED", f"anchor image {explicit} lacks /bin/sh and sleep")
        return explicit
    auth_ctr = inspect_object(docker, f"{AUTH_NAME_PREFIX}{project}")
    if auth_ctr is not None:
        image_id = container_image_id(auth_ctr)
        if image_id and supports_posix_shell(docker, image_id):
            return image_id
    unsupported = []
    for role in ANCHOR_ROLE_ORDER:
        ref = images.get(role)
        if not ref:
            continue
        if inspect_image(docker, ref) is None:
            continue
        if supports_posix_shell(docker, ref):
            return ref
        unsupported.append(ref)
    if allow_pull and not unsupported:
        target = images.get("mega2")
        if target:
            target = _pull_anchor(docker, target)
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
            try:
                parse_owner_pid(labels.get(LABEL_OWNER_PID))
            except AuthorityError:
                raise AuthorityError("LOCK_IDENTITY_MISMATCH", f"lock {name} owner pid label is invalid")
            if not lock_owner_is_local(labels, owner):
                raise AuthorityError(
                    "LOCK_REMOTE",
                    f"lock {name} is owned by another host; release it only after verifying the owner exited",
                )
            if not process_lost(labels, owner, probe):
                raise AuthorityError("LOCK_HELD", f"lock {name} is held by a live or stopped local process")
            old_id = str(existing.get("Id") or "")
            if not CONTAINER_ID_RE.fullmatch(old_id):
                raise AuthorityError("LOCK_IDENTITY_MISMATCH", "existing lock container id is not a 64-hex id")
            old_token = labels.get(LABEL_LOCK_TOKEN)
            if (not isinstance(old_token, str) or not LOCK_TOKEN_RE.fullmatch(old_token)
                    or container_name(existing) != name
                    or not _same_root(labels.get(LABEL_LOCK_ROOT), authority_root)):
                raise AuthorityError("LOCK_IDENTITY_MISMATCH", "stale lock identity is incomplete or inconsistent")
            confirmed = inspect_object(docker, old_id)
            if (not confirmed or confirmed.get("Id") != old_id or container_name(confirmed) != name
                    or container_labels(confirmed) != labels):
                raise AuthorityError("LOCK_IDENTITY_MISMATCH", "stale lock identity changed before removal")
            if not process_lost(labels, owner, probe):
                raise AuthorityError("LOCK_HELD", "stale lock owner is no longer proven lost")
            rc, out, err = docker.run("rm", "-f", old_id)
            _check_rc(rc, out, err, f"remove stale lock {old_id}")
        rc, out, err = docker.run(*lock_run_argv(name, token, anchor_image, owner))
        if rc != 0:
            last_error = (err or out).strip()
            lowered = last_error.lower()
            if "already in use" in lowered or "is already in use by container" in lowered:
                continue
            raise AuthorityError("DAEMON_UNREACHABLE", f"lock create failed: {last_error}")
        cid = out.strip().splitlines()[-1].strip() if out.strip() else ""
        if not CONTAINER_ID_RE.match(cid):
            raise AuthorityError("LOCK_IDENTITY_MISMATCH", "docker run did not return a 64-hex container id")
        _verify_lock_container(docker, cid, token, expected_name=name)
        return LockHandle(name, cid, token, project, authority_root)
    raise AuthorityError("LOCK_CREATE_FAILED", f"could not create lock container {name}: {last_error or 'unknown error'}")


def release_lock(handle, docker):
    """Release the lock container by exact 64-hex id after identity re-check."""
    if not CONTAINER_ID_RE.match(handle.cid or ""):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "refusing to release a non 64-hex lock id")
    container = inspect_object(docker, handle.cid)
    if container is None:
        return False
    if container.get("Id") != handle.cid or container_name(container) != handle.name:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container id mismatch during release")
    if container_labels(container).get(LABEL_LOCK_TOKEN) != handle.token:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock token mismatch during release; container kept")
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
    if scope.get("authority_schema") != 0:
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker is not authority_schema 0")
    if scope.get("project") != project:
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker project mismatch")
    if not _same_root(scope.get("authority_root"), Path(authority_root)):
        raise AuthorityError("AUTHORITY_CONFLICT", "scope marker authority_root mismatch")
    retained = scope.get("retained_binds", [])
    if not isinstance(scope.get("binds"), list) or not isinstance(retained, list):
        raise AuthorityError("AUTHORITY_CONFLICT", "scope binds must be a list")
    binds = scope["binds"] + retained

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
        if not _lexists(marker) and not _dir_writable(bind_parent):
            # DL-06 stores the inode proof in scope alone for read-only parents.
            continue
        if not _is_regular_file(marker):
            raise AuthorityError("AUTHORITY_CONFLICT", f"missing bind owner marker {marker}")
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
        if not _same_root(owner_root, authority_root):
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


def _start_auth_container(docker, container, *, project, deployment_id, authority_root, ownership_guard=None):
    cid = _auth_container_conforms(
        container, project=project, deployment_id=deployment_id, authority_root=authority_root
    )
    observed = inspect_object(docker, cid)
    if observed is None or observed.get("Id") != cid:
        raise AuthorityError("AUTHORITY_CONFLICT", "authority container id changed before start")
    _auth_container_conforms(
        observed, project=project, deployment_id=deployment_id, authority_root=authority_root
    )
    if ownership_guard:
        ownership_guard()
    rc, out, err = docker.run("start", cid)
    _check_rc(rc, out, err, "start authority container")
    refreshed = inspect_object(docker, cid)
    if refreshed is None or refreshed.get("Id") != cid or not container_running(refreshed):
        if ownership_guard:
            ownership_guard()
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
            volume_name = f"{AUTH_NAME_PREFIX}{project}"
            commands = [f"docker compose -p {project} ps -a", f"docker volume inspect {volume_name}"]
            if auth_ctr is not None:
                cid = str(auth_ctr.get("Id") or AUTH_NAME_PREFIX + project)
                commands.append(f"docker rm -f {cid}")
            commands.append(f"docker volume rm {volume_name}")
            raise AuthorityError(
                "AUTHORITY_UNPROVEN_VOLUME",
                "unlabelled mega2-auth volume present during claiming; keep it intact. "
                "Read-only check and manual recovery: " + "; ".join(commands),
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
    state = manifest.get("challenge_state") or "clean"
    grant = manifest.get("active_grant")
    if op == "migrate_import_cutover" and state == "REVOKED":
        return False, "TARGET_REVOKED"
    if op == "migrate_unfreeze_revoke":
        if state == "migrated-out" and grant is not None:
            return True, None
        if state == "revoke_unfreezing" and grant is not None:
            consumed = manifest.get("consumed_revoke_commit")
            if consumed is None and isinstance(grant, dict):
                consumed = grant.get("consumed_revoke_commit")
            if supplied_revoke_commit is not None and str(consumed or "") == str(supplied_revoke_commit):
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
        if is_daemon_error(blob):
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
    return not _same_root(anchored, authority_root)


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
    expected_tx=None,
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
        return _deny({"op": op, "read_only": True, "state": None, "project": project,
                      "authority_root": str(authority_root)}, exc.code, exc.message)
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
    if manifest is not None and not isinstance(manifest, dict):
        canonical = Path(str(root)) / MANIFEST_NAME
        given = Path(str(manifest))
        if given.name != MANIFEST_NAME or given.expanduser().absolute() != canonical.expanduser().absolute():
            return _deny(info, "AUTHORITY_CONFLICT", "manifest path is not the canonical authority manifest")
    if op in ORDINARY_WRITE_OPS or op in ("migrate_export", "migrate_authorize_cutover", "migrate_unfreeze"):
        try:
            foreign = foreign_active_grant(project, root, docker=docker)
        except AuthorityError as exc:
            if doc is None and docker is not None and exc.code == "AUTHORITY_STATE_BLOCKED":
                # Give precise recovery guidance for ambiguous claim prefixes.
                # Never turn a failed grant inspection into permission to write.
                try:
                    intent = read_claim_intent(root)
                    if intent and intent.get("project") == project and _same_root(intent.get("authority_root"), root):
                        detect_claim_phase(intent, docker, project, intent.get("deployment_id"), intent["authority_root"])
                    elif not intent:
                        ctr, vol = auth_names(project)
                        if inspect_object(docker, ctr) is not None or inspect_volume(docker, vol) is not None:
                            return _deny(info, "AUTHORITY_CONFLICT", "authority anchors exist without manifest or intent")
                except AuthorityError as conflict:
                    return _deny(info, conflict.code, conflict.message)
            return _deny(info, exc.code, exc.message)
        if foreign is not None:
            code = "AUTHORITY_CONFLICT" if op == "migrate_authorize_cutover" else "AUTHORITY_STATE_BLOCKED"
            return _deny(
                info,
                code,
                "active_grant in %s locks %s for project %s" % (foreign["authority_root"], op, project),
            )
    if op not in READ_ONLY_OPS and manifest_sync_pending(manifest_path(root)):
        return _deny(
            info,
            "MANIFEST_DIR_SYNC_REQUIRED",
            "parent directory sync failed after os.replace; reconcile with sync_manifest_durable first",
        )
    if op not in READ_ONLY_OPS and docker is None:
        return _deny(info, "DAEMON_UNREACHABLE", "write operations require Docker evidence")
    # A frozen source already completed export admission. Its freeze fence
    # is expected, but a second export is forbidden by the manifest state.
    if op == "migrate_export" and doc is not None and doc.get("challenge_state") == "cutover-frozen":
        return _deny(info, "AUTHORITY_STATE_BLOCKED", "challenge_state=cutover-frozen forbids migrate_export")
    if op not in READ_ONLY_OPS and op != "authority_unlock":
        try:
            residual = residual_fence_state(root, op, docker=docker, project=project, expected_tx=expected_tx)
        except AuthorityError as exc:
            return _deny(info, exc.code, exc.message)
        if residual:
            return _deny(info, "RESIDUAL_FENCE_STATE", "residual fence state blocks this entry")
    if doc is not None:
        validate_manifest(doc)
        if doc.get("project") != project:
            return _deny(info, "AUTHORITY_CONFLICT", "manifest project mismatch")
        if doc.get("authority_root") and not _same_root(doc.get("authority_root"), root):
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
                # Legacy migration records bind the root through the canonical
                # manifest location. Both Docker and local evidence must agree.
                recorded_root = doc.get("authority_root", str(root))
                verify_anchors(docker, project, doc["deployment_id"], recorded_root)
                _assert_business_ownership(docker, project, root)
                if op != "authority_repair":
                    verify_local_authority_record(
                        doc["deployment_id"],
                        project,
                        recorded_root,
                        environ=environ,
                        deploy_dir=deploy_dir,
                    )
            except AuthorityError as exc:
                return _deny(info, exc.code, exc.message)
        challenge = str(doc.get("challenge_state") or "clean")
        if op == "update" and challenge in WRITE_DISABLED_CHALLENGE_STATES:
            info["state"] = "v1_ready"
            info["manifest"] = doc
            return _deny(
                info,
                "WRITE_AUTHORITY_FENCED",
                "challenge_state=%s forbids %s" % (challenge, op),
            )
        allowed, code = _op_state_allowed(doc, op, supplied_revoke_commit)
        info["state"] = "v1_ready"
        info["manifest"] = doc
        if not allowed:
            challenge_now = str(doc.get("challenge_state") or "clean")
            if op.startswith("migrate_") or op == "show_grant_pubkey":
                if code == "TARGET_REVOKED":
                    return _deny(info, code, "the target challenge is REVOKED; reprepare before importing")
                return _deny(
                    info,
                    "AUTHORITY_STATE_BLOCKED",
                    "challenge_state=%s forbids %s" % (challenge_now, op),
                )
            if op in ("deploy", "start", "rebuild", "backup", "restore", "update") and (
                challenge_now in (
                    "PENDING", "REVOKED", "committing", "COMMITTED", "migrated-out", "revoke_unfreezing",
                )
                or doc.get("active_grant") not in (None, "", {})
                or (challenge_now == "cutover_committed" and doc.get("active_grant") not in (None, "", {}))
            ):
                return _deny(
                    info,
                    "AUTHORITY_STATE_BLOCKED",
                    "challenge_state=%s forbids %s" % (challenge_now, op),
                )
            return _deny(info, code, "operation is blocked by the current challenge state")
        info["allowed"] = True
        return info
    intent = read_claim_intent(root)
    if intent is not None:
        if not _same_root(intent.get("authority_root"), root):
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


def ensure_authority_root(root):
    path = Path(root)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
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
    if not isinstance(data, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "invalid local authority record")
    expected_volume = f"{AUTH_NAME_PREFIX}{project}"
    if (
        data.get("deployment_id") != str(deployment_id)
        or data.get("project") != str(project)
        or not _same_root(data.get("authority_root"), authority_root)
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
        db_restore=None,
        allow_pull=None,
        live_probe=None,
        precommit=None,
    ):
        self.live_probe = live_probe
        self.precommit = precommit
        self.op = op
        self.project = project
        self.docker = docker if docker is not None else DockerClient()
        self.environ = environ
        self.anchor_image = anchor_image
        self.owner = owner
        self.deploy_dir = deploy_dir
        self.deploy_images = deploy_images
        self.db_restore = db_restore
        self.allow_pull = allow_pull
        if authority_root is not None:
            self.root = canonical_authority_root(authority_root)
        else:
            self.root = canonical_authority_root(authority_root_for(project, environ, deploy_dir=deploy_dir))
        self.handle = None
        self.lock_fd = None
        self.info = None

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

    def __enter__(self):
        try:
            # Create a missing root so the project flock has a directory, but do
            # not chmod an existing root until residual and authority checks pass.
            if not self.root.exists():
                rc, version, err = self.docker.run("version", "--format", "{{.Server.Version}}")
                if rc or not version.strip():
                    raise AuthorityError("DAEMON_UNREACHABLE", err or "Docker server version unavailable")
                ensure_authority_root(self.root)
            elif not self.root.is_dir():
                raise AuthorityError("AUTHORITY_CONFLICT", "authority root is not a directory")
            manifest_file = manifest_path(self.root)
            allow_pull = (self.op == "deploy" and not manifest_file.exists()) if self.allow_pull is None else bool(self.allow_pull)
            env = os.environ if self.environ is None else self.environ
            if any(env.get(key) == "never" for key in ("MEGA2_DEPLOY_PULL_POLICY", "DL_PULL_POLICY", "DEPLOY_PULL_POLICY")):
                allow_pull = False
            image = self.anchor_image or resolve_anchor_image(
                self.project,
                self.docker,
                deploy_images=self.deploy_images,
                allow_pull=allow_pull,
            )
            owner = self.owner or current_owner(self.root)
            # Plan:279: daemon lock first, then the project flock.
            self.handle = acquire_lock(self.project, self.root, self.docker, image, owner)
            lock_path = self.root / PROJECT_LOCK_NAME
            self.lock_fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX)
            self._ownership_guard()
            # Residual detection runs under both locks before pending reconcile.
            entry_fence_guard(self.root, self.op, docker=self.docker, project=self.project)
            if manifest_sync_pending(manifest_file) or not manifest_file.exists():
                sync_manifest_durable(manifest_file, ownership_guard=self._ownership_guard)
            doc = load_manifest(manifest_file)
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
            self._ownership_guard()
            if self.precommit is not None:
                self.precommit(self.info)
                self._ownership_guard()
            if own_fence_present(self.root, self.op, project=self.project):
                resume_fence_reentry(
                    self.root,
                    self.op,
                    self.docker,
                    self.project,
                    db_restore=self.db_restore,
                    ownership_guard=self._ownership_guard,
                )
            ensure_authority_root(self.root)
            commit_local_write_authority_adoption(
                self.info,
                self.docker,
                anchor_image=image,
                deploy_images=self.deploy_images,
                environ=self.environ,
                deploy_dir=self.deploy_dir,
                ownership_guard=self._ownership_guard,
            )
            self._ownership_guard()
            return self
        except Exception as exc:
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
    st = _stat_path(manifest_file, follow_symlinks=True)
    if st is None or not stat.S_ISREG(st.st_mode):
        lst = _stat_path(manifest_file, follow_symlinks=False)
        if lst is not None and stat.S_ISLNK(lst.st_mode):
            raise AuthorityError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
        return {"allowed": True, "state": None}
    doc = load_manifest(manifest_file)
    validate_manifest(doc)
    if doc.get("project") != project:
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest project mismatch")
    allowed, code = _op_state_allowed(doc, op, None)
    if not allowed:
        raise AuthorityError(code, "operation is blocked by the current challenge state")
    return {"allowed": True, "state": doc.get("challenge_state")}


def _import_secrets_mgr():
    try:
        from deploy_local.py import secrets_mgr
        return secrets_mgr
    except ImportError:
        pkg_root = str(Path(__file__).resolve().parents[2])
        if pkg_root not in sys.path:
            sys.path.insert(0, pkg_root)
        try:
            from deploy_local.py import secrets_mgr
            return secrets_mgr
        except ImportError:
            parent = str(Path(__file__).resolve().parent)
            if parent not in sys.path:
                sys.path.insert(0, parent)
            import secrets_mgr
            return secrets_mgr


def _saved_probe_values(project, authority_root):
    values = {"deployment.project_name": project, "paths.secrets_dir": str(authority_root)}
    root = Path(authority_root)
    if not root.exists():
        return values
    secrets_mgr = _import_secrets_mgr()
    try:
        saved = secrets_mgr.saved_values(root, validate_dsns=False)
    except Exception:
        saved = {}
    for key, value in (saved or {}).items():
        if values.get(key) in (None, ""):
            values[key] = value
    if not values.get("database.password") and (root / "postgres.env").is_file():
        try:
            pg_env = secrets_mgr.read_env(root / "postgres.env")
            if pg_env.get("POSTGRES_PASSWORD"):
                values["database.password"] = pg_env["POSTGRES_PASSWORD"]
        except Exception:
            pass
    if (root / "rustfs.env").is_file() and (
        not values.get(secrets_mgr.ACCESS) or not values.get(secrets_mgr.S3)
    ):
        try:
            r_env = secrets_mgr.read_env(root / "rustfs.env")
            if not values.get(secrets_mgr.ACCESS) and r_env.get("RUSTFS_ACCESS_KEY"):
                values[secrets_mgr.ACCESS] = r_env["RUSTFS_ACCESS_KEY"]
            if not values.get(secrets_mgr.S3) and r_env.get("RUSTFS_SECRET_KEY"):
                values[secrets_mgr.S3] = r_env["RUSTFS_SECRET_KEY"]
        except Exception:
            pass
    return values


def authority_live_probe(project, authority_root):
    """DL-33 probe using saved service credentials, including the external-PG case."""
    values = _saved_probe_values(project, authority_root)
    secrets_mgr = _import_secrets_mgr()

    def probe(**_kwargs):
        if values.get("database.mode") == "external":
            secrets_mgr._verify_external_with_migrator(values)
            return True
        if not values.get("database.password"):
            return False
        return bool(
            secrets_mgr.live_probe(
                project,
                values,
                read_only=True,
                root=str(authority_root),
                allow_stopped_app=True,
            )
        )

    return probe


def hold_write_session(op, project, authority_root, *, deploy_dir=None, ready_path, release_fifo,
                       config_refs=None, compose_files=None, pull="always", accept_image_drift=False):
    """Keep authority and, for a configured deploy, the pin lock through shell up."""
    ready = Path(ready_path)
    try:
        docker = DockerClient()
        if config_refs is not None or compose_files or accept_image_drift:
            if op != "deploy" or not config_refs or not compose_files:
                raise AuthorityError("INVALID_ARGUMENT", "pinned deploy requires config refs and compose files")
            refs = json.loads(config_refs)
            if not isinstance(refs, dict) or not refs or any(
                not key or not isinstance(ref, str) or not ref.strip() for key, ref in refs.items()
            ):
                raise AuthorityError("INVALID_ARGUMENT", "invalid deploy image refs")
            preflight_existing_pin_refs(authority_root, project, refs, docker,
                                        accept_image_drift=accept_image_drift)
        with WriteAuthoritySession(
            op, project, docker=docker, authority_root=authority_root, deploy_dir=deploy_dir,
            live_probe=authority_live_probe(project, authority_root),
            allow_pull=False if pull == "never" else None,
        ) as session:
            with pinned_images_lock(authority_root) if config_refs is not None else nullcontext():
                if config_refs is not None:
                    _prepare_locked_apply(
                        session, op, project, authority_root, refs, compose_files, sorted(refs), pull,
                        docker, DockerCliRegistry(docker), resolve_ops_platform(docker, None),
                        "wizard-" + secrets.token_hex(8), None, accept_image_drift,
                    )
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
# DL-58: residual fence guard, status classification, repair and unlock
# ---------------------------------------------------------------------------

SNAPSHOT_FIELDS = (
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

CONFIG_REF_KEYS = {
    "mega2": "images.mega2",
    "postgres": "images.postgres",
    "redis": "images.redis",
    "rustfs": "images.rustfs",
    "rustfs-init": "images.rustfs_init",
    "website-db-init": "images.website_db_init",
    "megaui-next": "images.megaui_next",
    "megaui-collab": "images.megaui_collab",
    "nginx": "images.nginx",
    "website-next": "images.megaui_next",
}


def _lexists(path):
    return os.path.lexists(str(path))


def _is_regular_file(path):
    try:
        return stat.S_ISREG(os.lstat(str(path)).st_mode)
    except OSError:
        return False


def _fence_files(authority_root):
    root = Path(authority_root)
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.glob(f"*{FENCE_SUFFIX}")):
        if _lexists(path):
            found.append(path)
    return found


def _glob_residual(authority_root, pattern):
    root = Path(authority_root)
    if not root.is_dir():
        return []
    return sorted(str(path) for path in root.glob(pattern) if _lexists(path))


def _read_fence_record(path):
    if not _is_regular_file(path):
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _same_root(left, right):
    if not left or not right:
        return False
    try:
        return Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _fence_identity_complete(record, authority_root, project):
    if not isinstance(record, dict):
        return False
    if not _nonempty_text(record.get("op")):
        return False
    if not _nonempty_text(record.get("project")) or record.get("project") != project:
        return False
    recorded_root = record.get("authority_root")
    if not _nonempty_text(recorded_root) or not _same_root(recorded_root, authority_root):
        return False
    return True


def _fence_owned_by(record, op, authority_root, project):
    if not _fence_identity_complete(record, authority_root, project):
        return False
    return record.get("op") == op


def _pre_freeze_owned_by(record, op, authority_root, project):
    if op not in PRE_FREEZE_RECOVERY_OPS and op not in PRE_FREEZE_HOLDER_OPS:
        return False
    if not _fence_identity_complete(record, authority_root, project):
        return False
    recorded_op = record.get("op")
    if op in PRE_FREEZE_HOLDER_OPS:
        return recorded_op in PRE_FREEZE_WRITER_OPS
    return recorded_op in PRE_FREEZE_WRITER_OPS or recorded_op in PRE_FREEZE_RECOVERY_OPS


def _barrier_reached(record):
    if not isinstance(record, dict):
        return False
    if record.get("stop_barrier_started") is True:
        return True
    phase = record.get("phase")
    return isinstance(phase, str) and phase in BARRIER_PHASES


def _services_snapshot_complete(record):
    services = record.get("services") if isinstance(record, dict) else None
    if not isinstance(services, dict) or not services:
        return False
    for service, snapshot in services.items():
        if not isinstance(service, str) or not service or not isinstance(snapshot, dict):
            return False
        if any(field not in snapshot for field in SNAPSHOT_FIELDS):
            return False
    return True


def _owned_fence_record(authority_root, op, project):
    root = Path(authority_root)
    if op in PRE_FREEZE_RECOVERY_OPS:
        path = root / PRE_FREEZE_FENCE
        if not _lexists(path):
            return None
        record = _read_fence_record(path)
        if record is not None and _pre_freeze_owned_by(record, op, root, project):
            return record
        return None
    fence_name = FENCE_BY_OP.get(op)
    if not fence_name:
        return None
    path = root / fence_name
    if not _lexists(path):
        return None
    record = _read_fence_record(path)
    if record is None or not _fence_owned_by(record, op, root, project):
        return None
    if _barrier_reached(record) and not _services_snapshot_complete(record):
        return None
    return record


def own_fence_present(authority_root, op, project=None):
    if project is None:
        return False
    return _owned_fence_record(authority_root, op, project) is not None


def _rollback_tag_owned(tag, project, tx_id):
    if not _nonempty_text(tag) or not _nonempty_text(project):
        return False
    prefix = f"mega2-rollback/{project}/"
    if not tag.startswith(prefix) or tag == prefix:
        return False
    if _nonempty_text(tx_id) and not tag.endswith(":" + tx_id):
        return False
    return True


def _candidate_tag_owned(ref, project, tx_id):
    if not _nonempty_text(ref) or not _nonempty_text(project) or not _nonempty_text(tx_id):
        return False
    prefix = f"mega2-candidate/{project}/"
    return ref.startswith(prefix) and ref != prefix and ref.endswith(":" + tx_id)


def _recorded_rollback_artifacts(record, project=None):
    tags = set()
    compose_names = set()
    candidate_names = set()
    candidate_tags_tx = None
    if not isinstance(record, dict):
        return tags, compose_names, candidate_names, candidate_tags_tx
    tx_id = record.get("tx_id")
    project = project or record.get("project")
    if _nonempty_text(tx_id):
        compose_names.add(f"rollback-compose-{tx_id}.yml")
        candidate_names.add(f"candidate-compose-{tx_id}.yml")
        candidate_tags_tx = tx_id
    services = record.get("services")
    if isinstance(services, dict):
        for snapshot in services.values():
            if not isinstance(snapshot, dict):
                continue
            tag = snapshot.get("rollback_tag")
            if _rollback_tag_owned(tag, project, tx_id if _nonempty_text(tx_id) else None):
                tags.add(tag)
    return tags, compose_names, candidate_names, candidate_tags_tx


def _proven_update_fence(path, project=None, expected_tx=None):
    """A same-name update fence is re-entry only when ownership is proven."""
    if not isinstance(expected_tx, str) or not expected_tx.strip():
        return False
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(document, dict) or not document:
        return False
    if document.get("schema") != "mega2.update-fence-state.v1":
        return False
    if document.get("op") != "update":
        return False
    tx_id = document.get("tx_id")
    if not isinstance(tx_id, str) or not tx_id.strip() or tx_id != expected_tx:
        return False
    fence_project = document.get("project")
    if not isinstance(fence_project, str) or not fence_project:
        return False
    if project and fence_project != project:
        return False
    phase = document.get("phase") or document.get("subphase")
    if phase is not None and not isinstance(phase, str):
        return False
    return True


def residual_fence_state(authority_root, op, *, docker=None, project=None, expected_tx=None):
    """Return residual fence items blocking ``op``; empty when the entry is clean."""
    root = Path(authority_root)
    own_fence = FENCE_BY_OP.get(op)
    residual = []
    owned = _owned_fence_record(root, op, project) if project else None
    for fence in _fence_files(root):
        name = fence.name
        record = _read_fence_record(fence)
        if (
            name == own_fence
            and record is not None
            and (
                (op == "update" and expected_tx is not None and _proven_update_fence(fence, project=project, expected_tx=expected_tx))
                or (
                    not (op == "update" and expected_tx is not None)
                    and _fence_owned_by(record, op, root, project)
                    and (not _barrier_reached(record) or _services_snapshot_complete(record))
                )
            )
        ):
            continue
        residual.append({"kind": "fence", "path": str(fence)})
    owned_tags, owned_compose, owned_candidates, owned_tx = _recorded_rollback_artifacts(owned, project)
    pre_freeze = root / PRE_FREEZE_FENCE
    if _lexists(pre_freeze):
        record = _read_fence_record(pre_freeze)
        if not (project and record is not None and _pre_freeze_owned_by(record, op, root, project)):
            residual.append({"kind": "fence", "path": str(pre_freeze)})
        elif op in (PRE_FREEZE_HOLDER_OPS | PRE_FREEZE_RECOVERY_OPS) and _nonempty_text(record.get("tx_id")):
            # Export leaves its rollback baseline in place during authorization.
            # Only its recorded rollback artifacts qualify, never candidates.
            tx_id = record["tx_id"]
            compose = f"rollback-compose-{tx_id}.yml"
            if record.get("rollback_compose") == compose:
                owned_compose.add(compose)
            # Freeze tags use project/transaction:service, unlike update tags.
            services = record.get("services")
            if isinstance(services, dict):
                for service, snapshot in services.items():
                    tag = f"mega2-rollback/{project}/{tx_id}:{service}"
                    if isinstance(snapshot, dict) and snapshot.get("rollback_tag") == tag:
                        owned_tags.add(tag)
    for path in _glob_residual(authority_root, "rollback-compose-*.yml"):
        if Path(path).name in owned_compose and _is_regular_file(path):
            continue
        residual.append({"kind": "rollback-compose", "path": path})
    for path in _glob_residual(authority_root, "candidate-compose-*.yml"):
        if Path(path).name in owned_candidates and _is_regular_file(path):
            continue
        residual.append({"kind": "candidate-compose", "path": path})
    if docker is not None and project:
        try:
            rc, out, err = docker.run("images", "--format", "{{.Repository}}:{{.Tag}}")
        except OSError as exc:
            raise AuthorityError("DAEMON_UNREACHABLE", f"residual tag scan failed: {exc}")
        if rc != 0:
            raise AuthorityError("DAEMON_UNREACHABLE", f"residual tag scan failed: {(err or out).strip()}")
        for line in out.splitlines():
            ref = line.strip()
            if not ref or ref == "<none>:<none>":
                continue
            if ref in owned_tags or _candidate_tag_owned(ref, project, owned_tx):
                continue
            if ref.startswith(f"mega2-rollback/{project}/") or ref.startswith(f"mega2-candidate/{project}/"):
                residual.append({"kind": "tag", "ref": ref})
    return residual


def check_residual_fence_state(authority_root, op, *, docker=None, project=None, expected_tx=None):
    residual = residual_fence_state(authority_root, op, docker=docker, project=project, expected_tx=expected_tx)
    if residual:
        raise AuthorityError(
            "RESIDUAL_FENCE_STATE",
            "residual fence state blocks this entry: "
            + ", ".join(item.get("path") or item.get("ref") or item.get("kind") for item in residual),
        )
    return residual


def _require_bool(value, field):
    if not isinstance(value, bool):
        raise AuthorityError("MANIFEST_CORRUPT", f"snapshot {field} must be a boolean")
    return value


def _require_retry_count(value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise AuthorityError("MANIFEST_CORRUPT", "snapshot max_retry_count must be a non-negative integer")
    return value


def snapshot_baseline(snapshot):
    """Return the recorded original restart baseline from a persisted snapshot."""
    if not isinstance(snapshot, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "service snapshot must be an object")
    missing = [field for field in SNAPSHOT_FIELDS if field not in snapshot]
    if missing:
        raise AuthorityError("MANIFEST_CORRUPT", "snapshot missing fields: " + ", ".join(missing))
    service = snapshot["service"]
    if not isinstance(service, str) or not service:
        raise AuthorityError("MANIFEST_CORRUPT", "snapshot service must be a non-empty string")
    existed = _require_bool(snapshot["existed"], "existed")
    was_running = _require_bool(snapshot["was_running"], "was_running")
    retry = _require_retry_count(snapshot["max_retry_count"])
    restart = snapshot["restart_policy"]
    # DL-19 uses empty strings for an absent service. Older fences retain
    # policy/image metadata and still have no live container to restore.
    image_id = snapshot["image_id"]
    if not existed and (was_running or snapshot["cid"]):
        raise AuthorityError("MANIFEST_CORRUPT", "absent service has live state")
    if not existed and restart == "" and image_id == "":
        if retry or snapshot["image_ref"] != "" or snapshot["rollback_tag"] != "":
            raise AuthorityError("MANIFEST_CORRUPT", "absent service has restart or rollback metadata")
    else:
        if not isinstance(restart, str) or restart not in RESTART_POLICIES:
            raise AuthorityError("MANIFEST_CORRUPT", "snapshot restart_policy is not a supported policy")
        if not isinstance(image_id, str) or not image_id:
            raise AuthorityError("MANIFEST_CORRUPT", "snapshot image_id must be a non-empty string")
    cid = snapshot["cid"]
    if cid is None:
        cid = ""
    if not isinstance(cid, str):
        raise AuthorityError("MANIFEST_CORRUPT", "snapshot cid must be a string")
    return {
        "service": service,
        "restart_policy": restart,
        "max_retry_count": retry,
        "was_running": was_running,
        "image_id": image_id,
        "existed": existed,
        "cid": cid,
        "rollback_tag": snapshot.get("rollback_tag"),
    }


def _restart_update_args(baseline):
    cid = str(baseline["cid"])
    restart = baseline["restart_policy"] or "no"
    if restart == "on-failure":
        return ["update", f"--restart=on-failure:{baseline['max_retry_count']}", cid]
    return ["update", f"--restart={restart}", cid]


def entry_fence_guard(authority_root, op, *, docker=None, project=None):
    """Entry guard executed before any snapshot or live container inspection."""
    return check_residual_fence_state(authority_root, op, docker=docker, project=project)


def _persist_fence_record(fence_path, record):
    raw = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode("utf-8")
    _durable_write(fence_path, raw, mode=0o600)


def _validate_reentry_services(services, docker, project):
    planned = []
    if services in (None, {}):
        return planned
    if not isinstance(services, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "fence services snapshot must be an object")
    seen_cids = set()
    for service, snapshot in services.items():
        if not isinstance(service, str) or not service:
            raise AuthorityError("MANIFEST_CORRUPT", "fence service key must be a non-empty string")
        baseline = snapshot_baseline(snapshot)
        if baseline["service"] != service:
            raise AuthorityError("MANIFEST_CORRUPT", f"fence snapshot service key {service} does not match the record")
        update_args = None
        if not baseline["existed"]:
            planned.append((service, baseline, None, None))
            continue
        cid = str(baseline.get("cid") or "")
        if not CONTAINER_ID_RE.match(cid):
            raise AuthorityError("MANIFEST_CORRUPT", f"fence snapshot for {service} has no 64-hex container id")
        if cid in seen_cids:
            raise AuthorityError("MANIFEST_CORRUPT", f"fence snapshot reuses container id {cid}")
        seen_cids.add(cid)
        observed = inspect_object(docker, cid)
        if observed is None:
            raise AuthorityError("AUTHORITY_CONFLICT", f"fence snapshot container {cid} is missing")
        if str(observed.get("Id") or "") != cid:
            raise AuthorityError("AUTHORITY_CONFLICT", f"fence snapshot container id mismatch for {service}")
        labels = container_labels(observed)
        if labels.get("com.docker.compose.project") != project:
            raise AuthorityError("AUTHORITY_CONFLICT", f"fence snapshot container for {service} is not labelled for project {project}")
        if labels.get("com.docker.compose.service") != service:
            raise AuthorityError("AUTHORITY_CONFLICT", f"fence snapshot container for {service} has the wrong service label")
        if not _image_ids_equal(container_image_id(observed), baseline["image_id"]):
            raise AuthorityError("AUTHORITY_CONFLICT", f"fence snapshot container for {service} image id does not match")
        if not baseline["was_running"] and container_running(observed):
            raise AuthorityError(
                "AUTHORITY_CONFLICT",
                f"fence snapshot recorded {service} as stopped but the container is running",
            )
        update_args = _restart_update_args(baseline)
        planned.append((service, baseline, observed, update_args))
    return planned


def _reentry_mode(record):
    """Decide whether this card may finish the owned fence, or must keep it."""
    if not isinstance(record, dict):
        raise AuthorityError("RESIDUAL_FENCE_STATE", "fence record is unreadable")
    if record.get("acl_revert_intent"):
        raise AuthorityError(
            "RESIDUAL_FENCE_STATE",
            "acl_revert_intent is set; ACL pre-image recovery belongs to the owning later card",
        )
    for field in ("stop_barrier_started", "db_restore_started", "db_restore_required", "db_restored"):
        if field in record and type(record[field]) is not bool:
            raise AuthorityError("MANIFEST_CORRUPT", f"{field} must be boolean")
    if record.get("db_restored") and not record.get("db_restore_started"):
        raise AuthorityError("MANIFEST_CORRUPT", "restore completion without durable intent")
    if record.get("db_restore_started") and not record.get("db_restored"):
        raise AuthorityError("DB_RESTORE_UNCERTAIN", "restore intent lacks a durable result")
    phase = record.get("phase")
    if record.get("db_restore_required") or record.get("db_restored"):
        if phase != "stage_b_mutating" or record.get("op") != "update" or not record.get("db_restore_required"):
            raise AuthorityError("RESIDUAL_FENCE_STATE", "restore requires an explicit stage B update fence")
        if not _services_snapshot_complete(record):
            raise AuthorityError("MANIFEST_CORRUPT", "restore requires a complete services snapshot")
        return "restore"
    stop = record.get("stop_barrier_started") is True
    if phase in (None, ""):
        if record.get("services"):
            return "restore"
        if stop or _barrier_reached(record):
            raise AuthorityError("MANIFEST_CORRUPT", "fence at or past the stop barrier requires a complete services snapshot")
        return "clear"
    if not isinstance(phase, str):
        raise AuthorityError("RESIDUAL_FENCE_STATE", "fence phase is not a string")
    if phase in PRE_BARRIER_PHASES:
        if stop:
            if not _services_snapshot_complete(record):
                raise AuthorityError("MANIFEST_CORRUPT", "fence at or past the stop barrier requires a complete services snapshot")
            return "restore"
        return "clear"
    if phase in SNAPSHOT_RECOVERY_PHASES:
        if not _services_snapshot_complete(record):
            raise AuthorityError("MANIFEST_CORRUPT", "fence at or past the stop barrier requires a complete services snapshot")
        return "restore"
    if phase == "stage_b_mutating":
        raise AuthorityError(
            "RESIDUAL_FENCE_STATE",
            "stage_b_mutating recovery requires the owning same-generation restore card",
        )
    raise AuthorityError("RESIDUAL_FENCE_STATE", f"unsupported fence phase {phase}")


def _remove_owned_image_tag(docker, ref):
    try:
        rc, out, err = docker.run("image", "rm", ref)
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"cannot retire owned tag {ref}: {exc}")
    if rc == 0 or is_positive_absence(err):
        return
    raise AuthorityError("RESIDUAL_FENCE_STATE", f"cannot retire owned tag {ref}: {(err or out).strip()}")


def _retire_owned_artifacts(authority_root, record, docker, project, guard):
    """Remove verified owned rollback and candidate artifacts before the fence."""
    root = Path(authority_root)
    tags, compose_names, candidate_names, tx_id = _recorded_rollback_artifacts(record, project)
    for name in sorted(compose_names | candidate_names):
        path = root / name
        if not _lexists(path):
            continue
        if not _is_regular_file(path):
            raise AuthorityError("RESIDUAL_FENCE_STATE", f"owned artifact {path} is not a regular file")
        try:
            guard()
            path.unlink()
        except OSError as exc:
            raise AuthorityError("RESIDUAL_FENCE_STATE", f"cannot retire owned artifact {path}: {exc}")
    owned_refs = set(tags)
    if docker is not None and project and _nonempty_text(tx_id):
        try:
            rc, out, err = docker.run("images", "--format", "{{.Repository}}:{{.Tag}}")
        except OSError as exc:
            raise AuthorityError("DAEMON_UNREACHABLE", f"owned tag scan failed: {exc}")
        if rc != 0:
            raise AuthorityError("DAEMON_UNREACHABLE", f"owned tag scan failed: {(err or out).strip()}")
        for line in out.splitlines():
            ref = line.strip()
            if _candidate_tag_owned(ref, project, tx_id):
                owned_refs.add(ref)
    if docker is not None:
        for ref in sorted(owned_refs):
            guard()
            _remove_owned_image_tag(docker, ref)


def resume_fence_reentry(authority_root, op, docker, project, *, db_restore=None, ownership_guard=None):
    """Restore the recorded restart baseline and lift only this entry's fence.

    Database restore runs only when the fence record explicitly requires it and
    has not already recorded a completed restore. The restore intent is persisted
    before the provider runs; an uncertain result keeps the fence closed.
    Services stay fenced until a real injected restore finishes. The interrupted
    ``restart=no`` barrier is never treated as the original policy.
    ``pre_freeze_state.json`` is never unlinked here; only the designated migrate
    recovery entry may proceed while that baseline remains on disk.
    """
    root = Path(authority_root)
    if op in PRE_FREEZE_RECOVERY_OPS:
        fence_path = root / PRE_FREEZE_FENCE
        if not _lexists(fence_path):
            return {"restored": [], "db_restored": False, "barrier_lifted": False}
        record = _read_fence_record(fence_path)
        if record is None or not _pre_freeze_owned_by(record, op, root, project):
            raise AuthorityError("RESIDUAL_FENCE_STATE", "pre-freeze ownership does not match this recovery entry")
        return {"restored": [], "db_restored": False, "barrier_lifted": False}
    fence_name = FENCE_BY_OP.get(op)
    if not fence_name:
        return {"restored": [], "db_restored": False, "barrier_lifted": False}
    fence_path = root / fence_name
    if not _lexists(fence_path):
        return {"restored": [], "db_restored": False, "barrier_lifted": False}
    record = _read_fence_record(fence_path)
    if record is None or not _fence_owned_by(record, op, root, project):
        raise AuthorityError("RESIDUAL_FENCE_STATE", "fence transaction ownership does not match this entry")
    guard = ownership_guard or (lambda: None)
    mode = _reentry_mode(record)
    doc = load_manifest(manifest_path(root))
    if record.get("db_restore_required") or (doc and ("generation" in record or "deployment_id" in record)):
        if (not doc or doc["project"] != project or not _same_root(doc["authority_root"], root)
                or record.get("deployment_id") != doc["deployment_id"]
                or type(record.get("generation")) is not int or record["generation"] != doc["generation"]):
            raise AuthorityError("AUTHORITY_CONFLICT", "restore fence does not match the current deployment generation")
    if _barrier_reached(record) and not _services_snapshot_complete(record):
        raise AuthorityError("MANIFEST_CORRUPT", "fence at or past the stop barrier requires a complete services snapshot")
    planned = _validate_reentry_services(record.get("services"), docker, project) if mode == "restore" else []
    db_restored = record.get("db_restored") is True
    if mode == "restore" and record.get("db_restore_required") is True and not db_restored:
        for service, baseline, observed, _ in planned:
            if baseline["existed"] and (observed.get("State") or {}).get("Running") is not False:
                raise AuthorityError("AUTHORITY_CONFLICT", f"{service} is not proven stopped")
        if db_restore is None:
            raise AuthorityError(
                "DB_RESTORE_REQUIRED",
                "database restore is required and no restore provider is configured; services remain fenced",
            )
        record = dict(record)
        guard()
        record["db_restore_started"] = True
        _persist_fence_record(fence_path, record)
        guard()
        db_restore(str(root))
        guard()
        record["db_restored"] = True
        _persist_fence_record(fence_path, record)
        db_restored = True
    restored = []
    for service, baseline, observed, update_args in planned:
        if not baseline["existed"]:
            continue
        cid = str(baseline["cid"])
        guard()
        rc, out, err = docker.run(*update_args)
        _check_rc(rc, out, err, f"restore restart policy for {service}")
        if baseline["was_running"] and not container_running(observed):
            guard()
            rc, out, err = docker.run("start", cid)
            _check_rc(rc, out, err, f"restart {service} after fence re-entry")
        restored.append(service)
    guard()
    _retire_owned_artifacts(root, record, docker, project, guard)
    guard()
    try:
        fence_path.unlink()
    except OSError as exc:
        raise AuthorityError("RESIDUAL_FENCE_STATE", f"cannot lift fence {fence_path}: {exc}")
    return {"restored": restored, "db_restored": db_restored, "barrier_lifted": True}


def list_project_containers(docker, project):
    try:
        rc, out, err = docker.run(
            "ps", "-a", "--filter", f"label=com.docker.compose.project={project}", "--format", "{{.ID}}"
        )
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"list project containers: Docker daemon is unreachable: {exc}")
    _check_rc(rc, out, err, "list project containers")
    containers = []
    for line in out.splitlines():
        cid = line.strip()
        if not cid:
            continue
        container = inspect_object(docker, cid)
        if container is not None:
            containers.append(container)
    return containers


def _normalize_image_id(value):
    text = str(value or "").strip()
    if text.startswith("sha256:"):
        return text.split(":", 1)[1]
    return text


def _image_ids_equal(left, right):
    a = _normalize_image_id(left)
    b = _normalize_image_id(right)
    return bool(a and b and a == b)


def _validate_pinned_images(pinned):
    if pinned is None:
        return {}
    if not isinstance(pinned, dict):
        raise AuthorityError("MANIFEST_CORRUPT", "pinned_images must be an object")
    for service, entry in pinned.items():
        if not isinstance(entry, dict):
            raise AuthorityError("MANIFEST_CORRUPT", f"pinned image entry for {service} must be an object")
        image_id = entry.get("image_id")
        image_ref = entry.get("image_ref")
        if not isinstance(image_id, str) or not image_id or not isinstance(image_ref, str) or not image_ref:
            raise AuthorityError("MANIFEST_CORRUPT", f"pinned image entry for {service} is missing image_id or image_ref")
    return pinned


def _saved_config_values(deploy_dir):
    state_path = deploy_dir / "deploy-state.json"
    if not state_path.is_file():
        return None
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise AuthorityError("AUTHORITY_CONFLICT", "unreadable deployment state") from exc
    if not isinstance(data, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "invalid deployment state")
    values = data.get("values", data)
    if not isinstance(values, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "invalid deployment values")
    return values


def load_config_refs(authority_root):
    root = canonical_authority_root(authority_root)
    values = _saved_config_values(root.parent.parent)
    if not values or values.get("deployment.project_name", root.name) != root.name:
        return None
    refs = {}
    for service, key in CONFIG_REF_KEYS.items():
        value = values.get(key)
        if isinstance(value, str) and value:
            refs[service] = value
    return refs or None


def _live_container_fields(live):
    if live is None:
        return {
            "container_id": None,
            "container_image_id": None,
            "container_state": "missing",
        }
    return {
        "container_id": live.get("Id"),
        "container_image_id": container_image_id(live),
        "container_state": "running" if container_running(live) else "exited",
    }


def deployment_status(manifest_doc, *, docker, project=None, config_refs=None, authority_root=None):
    """Compare live container digests and project tags against the manifest."""
    validate_manifest(manifest_doc)
    if project is not None and project != manifest_doc["project"]:
        raise AuthorityError("AUTHORITY_CONFLICT", "status project does not match the loaded manifest")
    if authority_root is not None and not _same_root(manifest_doc.get("authority_root", ""), authority_root):
        raise AuthorityError("AUTHORITY_CONFLICT", "status authority_root does not match the loaded manifest")
    project = manifest_doc["project"]
    pinned = _validate_pinned_images(manifest_doc.get("pinned_images") or {})
    containers = list_project_containers(docker, project)
    by_service = {}
    for container in containers:
        service = container_labels(container).get("com.docker.compose.service")
        if service:
            by_service.setdefault(service, []).append(container)
    services = {}
    for service in sorted(pinned):
        entry = pinned[service]
        pinned_id = str(entry.get("image_id") or "")
        pinned_ref = str(entry.get("image_ref") or "")
        tag_ref = f"mega2-active/{project}/{service}:current"
        tag_image = inspect_image(docker, tag_ref)
        pinned_image = inspect_image(docker, pinned_id) if pinned_id else None
        candidates = by_service.get(service, [])
        running = [item for item in candidates if container_running(item)]
        exited = [item for item in candidates if not container_running(item)]
        live = running[0] if running else (exited[0] if exited else None)
        classification = None
        if pinned_image is None:
            classification = "pinned_image_missing"
        elif tag_image is None:
            classification = "current_tag_missing"
        elif not _image_ids_equal(tag_image.get("Id"), pinned_id):
            classification = "current_tag_redirected"
        elif len(running) > 1:
            ids = {_normalize_image_id(container_image_id(item)) for item in running}
            if len(ids) != 1 or _normalize_image_id(pinned_id) not in ids:
                classification = "image_id_drift"
            else:
                classification = "ambiguous_containers"
        elif not running and exited:
            classification = "container_exited"
            state = live.get("State") or {}
            restart = (live.get("HostConfig") or {}).get("RestartPolicy") or {}
            if (service == "website-db-init" and len(exited) == 1 and state.get("Status") == "exited"
                    and type(state.get("ExitCode")) is int and restart.get("Name") == "no"):
                if state["ExitCode"] != 0:
                    classification = "container_exit_failed"
                elif not _image_ids_equal(container_image_id(live), pinned_id):
                    classification = "image_id_drift"
                elif config_refs and service in config_refs and config_refs[service] != pinned_ref:
                    classification = "config_ref_drift"
                else:
                    classification = "in_sync"
        elif not running:
            classification = "container_missing"
        elif not _image_ids_equal(container_image_id(live), pinned_id):
            classification = "image_id_drift"
        elif config_refs and service in config_refs and config_refs[service] != pinned_ref:
            classification = "config_ref_drift"
        else:
            classification = "in_sync"
        item = {
            "classification": classification,
            "pinned_image_id": pinned_id,
            "pinned_image_ref": pinned_ref,
            "current_tag_image_id": str(tag_image.get("Id")) if tag_image else None,
        }
        item.update(_live_container_fields(live))
        services[service] = item
    if not pinned:
        overall = "unmanaged"
    elif all(item["classification"] == "in_sync" for item in services.values()):
        overall = "in_sync"
    else:
        overall = "drift"
    return {
        "schema_version": SCHEMA_VERSION,
        "deployment_id": manifest_doc.get("deployment_id"),
        "project": project,
        "generation": manifest_doc.get("generation", 0),
        "overall": overall,
        "services": services,
    }


def _authority_json_conflicts(path, manifest_doc, project, root):
    conflicts = []
    if not _lexists(path):
        return conflicts
    if not _is_regular_file(path):
        conflicts.append(f"{Path(path).name} is not a regular file")
        return conflicts
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        conflicts.append(f"unreadable {Path(path).name}")
        return conflicts
    if not isinstance(data, dict) or not data:
        conflicts.append(f"{Path(path).name} is incomplete")
        return conflicts
    required = ("deployment_id", "project", "authority_root")
    if any(not _nonempty_text(data.get(field)) for field in required):
        conflicts.append(f"{Path(path).name} is incomplete")
        return conflicts
    if data.get("deployment_id") != manifest_doc["deployment_id"]:
        conflicts.append(f"{Path(path).name} deployment_id conflict")
    if data.get("project") != project:
        conflicts.append(f"{Path(path).name} project conflict")
    if not _same_root(data.get("authority_root"), root) and data.get("authority_root") != manifest_doc["authority_root"]:
        conflicts.append(f"{Path(path).name} authority_root conflict")
    return conflicts


def _local_authority_record_paths(project, authority_root, *, environ=None, deploy_dir=None):
    """Return every applicable host authority-record path for this project."""
    paths = []
    env = _env_map(environ)
    explicit = env.get("MEGA2_LOCAL_AUTHORITY_DIR")
    if explicit:
        paths.append(Path(explicit) / str(project) / LOCAL_AUTHORITY_NAME)
    paths.append(Path(SYSTEM_LOCAL_AUTHORITY_DIR) / str(project) / LOCAL_AUTHORITY_NAME)
    root = Path(authority_root)
    if root.parent.name == "secrets":
        paths.append(root.parent.parent / ".mega2-local-authority" / str(project) / LOCAL_AUTHORITY_NAME)
    paths.append(resolved_deploy_dir(environ, deploy_dir) / ".mega2-local-authority" / str(project) / LOCAL_AUTHORITY_NAME)
    unique = []
    seen = set()
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        unique.append(path)
    return unique


def _artifact_conflicts(authority_root, project, manifest_doc, docker, *, environ=None, deploy_dir=None):
    root = Path(authority_root)
    expected = expected_labels(project, manifest_doc["deployment_id"], manifest_doc["authority_root"])
    conflicts = []
    scope = read_scope(root)
    if scope is not None:
        if scope.get("authority_schema") == 0:
            try:
                verify_schema0_scope(root, project, scope)
            except AuthorityError as exc:
                conflicts.append(exc.message)
        else:
            if scope.get("project") != project:
                conflicts.append("scope marker project conflict")
            if not _same_root(scope.get("authority_root", ""), root):
                conflicts.append("scope marker authority_root conflict")
            if scope.get("authority_schema") not in (None, 1, "1"):
                conflicts.append("scope marker authority_schema conflict")
        supplied_id = scope.get("deployment_id")
        if supplied_id not in (None, "") and supplied_id != manifest_doc["deployment_id"]:
            conflicts.append("scope marker deployment_id conflict")
        binds = []
        if isinstance(scope.get("binds"), list):
            binds.extend(scope.get("binds"))
        if isinstance(scope.get("retained_binds"), list):
            binds.extend(scope.get("retained_binds"))
        for entry in binds:
            if not isinstance(entry, dict):
                conflicts.append("scope bind entry must be an object")
                continue
            role = str(entry.get("role") or "")
            real = str(entry.get("realpath") or "")
            if not role or not real:
                conflicts.append("scope bind entry is incomplete")
                continue
            digest = __import__("hashlib").sha256(real.encode("utf-8")).hexdigest()[:12]
            marker = Path(real).parent / f".mega2-owner-{role}-{digest}.json"
            if not marker.is_file():
                conflicts.append(f"missing bind owner marker {marker}")
                continue
            try:
                owner = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                conflicts.append(f"unreadable owner marker {marker}")
                continue
            if not isinstance(owner, dict):
                conflicts.append(f"owner marker must be an object at {marker}")
                continue
            if owner.get("project") != project:
                conflicts.append(f"owner marker project conflict {marker.name}")
            if owner.get("authority_root") is not None and not _same_root(owner["authority_root"], root):
                conflicts.append(f"owner marker authority_root conflict {marker.name}")
            if owner.get("deployment_id") not in (None, manifest_doc["deployment_id"]):
                conflicts.append(f"owner marker deployment_id conflict {marker.name}")
    intent = read_claim_intent(root)
    if intent is not None:
        if intent.get("deployment_id") != manifest_doc["deployment_id"]:
            conflicts.append("claim intent deployment_id conflict")
        if intent.get("project") != project:
            conflicts.append("claim intent project conflict")
        if not _same_root(intent.get("authority_root", ""), root):
            conflicts.append("claim intent authority_root conflict")
    volume = inspect_volume(docker, f"{AUTH_NAME_PREFIX}{project}")
    if volume is not None and not labels_match(volume_labels(volume), expected):
        conflicts.append("authority volume labels conflict")
    container = inspect_object(docker, f"{AUTH_NAME_PREFIX}{project}")
    if container is not None and not labels_match(container_labels(container), expected):
        conflicts.append("authority container labels conflict")
    for marker in sorted(root.glob(".mega2-owner-*.json")):
        try:
            data = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            conflicts.append(f"unreadable owner marker {marker.name}")
            continue
        if not isinstance(data, dict):
            conflicts.append(f"owner marker must be an object {marker.name}")
            continue
        if data.get("project") != project:
            conflicts.append(f"owner marker project conflict {marker.name}")
        if data.get("authority_root") is not None and not _same_root(data["authority_root"], root):
            conflicts.append(f"owner marker authority_root conflict {marker.name}")
        if data.get("deployment_id") not in (None, manifest_doc["deployment_id"]):
            conflicts.append(f"owner marker deployment_id conflict {marker.name}")
    audited = [root / ".mega2-authority.json"]
    audited.extend(_local_authority_record_paths(project, root, environ=environ, deploy_dir=deploy_dir))
    selected = local_authority_path(
        environ, project=project, deploy_dir=deploy_dir, authority_root=root
    )
    if selected not in audited:
        audited.append(selected)
    for authority_json in audited:
        conflicts.extend(_authority_json_conflicts(authority_json, manifest_doc, project, root))
        if _lexists(authority_json) and _is_regular_file(authority_json):
            try:
                data = json.loads(Path(authority_json).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                data = None
            if isinstance(data, dict) and data.get("pin_volume") not in (None, f"{AUTH_NAME_PREFIX}{project}"):
                conflicts.append(f"{Path(authority_json).name} pin_volume conflict")
    try:
        verify_local_authority_record(
            manifest_doc["deployment_id"], project, root, environ=environ, deploy_dir=deploy_dir
        )
    except AuthorityError as exc:
        conflicts.append(exc.message)
    container = inspect_object(docker, f"{AUTH_NAME_PREFIX}{project}")
    if container is not None:
        try:
            _auth_container_conforms(
                container,
                project=project,
                deployment_id=manifest_doc["deployment_id"],
                authority_root=manifest_doc["authority_root"],
            )
        except AuthorityError as exc:
            conflicts.append(exc.message)
    return conflicts


def _repair_preflight(authority_root, project, docker, *, environ=None, deploy_dir=None):
    root = Path(authority_root)
    if manifest_sync_pending(manifest_path(root)):
        raise AuthorityError(
            "MANIFEST_DIR_SYNC_REQUIRED",
            "parent directory sync failed after os.replace; reconcile with sync_manifest_durable first",
        )
    fences = list(_fence_files(root))
    audit_op = "authority_repair"
    if len(fences) == 1:
        record = _read_fence_record(fences[0])
        if (record and _fence_identity_complete(record, root, project)
                and FENCE_BY_OP.get(record["op"]) == fences[0].name
                and _nonempty_text(record.get("deployment_id")) and type(record.get("generation")) is int):
            audit_op = record["op"]
    check_residual_fence_state(root, audit_op, docker=docker, project=project)
    manifest_doc = load_manifest(manifest_path(root))
    if manifest_doc is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "no deployment manifest to repair")
    if manifest_doc.get("project") != project:
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest project mismatch")
    if not _same_root(manifest_doc.get("authority_root", ""), root):
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest authority_root mismatch")
    if audit_op != "authority_repair" and (record["deployment_id"] != manifest_doc["deployment_id"]
                                          or record["generation"] != manifest_doc["generation"]):
        raise AuthorityError("AUTHORITY_CONFLICT", "repair fence identity mismatch")
    for item in _project_compose_records(docker, project):
        labels = item["labels"]
        if _record_is_foreign(item, root) or labels.get(LABEL_DEPLOYMENT_ID, manifest_doc["deployment_id"]) != manifest_doc["deployment_id"]:
            raise AuthorityError("AUTHORITY_CONFLICT", "compose resource belongs to another deployment")
    conflicts = _artifact_conflicts(
        root, project, manifest_doc, docker, environ=environ, deploy_dir=deploy_dir
    )
    if conflicts:
        raise AuthorityError("AUTHORITY_CONFLICT", "; ".join(conflicts))
    return manifest_doc


def authority_repair(
    authority_root,
    project,
    docker,
    *,
    deploy_images=None,
    anchor_image=None,
    owner=None,
    environ=None,
    deploy_dir=None,
):
    """Rebuild the running mega2-auth anchors after a zero-conflict audit."""
    root = Path(authority_root)
    if not root.is_dir():
        raise AuthorityError("AUTHORITY_CONFLICT", "authority root is missing")
    handle = None
    lock_fd = None
    # Read-only preflight first so identity conflicts mutate nothing, including mode.
    _repair_preflight(root, project, docker, environ=environ, deploy_dir=deploy_dir)
    try:
        manifest_doc = load_manifest(manifest_path(root))
        allow_pull = manifest_doc is None
        image = anchor_image or resolve_anchor_image(
            project, docker, deploy_images=deploy_images, allow_pull=allow_pull
        )
        # Plan:279: daemon lock first, then the project flock.
        handle = acquire_lock(project, root, docker, image, owner or current_owner(root))
        lock_fd = os.open(str(root / PROJECT_LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
        manifest_doc = _repair_preflight(
            root, project, docker, environ=environ, deploy_dir=deploy_dir
        )
        ensure_authority_root(root)
        repaired = []
        deployment_id = manifest_doc["deployment_id"]
        authority = manifest_doc["authority_root"]
        _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
        volume = inspect_volume(docker, f"{AUTH_NAME_PREFIX}{project}")
        if volume is None:
            _create_auth_volume(docker, project, deployment_id, authority)
            repaired.append("volume")
        elif not labels_match(volume_labels(volume), expected_labels(project, deployment_id, authority)):
            raise AuthorityError("AUTHORITY_CONFLICT", "authority volume labels conflict")
        _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
        container = inspect_object(docker, f"{AUTH_NAME_PREFIX}{project}")
        if container is None:
            _create_auth_container(docker, project, deployment_id, authority, image)
            repaired.append("container")
        elif not labels_match(container_labels(container), expected_labels(project, deployment_id, authority)):
            raise AuthorityError("AUTHORITY_CONFLICT", "authority container labels conflict")
        elif not container_running(container):
            started = _start_auth_container(
                docker, container, project=project, deployment_id=deployment_id, authority_root=authority,
                ownership_guard=lambda: _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name),
            )
            if started is None:
                _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
                _create_auth_container(docker, project, deployment_id, authority, image)
            repaired.append("container")
        else:
            _auth_container_conforms(
                container,
                project=project,
                deployment_id=deployment_id,
                authority_root=authority,
                require_running=True,
            )
        _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
        verify_anchors(docker, project, deployment_id, authority)
        return {"repaired": repaired, "manifest": manifest_doc, "authority_root": str(root)}
    finally:
        try:
            if handle is not None:
                release_lock(handle, docker)
        finally:
            if lock_fd is not None:
                _release_project_flock(lock_fd)


def authority_unlock(authority_root, lock_id, lock_token, docker, *, project=None, owner=None, process_probe=None):
    """Release a verified dead lock container by exact 64-hex id."""
    if not isinstance(lock_id, str) or not CONTAINER_ID_RE.match(lock_id):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock id must be an exact 64-hex container id")
    if not isinstance(lock_token, str) or not LOCK_TOKEN_RE.match(lock_token):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock token must be 64 lowercase hex characters")
    container = inspect_object(docker, lock_id)
    if container is None:
        raise AuthorityError("LOCK_NOT_FOUND", f"no lock container with id {lock_id}")
    if container.get("Id") != lock_id:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "inspected container id mismatch")
    name = container_name(container)
    if not name.startswith(LOCK_NAME_PREFIX) or name == LOCK_NAME_PREFIX:
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container name is not mega2-lock-<project>")
    derived = name[len(LOCK_NAME_PREFIX):]
    if project and name != lock_name(project):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock container name does not match project")
    project = project or derived
    labels = container_labels(container)
    if labels.get(LABEL_LOCK_TOKEN) != lock_token:
        raise AuthorityError("LOCK_TOKEN_MISMATCH", "lock token does not match com.mega2.lock_token")
    recorded_root = labels.get(LABEL_AUTHORITY_ROOT)
    if not recorded_root or not _same_root(recorded_root, authority_root):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock authority_root does not match")
    if not labels.get(LABEL_OWNER_HOST) or not labels.get(LABEL_OWNER_BOOT) or not labels.get(LABEL_OWNER_PID):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "lock owner identity labels are incomplete")
    parse_owner_pid(labels.get(LABEL_OWNER_PID))
    if owner is None:
        owner = host_identity()
    if not owner.get("boot_id") or not owner.get("host_id"):
        raise AuthorityError("LOCK_IDENTITY_MISMATCH", "local host identity is incomplete")
    if lock_owner_is_local(labels, owner):
        if not process_lost(labels, owner, process_probe):
            raise AuthorityError("LOCK_HELD", "refusing to release a live or paused local lock process")
    rc, out, err = docker.run("rm", "-f", lock_id)
    _check_rc(rc, out, err, f"authority unlock {lock_id}")
    return {"released": lock_id, "name": name, "project": project}


def default_project(environ=None):
    env = os.environ if environ is None else environ
    explicit = env.get("MEGA2_PROJECT") or env.get("COMPOSE_PROJECT_NAME")
    if explicit:
        return explicit
    values = _saved_config_values(resolved_deploy_dir(env)) or {}
    project = values.get("deployment.project_name") or "mega2"
    if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise AuthorityError("AUTHORITY_CONFLICT", "invalid saved deployment project")
    return project


def resolve_cli_context(authority_root=None, project=None, environ=None):
    project = project or default_project(environ)
    root = authority_root or str(authority_root_for(project, environ))
    return str(root), str(project)


# ---------------------------------------------------------------------------
# DL-87: digest-first pinning, project-owned tags and pull downgrade
# ---------------------------------------------------------------------------

OPERATIONS = {
    "deploy": {"compose_op": "deploy", "pull_downgrade": True, "read_only": False},
    "start": {"compose_op": "start", "pull_downgrade": True, "read_only": False},
    "rebuild": {"compose_op": "rebuild", "pull_downgrade": True, "read_only": False},
    "status": {"compose_op": None, "pull_downgrade": False, "read_only": True},
    "authority": {"compose_op": None, "pull_downgrade": False, "read_only": False},
}

DIGEST_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
IMAGE_ID_RE = re.compile(r"^(?:sha256:)?[0-9a-f]{64}$")
PLATFORM_RE = re.compile(r"^[a-z0-9]+/[a-z0-9_]+(?:/[a-z0-9]+)?$")
PINNED_IMAGES_LOCK_NAME = ".pinned-images.lock"


def _load_sibling(name):
    from importlib import import_module

    package = __package__
    if package:
        return import_module(f"{package}.{name}")
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    return import_module(name)


def _compose_gen():
    return _load_sibling("compose_gen")


def _download_pull():
    return _load_sibling("download_pull")


def override_path(authority_root):
    return Path(authority_root) / OVERRIDE_NAME


def pinned_tag(project, service):
    return _compose_gen().pinned_reference(project, service)


def write_private_atomic(path, payload, mode=0o600, fsync_parent=fsync_dir):
    return _durable_write(Path(path), payload, mode=mode, fsync_parent=fsync_parent)


def render_pinned_override(project, services, *, bypass_website_db_init=False):
    return _compose_gen().render_pinned_override(
        project, services, bypass_website_db_init=bypass_website_db_init
    )


def write_pinned_override(authority_root, project, services, *, bypass_website_db_init=False, fsync_parent=fsync_dir):
    text = render_pinned_override(project, services, bypass_website_db_init=bypass_website_db_init)
    path = override_path(authority_root)
    try:
        _durable_write(path, text.encode("utf-8"), mode=0o600, fsync_parent=fsync_parent)
    except OSError as exc:
        raise AuthorityError("PIN_FAILED", f"cannot write pinned override: {exc}")
    return path


def _repo_of(ref):
    return _download_pull().repository(ref)


def _split_ref(ref):
    return _download_pull().split_image_ref(ref)


def _local_repo_digest(image, repo):
    for item in image.get("RepoDigests") or []:
        if item.startswith(repo + "@sha256:"):
            digest = item.split("@sha256:", 1)[1]
            if DIGEST_HEX_RE.match(digest):
                return digest
    return None


def _platform_parts(platform):
    text = str(platform or "").strip()
    parts = text.split("/") if text else []
    os_name = parts[0] if len(parts) > 0 else ""
    arch = parts[1] if len(parts) > 1 else ""
    variant = parts[2] if len(parts) > 2 else ""
    return os_name, arch, variant


def _descriptor_platform(plat):
    plat = plat or {}
    os_name = str(plat.get("os") or "")
    arch = str(plat.get("architecture") or "")
    variant = str(plat.get("variant") or "")
    return os_name, arch, variant


def _platform_matches(wanted, os_name, arch, variant, *, allow_unspecified_variant=False):
    wanted_os, wanted_arch, wanted_variant = _platform_parts(wanted)
    if not wanted_os or not wanted_arch:
        return False
    if os_name != wanted_os or arch != wanted_arch:
        return False
    if wanted_variant:
        return variant == wanted_variant
    if variant and not allow_unspecified_variant:
        # An unqualified arm64 target accepts the normal v8 variant.
        return wanted_arch == "arm64" and variant in ("v8", "v8.0")
    return True


def _usable_image(image, platform):
    return bool(image and image.get("Id") and _platform_matches(
        platform, image.get("Os"), image.get("Architecture"), image.get("Variant") or ""
    ))


def resolve_daemon_platform(docker):
    """Return the daemon OS/architecture. Fail closed when it cannot be proven."""
    try:
        rc, out, err = docker.run("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}")
    except OSError as exc:
        raise AuthorityError("DAEMON_UNREACHABLE", f"Docker daemon is unreachable: {exc}")
    if rc != 0:
        raise AuthorityError(
            "DAEMON_UNREACHABLE",
            f"docker version failed: {(err or out).strip() or 'unknown error'}",
        )
    platform = (out or "").strip()
    if not PLATFORM_RE.match(platform):
        raise AuthorityError("PLATFORM_UNKNOWN", f"daemon platform is unknown: {platform!r}")
    return platform


def resolve_ops_platform(docker, platform=None):
    if platform:
        text = str(platform).strip()
        if not PLATFORM_RE.match(text):
            raise AuthorityError("PLATFORM_UNKNOWN", f"requested platform is invalid: {platform!r}")
        return text
    return resolve_daemon_platform(docker)


def resolve_remote_digest(registry, repo, platform, tag=None):
    if registry is None:
        raise AuthorityError("REGISTRY_UNAVAILABLE", "no registry resolver is configured for digest resolution")
    digest = registry.resolve(repo, platform, tag)
    if isinstance(digest, dict):
        digest = digest.get("digest") or ""
    digest = str(digest)
    if digest.startswith("sha256:"):
        digest = digest.split(":", 1)[1]
    if not DIGEST_HEX_RE.match(digest):
        raise AuthorityError("DIGEST_INVALID", f"registry returned an invalid digest for {repo}: {digest!r}")
    return digest


class DockerCliRegistry:
    """Resolve the target platform digest with ``docker manifest inspect``."""

    def __init__(self, docker, tag="latest"):
        self.docker = docker
        self.tag = tag

    def resolve(self, repo, platform, tag=None):
        use_tag = self.tag if tag in (None, "") else tag
        ref = f"{repo}:{use_tag}"
        rc, out, err = self.docker.run("manifest", "inspect", "--verbose", ref)
        if rc != 0:
            rc, out, err = self.docker.run("manifest", "inspect", ref)
        if rc != 0:
            if is_daemon_error(err):
                raise AuthorityError("DAEMON_UNREACHABLE", f"docker manifest inspect {ref}: {err.strip()}")
            raise AuthorityError("DIGEST_RESOLUTION_FAILED", f"docker manifest inspect {ref} failed: {err.strip()}")
        try:
            data = json.loads(out)
        except ValueError as exc:
            raise AuthorityError("DIGEST_RESOLUTION_FAILED", f"invalid manifest payload for {repo}: {exc}")
        digest = self._digest_from_payload(data, platform, ref)
        if digest:
            return digest
        raise AuthorityError("DIGEST_RESOLUTION_FAILED", f"unexpected manifest payload for {repo}")

    def _select_platform_digest(self, entries, platform, ref):
        matches = []
        unspecified = []
        for plat, digest in entries:
            os_name, arch, variant = plat
            if not digest:
                continue
            if _platform_matches(platform, os_name, arch, variant):
                matches.append(digest)
            elif _platform_matches(platform, os_name, arch, variant, allow_unspecified_variant=True) and not variant:
                unspecified.append(digest)
        chosen = matches or unspecified
        unique = []
        for digest in chosen:
            if digest not in unique:
                unique.append(digest)
        if len(unique) == 1:
            return unique[0]
        if not unique:
            raise AuthorityError("DIGEST_RESOLUTION_FAILED", f"platform {platform} not found in manifest for {ref}")
        raise AuthorityError(
            "DIGEST_RESOLUTION_FAILED",
            f"platform {platform} is ambiguous in manifest for {ref}",
        )

    def _digest_from_payload(self, data, platform, ref):
        if isinstance(data, list) and data:
            if all(isinstance(item, dict) and isinstance(item.get("Descriptor"), dict) for item in data):
                entries = []
                for item in data:
                    desc = item.get("Descriptor") or {}
                    plat = desc.get("platform") or item.get("platform") or {}
                    entries.append((_descriptor_platform(plat), str(desc.get("digest") or "")))
                return self._select_platform_digest(entries, platform, ref)
            data = data[0]
        if isinstance(data, dict) and isinstance(data.get("Descriptor"), dict):
            desc = data["Descriptor"]
            plat = desc.get("platform") or data.get("platform") or {}
            os_name, arch, variant = _descriptor_platform(plat)
            if os_name or arch:
                if not _platform_matches(platform, os_name, arch, variant, allow_unspecified_variant=True):
                    raise AuthorityError(
                        "DIGEST_RESOLUTION_FAILED",
                        f"platform {platform} does not match manifest platform for {ref}",
                    )
            digest = str(desc.get("digest") or "")
            if digest:
                return digest
        manifests = data.get("manifests") if isinstance(data, dict) else None
        if isinstance(manifests, list):
            entries = []
            for entry in manifests:
                plat = entry.get("platform") or {}
                entries.append((_descriptor_platform(plat), str(entry.get("digest") or "")))
            return self._select_platform_digest(entries, platform, ref)
        if isinstance(data, dict) and (
            data.get("schemaVersion") is not None
            or data.get("config")
            or data.get("layers")
            or data.get("mediaType")
            or data.get("architecture")
        ):
            payload_arch = str(data.get("architecture") or "")
            payload_os = str(data.get("os") or "")
            payload_variant = str(data.get("variant") or "")
            if payload_os or payload_arch:
                if not _platform_matches(
                    platform, payload_os, payload_arch, payload_variant, allow_unspecified_variant=True
                ):
                    raise AuthorityError(
                        "DIGEST_RESOLUTION_FAILED",
                        f"platform {platform} does not match single-arch manifest for {ref}",
                    )
            # Single-arch payloads often omit Descriptor. Hash the raw manifest
            # bytes of this exact ref; never re-serialize JSON or switch tags.
            rc, out, err = self.docker.run("buildx", "imagetools", "inspect", "--raw", ref)
            if rc == 0 and out:
                import hashlib

                raw = out.encode("utf-8") if isinstance(out, str) else out
                return "sha256:" + hashlib.sha256(raw).hexdigest()
            raise AuthorityError(
                "DIGEST_RESOLUTION_FAILED",
                f"single-arch manifest for {ref} did not include a digest",
            )
        return ""


def pin_services(
    project,
    services,
    image_refs,
    *,
    authority_root,
    docker,
    registry,
    platform=None,
    policy="missing",
    tx_id="tx",
    base_compose=None,
    fsync_parent=fsync_dir,
    ownership_guard=None,
    written=None,
):
    """Digest-first pull and project-owned tag pinning for the given services.

    Shared floating ``:latest`` references are never pulled or retagged: only
    the private candidate compose (``<repo>@sha256:<digest>``) is pulled and the
    resulting image id is tagged ``mega2-active/<project>/<service>:current``.
    """
    compose = _compose_gen()
    platform = resolve_ops_platform(docker, platform)
    policy = compose.effective_pull_policy(policy, pinned=False)
    targets = sorted(dict.fromkeys(services))
    report = {"digest_refs": {}, "pulled": [], "candidate_compose": None, "policy": policy, "platform": platform}
    if not targets:
        return {}, report
    resolved = {}
    local_pins = {}
    for service in targets:
        if service not in image_refs:
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", f"no image reference configured for service {service}")
        ref = image_refs[service]
        if re.fullmatch(r"sha256:[0-9a-f]{64}", ref):
            id_hex = ref.split("sha256:", 1)[1]
            local_image = inspect_image(docker, ref)
            if _usable_image(local_image, platform) and _normalize_image_id(local_image["Id"]) == id_hex:
                local_pins[service] = {
                    "ref": ref,
                    "digest": id_hex,
                    "image_id": id_hex,
                    "image": local_image,
                }
                continue
            raise AuthorityError(
                "PINNED_IMAGE_MISSING",
                f"image {ref} is missing locally under pull policy {policy}",
            )
        repo, tag, digest = _split_ref(ref)
        if digest:
            digest_ref = f"{repo}@sha256:{digest}"
            local_image = inspect_image(docker, digest_ref)
            if local_image is None:
                local_image = inspect_image(docker, ref) if "@sha256:" in ref else None
            if _usable_image(local_image, platform):
                local_pins[service] = {
                    "ref": ref,
                    "digest": digest,
                    "image_id": _normalize_image_id(local_image["Id"]),
                    "image": local_image,
                }
                continue
            if policy == "never":
                raise AuthorityError(
                    "PINNED_IMAGE_MISSING",
                    f"image {digest_ref} is missing locally under pull policy never",
                )
            resolved[service] = digest
            continue
        local_image = inspect_image(docker, ref)
        if policy in ("missing", "never") and _usable_image(local_image, platform):
            local_digest = _local_repo_digest(local_image, repo)
            if local_digest:
                local_pins[service] = {
                    "ref": ref,
                    "digest": local_digest,
                    "image_id": _normalize_image_id(local_image["Id"]),
                    "image": local_image,
                }
                continue
        if policy == "never":
            raise AuthorityError("PINNED_IMAGE_MISSING", f"image {ref} is missing locally under pull policy never")
        resolved[service] = resolve_remote_digest(registry, repo, platform, tag or "latest")
    digest_refs = {service: f"{_repo_of(image_refs[service])}@sha256:{resolved[service]}" for service in resolved}
    report["digest_refs"] = digest_refs
    if digest_refs:
        candidate = Path(authority_root) / f"candidate-compose-{tx_id}.yml"
        report["candidate_compose"] = str(candidate)
        text = compose.render_candidate_compose(digest_refs, platform=platform)
        _durable_write(candidate, text.encode("utf-8"), mode=0o600, fsync_parent=fsync_parent)
        files = []
        if base_compose:
            files.append(str(base_compose))
        files.append(str(candidate))
        argv = ["compose", "-p", project]
        for path in files:
            argv.extend(["-f", path])
        argv.append("pull")
        argv.extend(sorted(digest_refs))
        primary_error = None
        try:
            rc, out, err = docker.run(*argv)
            if rc != 0:
                if is_daemon_error(err):
                    raise AuthorityError("DAEMON_UNREACHABLE", err.strip())
                raise AuthorityError(
                    "PINNED_PULL_FAILED", f"digest-first pull failed: {err.strip() or out.strip()}"
                )
            report["pulled"] = sorted(digest_refs)
            for service, dref in sorted(digest_refs.items()):
                image = inspect_image(docker, dref)
                if image is None or not image.get("Id"):
                    raise AuthorityError("PINNED_PULL_FAILED", f"digest image {dref} is missing after pull")
                local_pins[service] = {
                    "ref": image_refs[service],
                    "digest": resolved[service],
                    "image_id": _normalize_image_id(image["Id"]),
                    "image": image,
                }
        except Exception as exc:
            primary_error = exc
            raise
        finally:
            try:
                candidate.unlink()
                fsync_parent(candidate.parent)
            except OSError as cleanup_exc:
                if primary_error is None:
                    raise AuthorityError(
                        "CANDIDATE_CLEANUP_FAILED",
                        f"cannot remove candidate compose {candidate}: {cleanup_exc}",
                    )
    if ownership_guard is not None:
        ownership_guard()
    # Validate the whole batch before publishing any project tag.
    for service in targets:
        if not _usable_image(local_pins[service]["image"], platform):
            raise AuthorityError("PLATFORM_MISMATCH", f"image for {service} lacks evidence for {platform}")
    pinned = {}
    for service in targets:
        info = local_pins[service]
        image_id = _normalize_image_id(info["image_id"])
        if not re.fullmatch(r"[0-9a-f]{64}", image_id or ""):
            raise AuthorityError("PIN_FAILED", f"image id for {service} is not a 64-hex id")
        tag = pinned_tag(project, service)
        # Re-check ownership immediately before every forward tag mutation.
        if ownership_guard is not None:
            ownership_guard()
        rc, out, err = docker.run("image", "tag", image_id, tag)
        if rc != 0:
            raise AuthorityError("PIN_FAILED", f"cannot tag {service} as {tag}: {err.strip() or out.strip()}")
        if written is not None:
            # Record the intended id at write time; ownership is never inferred
            # from the post-failure state of the tag.
            written[service] = image_id
        repo = _repo_of(info["ref"])
        digest_ref = f"{repo}@sha256:{info['digest']}"
        pinned[service] = {
            "image_ref": info["ref"],
            "image_id": image_id,
            "digest": "sha256:" + info["digest"],
            "digest_ref": digest_ref,
            "repo_digests": [digest_ref],
            "current_tag": tag,
            # The container platform the digest was resolved for. A read-only
            # comparison must never fall back to the checking host's platform.
            "platform": platform,
        }
    return pinned, report


@contextmanager
def pinned_images_lock(authority_root):
    """Serialize pin publication for one authority root."""
    root = Path(authority_root)
    if not root.is_dir():
        raise AuthorityError("AUTHORITY_CONFLICT", "authority root is missing")
    lock_path = root / PINNED_IMAGES_LOCK_NAME
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _bind_manifest_identity(manifest_doc, project, authority_root):
    if manifest_doc is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest missing")
    if str(manifest_doc.get("project") or "") != str(project):
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest project does not match the requested project")
    recorded_root = str(manifest_doc.get("authority_root") or "")
    if not recorded_root or not _same_root(recorded_root, authority_root):
        raise AuthorityError("AUTHORITY_CONFLICT", "manifest authority_root does not match the requested root")
    return manifest_doc


def _reload_manifest_for_pin(authority_root, manifest_doc, project):
    path = manifest_path(authority_root)
    disk = load_manifest(path) if path.exists() else None
    current = disk if disk is not None else manifest_doc
    current = _bind_manifest_identity(current, project, authority_root)
    supplied_tx = None if manifest_doc is None else manifest_doc.get("authority_tx_id")
    disk_tx = None if disk is None else disk.get("authority_tx_id")
    if disk is not None and supplied_tx is not None and disk_tx is not None and supplied_tx != disk_tx:
        raise AuthorityError("AUTHORITY_CONFLICT", "stale manifest transaction; reload under the pin lock")
    return current


def record_compose_baseline(authority_root, base_compose, *, fsync_parent=fsync_dir):
    """Persist the deploy-time base Compose bytes and their SHA-256.

    `update --check` compares the current official template against this
    recorded baseline. Only deployment-time code writes it; the read-only
    check never does.
    """
    data = Path(base_compose).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    root = Path(authority_root)
    write_private_atomic(root / "official-base-compose.yml", data, mode=0o600, fsync_parent=fsync_parent)
    write_private_atomic(
        root / "compose-baseline.sha256", (digest + "\n").encode("utf-8"), mode=0o600, fsync_parent=fsync_parent
    )
    return digest


def prepare_first_deploy_pins(
    image_refs,
    *,
    project,
    authority_root,
    manifest_doc,
    docker,
    registry,
    platform=None,
    policy="missing",
    tx_id="tx",
    base_compose=None,
    mode=None,
    registry_kind=None,
    release_evidence=None,
    now=None,
    fsync_parent=fsync_dir,
    already_locked=False,
    ownership_guard=None,
):
    """First deploy with no pinned_images: digest-first pull, pin and override."""

    def body():
        current = _reload_manifest_for_pin(authority_root, manifest_doc, project)
        existing = dict((current or {}).get("pinned_images") or {})
        if existing:
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", "deployment already has pinned images")
        services = sorted(image_refs)
        pinned, report = pin_services(
            project,
            services,
            image_refs,
            authority_root=authority_root,
            docker=docker,
            registry=registry,
            platform=platform,
            policy=policy,
            tx_id=tx_id,
            base_compose=base_compose,
            fsync_parent=fsync_parent,
            ownership_guard=ownership_guard,
        )
        if ownership_guard is not None:
            ownership_guard()
        override = write_pinned_override(authority_root, project, services, fsync_parent=fsync_parent)
        updated = copy.deepcopy(current)
        updated["pinned_images"] = pinned
        updated["platform"] = platform
        if mode is not None:
            updated["mode"] = mode
        if registry_kind is not None:
            updated["registry_kind"] = registry_kind
        if release_evidence is not None:
            updated["release_evidence"] = list(release_evidence)
        if base_compose:
            updated["compose_baseline_sha256"] = record_compose_baseline(
                authority_root, base_compose, fsync_parent=fsync_parent
            )
        written = sync_manifest_durable(
            manifest_path(authority_root), updated, fsync_parent=fsync_parent, now=now,
            ownership_guard=ownership_guard,
        )
        return {"manifest": written, "pinned": pinned, "override": str(override), "report": report}

    if already_locked:
        return body()
    with pinned_images_lock(authority_root):
        return body()


def _verify_pinned_current_tags(project, pinned_images, docker, *, recoverable_missing=None):
    """Fail closed unless every :current tag matches the pinned image id."""
    allowed = set(recoverable_missing or [])
    for service, entry in sorted((pinned_images or {}).items()):
        tag_ref = pinned_tag(project, service)
        tag = inspect_image(docker, tag_ref)
        if tag is None or not tag.get("Id"):
            if service in allowed:
                pinned_id = _normalize_image_id(entry.get("image_id"))
                pinned_image = _inspect_pinned_image(docker, pinned_id) if pinned_id else None
                if pinned_image is not None and _image_ids_equal(pinned_image.get("Id"), pinned_id):
                    continue
            raise AuthorityError(
                "CURRENT_TAG_UNVERIFIED",
                f"{tag_ref} is missing; refusing to fall back to a floating pull",
            )
        if not _image_ids_equal(tag.get("Id"), entry.get("image_id")):
            raise AuthorityError(
                "CURRENT_TAG_UNVERIFIED",
                f"{tag_ref} does not match the pinned image id",
            )


def plan_pull_policy(pull, manifest_doc, config_refs, *, project, authority_root, docker, recoverable_missing=None):
    """Downgrade every pull to ``--pull never`` when all pinned refs match."""
    policy = _compose_gen().effective_pull_policy(pull, pinned=False)
    pinned_images = (manifest_doc or {}).get("pinned_images") or {}
    plan = {
        "requested_pull": policy,
        "cli_pull": policy,
        "skip_explicit_pull": False,
        "override_file": None,
        "pinned": False,
    }
    if not pinned_images:
        return plan
    _bind_manifest_identity(manifest_doc, project, authority_root)
    if not _download_pull().should_downgrade(pinned_images, config_refs):
        return plan
    _verify_pinned_current_tags(project, pinned_images, docker, recoverable_missing=recoverable_missing)
    plan["skip_explicit_pull"] = True
    plan["cli_pull"] = "never"
    plan["pinned"] = True
    plan["override_file"] = str(override_path(authority_root))
    return plan


def compose_up_argv_for(op, project, files, services, *, pull, plan):
    registry = OPERATIONS.get(op)
    if registry is None or registry.get("compose_op") is None:
        raise AuthorityError("UNKNOWN_OPERATION", f"operation {op!r} has no compose start command")
    if not registry.get("pull_downgrade"):
        raise AuthorityError("UNKNOWN_OPERATION", f"operation {op!r} does not downgrade pulls")
    compose = _compose_gen()
    pinned = bool(plan.get("pinned"))
    effective_files = list(files)
    override = plan.get("override_file")
    if pinned and override:
        # Compose merges in order; the canonical pin override must win last.
        effective_files = [item for item in effective_files if str(item) != str(override)]
        effective_files.append(override)
    return compose.compose_up_args(
        project, effective_files, services, op=registry["compose_op"], pull=pull, pinned=pinned
    )


def plan_regular_entry(
    op,
    project,
    files,
    services,
    image_refs,
    *,
    pull,
    authority_root,
    manifest_doc,
    docker,
    accept_image_drift=False,
    recover_tags=True,
    already_locked=False,
    ownership_guard=None,
    registry=None,
    platform=None,
    tx_id="tx-repin",
    base_compose=None,
    now=None,
):
    """Plan a deploy/start/rebuild entry through the mandatory drift guard."""
    return plan_pinned_entry(
        op,
        project,
        files,
        services,
        image_refs,
        pull=pull,
        authority_root=authority_root,
        manifest_doc=manifest_doc,
        docker=docker,
        accept_image_drift=accept_image_drift,
        recover_tags=recover_tags,
        already_locked=already_locked,
        ownership_guard=ownership_guard,
        registry=registry,
        platform=platform,
        tx_id=tx_id,
        base_compose=base_compose,
        now=now,
    )


DIGEST_REF_RE = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")


def _update_cli_enabled():
    try:
        updater = _load_sibling("updater")
    except Exception:
        return False
    return getattr(updater, "UPDATE_CLI_OPEN", False) is True


def update_guidance_enabled():
    """Update hints follow the shipped operations table or opened update CLI."""
    entry = OPERATIONS.get("update") or {}
    return bool(entry.get("enabled")) or _update_cli_enabled()


def _drift_action():
    if update_guidance_enabled():
        return "Run `deploy-local.sh update` or re-run with --accept-image-drift."
    return ("Re-run with --accept-image-drift to authorize the digest change, "
            "or use `manifest image-check --accept-image-drift` to report the drift.")


def drift_blocked_hint(project, service):
    return f"Configured image reference for {service} in project {project} drifted from the pinned manifest. {_drift_action()}"


def _inspect_pinned_image(docker, pinned_id):
    image = inspect_image(docker, pinned_id)
    if image is not None:
        return image
    bare = _normalize_image_id(pinned_id)
    if not bare:
        return None
    if bare != str(pinned_id):
        image = inspect_image(docker, bare)
        if image is not None:
            return image
    return inspect_image(docker, "sha256:" + bare)


def _digest_ref_parts(text):
    value = str(text or "")
    if not DIGEST_REF_RE.match(value):
        return None
    repo, digest_hex = value.split("@sha256:", 1)
    return repo, digest_hex


def validated_pin_metadata(service, entry):
    """Return normalized pin fields or fail closed before any mutation."""
    if not isinstance(entry, dict):
        raise AuthorityError("PIN_METADATA_INVALID", f"pinned metadata for {service} is incomplete")
    image_ref = str(entry.get("image_ref") or "")
    image_id = _normalize_image_id(entry.get("image_id"))
    digest = str(entry.get("digest") or "")
    digest_hex = digest.split(":", 1)[1] if digest.startswith("sha256:") else digest
    digest_ref = str(entry.get("digest_ref") or "")
    if not image_ref or not re.fullmatch(r"[0-9a-f]{64}", image_id or ""):
        raise AuthorityError("PIN_METADATA_INVALID", f"pinned image id for {service} is not a full sha256 id")
    try:
        expected_repo, _ref_tag, ref_digest_hex = _split_ref(image_ref)
    except ValueError as exc:
        raise AuthorityError("PIN_METADATA_INVALID", f"pinned image_ref for {service} is invalid") from exc
    if not expected_repo:
        raise AuthorityError("PIN_METADATA_INVALID", f"pinned image_ref for {service} has no repository")
    matching = []
    for item in entry.get("repo_digests") or []:
        parts = _digest_ref_parts(item)
        if parts is None:
            continue
        repo, item_hex = parts
        if repo != expected_repo:
            continue
        if item_hex not in matching:
            matching.append(item_hex)
    if len(matching) > 1:
        raise AuthorityError(
            "PIN_METADATA_INVALID",
            f"pinned repo_digests for {service} name more than one digest for {expected_repo}",
        )
    if not DIGEST_HEX_RE.match(digest_hex or ""):
        if len(matching) != 1:
            raise AuthorityError(
                "PIN_METADATA_INVALID",
                f"pinned digest metadata for {service} is incomplete; refusing a floating recovery hint",
            )
        digest_hex = matching[0]
    elif matching and matching[0] != digest_hex:
        raise AuthorityError(
            "PIN_METADATA_INVALID",
            f"pinned digest for {service} does not match the repository digest",
        )
    if ref_digest_hex and ref_digest_hex != digest_hex:
        # An explicit digest inside image_ref is authoritative: never recover or
        # hint another immutable digest for the same repository.
        raise AuthorityError(
            "PIN_METADATA_INVALID",
            f"pinned image_ref for {service} names digest {ref_digest_hex} "
            f"instead of the resolved pinned digest {digest_hex}",
        )
    if digest_ref:
        parts = _digest_ref_parts(digest_ref)
        if parts is None or parts[0] != expected_repo or parts[1] != digest_hex:
            raise AuthorityError(
                "PIN_METADATA_INVALID",
                f"pinned digest_ref for {service} is not an immutable reference for {expected_repo}",
            )
    else:
        digest_ref = f"{expected_repo}@sha256:{digest_hex}"
        if not DIGEST_REF_RE.match(digest_ref):
            raise AuthorityError("PIN_METADATA_INVALID", f"cannot form an immutable digest reference for {service}")
    return {"image_ref": image_ref, "image_id": image_id, "digest_hex": digest_hex, "digest_ref": digest_ref}


def pinned_entry_digest_ref(entry):
    return validated_pin_metadata("service", entry)["digest_ref"]


def pinned_image_missing_message(project, service, entry):
    digest_ref = validated_pin_metadata(service, entry)["digest_ref"]
    return (
        f"Pinned image for {service} in project {project} is missing locally "
        f"({entry.get('image_id', '')}). Restore it with `docker pull {digest_ref}` and re-run."
    )


def check_image_drift(
    manifest_doc,
    config_refs,
    docker,
    *,
    project=None,
    authority_root=None,
    accept_image_drift=False,
    recover_tags=True,
    already_locked=False,
):
    """Pre-pull drift guard. Tag recovery requires lock ownership and a fresh read."""
    project = project or (manifest_doc or {}).get("project")
    authority_root = authority_root or (manifest_doc or {}).get("authority_root")
    if not project or not authority_root:
        raise AuthorityError("AUTHORITY_CONFLICT", "project and authority root are required")

    def body():
        current = _reload_manifest_for_pin(authority_root, manifest_doc, project)
        validate_manifest(current)
        pinned_images = current.get("pinned_images") or {}
        report = {
            "project": project,
            "drift": [],
            "recovered_tags": [],
            "recoverable_tags": [],
            "missing": [],
            "unpinned": [],
            "accept_image_drift": bool(accept_image_drift),
        }
        if not pinned_images:
            return report
        validated = {}
        for service, entry in pinned_images.items():
            validated[service] = validated_pin_metadata(service, entry)
        for service in sorted(config_refs):
            ref = config_refs[service]
            if service not in pinned_images:
                report["unpinned"].append(service)
                continue
            if ref != validated[service]["image_ref"]:
                report["drift"].append(
                    {
                        "service": service,
                        "reason": "config_ref_drift",
                        "config_ref": ref,
                        "pinned_ref": validated[service]["image_ref"],
                    }
                )
        missing = sorted(service for service in pinned_images if service not in config_refs)
        report["missing"] = list(missing)
        if report["unpinned"] and not accept_image_drift:
            raise AuthorityError(
                "UNPINNED_SERVICE_DRIFT",
                "Active services include unpinned names for project "
                + str(project)
                + ": "
                + ", ".join(report["unpinned"])
                + ". Re-run with --accept-image-drift after reviewing the drift.",
            )
        if missing and not accept_image_drift:
            raise AuthorityError(
                "IMAGE_DRIFT_BLOCKED",
                "Active services do not match the pinned set for project "
                + str(project)
                + ". Re-run `manifest image-check --accept-image-drift` to report the mismatch.",
            )
        if report["drift"] and not accept_image_drift:
            first = report["drift"][0]
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", drift_blocked_hint(project, first["service"]))
        drifted_services = {item["service"] for item in report["drift"]}
        for service in sorted(pinned_images):
            if service in drifted_services or service not in config_refs:
                continue
            meta = validated[service]
            tag = pinned_tag(project, service)
            pinned_id = meta["image_id"]
            tag_image = inspect_image(docker, tag)
            if tag_image is not None and not _image_ids_equal(tag_image.get("Id"), pinned_id):
                if not accept_image_drift:
                    raise AuthorityError(
                        "IMAGE_DRIFT_BLOCKED",
                        f"Project tag {tag} points to image id {tag_image.get('Id')} instead of the pinned {pinned_id}. "
                        + _drift_action(),
                    )
                # A redirected tag never masks a missing pinned image: verify the
                # original pinned id before authorizing this redirect.
                pinned_image = _inspect_pinned_image(docker, pinned_id)
                if pinned_image is None or not _image_ids_equal(pinned_image.get("Id"), pinned_id):
                    raise AuthorityError(
                        "PINNED_IMAGE_MISSING",
                        pinned_image_missing_message(project, service, pinned_images[service]),
                    )
                report["drift"].append(
                    {"service": service, "reason": "current_tag_redirected", "tag_image_id": str(tag_image.get("Id"))}
                )
                continue
            if tag_image is None:
                pinned_image = _inspect_pinned_image(docker, pinned_id)
                if pinned_image is None or not _image_ids_equal(pinned_image.get("Id"), pinned_id):
                    # Matching refs stay PINNED_IMAGE_MISSING even when drift was accepted.
                    raise AuthorityError(
                        "PINNED_IMAGE_MISSING",
                        pinned_image_missing_message(project, service, pinned_images[service]),
                    )
                if recover_tags:
                    rc, out, err = docker.run("image", "tag", pinned_id, tag)
                    if rc != 0:
                        raise AuthorityError("PIN_FAILED", f"cannot restore {tag}: {err.strip() or out.strip()}")
                    restored = inspect_image(docker, tag)
                    if restored is None or not _image_ids_equal(restored.get("Id"), pinned_id):
                        raise AuthorityError("PIN_FAILED", f"restored tag {tag} does not match the pinned image id")
                    report["recovered_tags"].append(service)
                else:
                    report["recoverable_tags"].append(service)
        return report

    if recover_tags and not already_locked:
        with pinned_images_lock(authority_root):
            return body()
    return body()


def _snapshot_current_tags(docker, project, services):
    """Snapshot every ``:current`` tag id. Returns ``(snapshots, errors)``.

    One failed inspection must not hide the remaining services.
    """
    snapshots = {}
    errors = {}
    for service in services:
        tag = pinned_tag(project, service)
        try:
            image = inspect_image(docker, tag)
        except Exception as exc:  # noqa: BLE001 - isolate per-service inspect failures
            snapshots[service] = None
            errors[service] = f"{tag}: {exc}"
            continue
        snapshots[service] = None if image is None else str(image.get("Id") or "")
    return snapshots, errors


def _tag_image_id(docker, tag):
    image = inspect_image(docker, tag)
    if image is None or not image.get("Id"):
        return None
    return str(image.get("Id"))


def _restore_current_tags(docker, project, snapshots, written, *, ownership_guard=None, unreadable=None):
    """Restore only tags this transaction still owns.

    Returns ``(failed, errors)``. A tag this transaction never wrote is never
    touched, a tag that disappeared while owned is reported as a conflict
    instead of being recreated, and one failed inspection must not suppress the
    remaining independent restorations.
    """
    failed = []
    errors = {}
    unreadable = unreadable or {}
    for service, previous in snapshots.items():
        tag = pinned_tag(project, service)
        if service in unreadable:
            failed.append(service)
            errors[service] = f"{tag} could not be snapshotted before the transaction ({unreadable[service]})"
            continue
        try:
            current = _tag_image_id(docker, tag)
        except Exception as exc:  # noqa: BLE001 - isolate per-service inspect failures
            failed.append(service)
            errors[service] = f"{tag}: {exc}"
            continue
        expected = written.get(service)
        if expected is None:
            # Never written by this transaction: preserve another writer's tag.
            if (previous is None and current is None) or (
                previous is not None and current is not None and _image_ids_equal(current, previous)
            ):
                continue
            failed.append(service)
            errors[service] = f"{tag} was changed outside this transaction"
            continue
        if current is None:
            failed.append(service)
            errors[service] = f"{tag} disappeared while this transaction owned it"
            continue
        if not _image_ids_equal(current, expected):
            failed.append(service)
            errors[service] = f"{tag} no longer points to the id this transaction wrote"
            continue
        # Re-check ownership immediately before every compensating mutation.
        if ownership_guard is not None:
            ownership_guard()
        try:
            if previous is None:
                rc, _out, _err = docker.run("image", "rm", "-f", tag)
                if rc != 0 or _tag_image_id(docker, tag) is not None:
                    failed.append(service)
                    errors[service] = f"cannot remove {tag}"
                continue
            rc, _out, _err = docker.run("image", "tag", previous, tag)
            restored = _tag_image_id(docker, tag)
            if rc != 0 or restored is None or not _image_ids_equal(restored, previous):
                failed.append(service)
                errors[service] = f"cannot restore {tag}"
        except Exception as exc:  # noqa: BLE001 - isolate per-service restore failures
            failed.append(service)
            errors[service] = f"{tag}: {exc}"
    return failed, errors


def _pinned_override_matches(override_file, project, services):
    """True when the on-disk override renders exactly the active pinned service set."""
    try:
        actual = override_file.read_bytes()
    except OSError:
        return False
    for bypass in (False, True):
        expected = render_pinned_override(project, services, bypass_website_db_init=bypass)
        if actual == expected.encode("utf-8"):
            return True
    return False


def _restore_override(override_file, previous_override, fsync_parent):
    if previous_override is None:
        if override_file.exists():
            override_file.unlink()
            fsync_parent(override_file.parent)
        return not override_file.exists()
    write_private_atomic(override_file, previous_override, mode=0o600, fsync_parent=fsync_parent)
    return override_file.read_bytes() == previous_override


def _published_repin(authority_root, updated, previous_tx):
    path = manifest_path(authority_root)
    if not path.is_file():
        return False
    try:
        disk = load_manifest(path)
    except AuthorityError:
        return False
    if not isinstance(disk, dict):
        return False
    disk_tx = disk.get("authority_tx_id")
    if not isinstance(disk_tx, int) or isinstance(disk_tx, bool) or disk_tx <= previous_tx:
        return False
    return disk.get("pinned_images") == updated.get("pinned_images") and disk.get(
        "inactive_pinned_images"
    ) == updated.get("inactive_pinned_images")


def repin_with_accept(
    project,
    config_refs,
    services,
    *,
    authority_root,
    manifest_doc,
    docker,
    registry,
    platform=None,
    tx_id="repin",
    base_compose=None,
    policy="always",
    now=None,
    fsync_parent=fsync_dir,
    already_locked=False,
    retired=None,
    ownership_guard=None,
):
    """Re-pin drifted, redirected or newly added services digest-first under the pin lock."""

    def body():
        current = _reload_manifest_for_pin(authority_root, manifest_doc, project)
        if registry is None:
            raise AuthorityError("REGISTRY_UNAVAILABLE", "re-pin requires a registry resolver")
        if policy != "always":
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", "accepted re-pin must resolve the remote digest")
        if ownership_guard is not None:
            ownership_guard()
        targets = sorted(dict.fromkeys(services))
        active = sorted(config_refs)
        snapshots, snapshot_errors = _snapshot_current_tags(docker, project, targets)
        override_file = override_path(authority_root)
        previous_override = override_file.read_bytes() if override_file.exists() else None
        previous_tx = int(current.get("authority_tx_id") or 0)
        pinned = {}
        report = {}
        written = {}
        updated = None
        mutated = False
        override_replaced = False
        try:
            if targets:
                mutated = True
                pinned, report = pin_services(
                    project,
                    targets,
                    config_refs,
                    authority_root=authority_root,
                    docker=docker,
                    registry=registry,
                    platform=platform,
                    policy="always",
                    tx_id=tx_id,
                    base_compose=base_compose,
                    fsync_parent=fsync_parent,
                    ownership_guard=ownership_guard,
                    written=written,
                )
            updated = copy.deepcopy(current)
            all_pinned = dict(updated.get("pinned_images") or {})
            all_pinned.update(pinned)
            inactive = dict(updated.get("inactive_pinned_images") or {})
            retired_names = set(retired or [])
            kept = {}
            for service, entry in all_pinned.items():
                if service in config_refs and service not in retired_names:
                    kept[service] = entry
                else:
                    inactive[service] = entry
            for service in list(inactive):
                if service in kept:
                    inactive.pop(service, None)
            updated["pinned_images"] = kept
            updated["inactive_pinned_images"] = inactive
            if ownership_guard is not None:
                ownership_guard()
            # Track the override replacement independently: a failure inside
            # write_pinned_override can still leave replaced bytes on disk.
            override_replaced = True
            mutated = True
            write_pinned_override(authority_root, project, active, fsync_parent=fsync_parent)
            if not _pinned_override_matches(override_file, project, active):
                raise AuthorityError(
                    "PIN_FAILED",
                    f"pinned override {override_file} does not match the active pinned service set",
                )
            if ownership_guard is not None:
                ownership_guard()
            written_manifest = sync_manifest_durable(
                manifest_path(authority_root),
                updated,
                fsync_parent=fsync_parent,
                now=now,
                ownership_guard=ownership_guard,
            )
        except Exception as exc:
            if updated is not None and _published_repin(authority_root, updated, previous_tx):
                raise
            if not mutated:
                raise
            if ownership_guard is not None:
                try:
                    ownership_guard()
                except Exception as owner_exc:
                    raise AuthorityError(
                        "REPIN_ROLLBACK_BLOCKED",
                        "re-pin lost lock ownership before compensation; manual recovery is required",
                    ) from owner_exc
            try:
                _failed, tag_errors = _restore_current_tags(
                    docker,
                    project,
                    snapshots,
                    written,
                    ownership_guard=ownership_guard,
                    unreadable=snapshot_errors,
                )
            except Exception as owner_exc:
                raise AuthorityError(
                    "REPIN_ROLLBACK_BLOCKED",
                    "re-pin lost lock ownership during compensation; manual recovery is required",
                ) from owner_exc
            override_ok = True
            if override_replaced:
                try:
                    override_ok = _restore_override(override_file, previous_override, fsync_parent)
                except OSError:
                    override_ok = False
            problems = [f"{service}: {message}" for service, message in sorted(tag_errors.items())]
            if not override_ok:
                problems.append(f"override: {override_file}")
            if problems:
                raise AuthorityError(
                    "REPIN_ROLLBACK_INCOMPLETE",
                    "re-pin rollback did not restore " + "; ".join(problems),
                ) from exc
            raise
        return {"manifest": written_manifest, "pinned": pinned, "override": str(override_file), "report": report}

    if already_locked:
        return body()
    with pinned_images_lock(authority_root):
        return body()


def _revalidate_pinned_apply(entry, project, image_refs, authority_root, docker):
    plan = entry.get("pull_plan") or {}
    pinned_doc = entry.get("manifest") or {}
    pins = (pinned_doc.get("pinned_images") if isinstance(pinned_doc, dict) else None) or {}
    if not pins:
        path = manifest_path(authority_root)
        disk = load_manifest(path) if path.exists() else None
        pins = (disk or {}).get("pinned_images") or {}
    if not pins:
        return
    if set(pins) != set(image_refs) or any(image_refs[service] != pins[service].get("image_ref") for service in pins):
        raise AuthorityError("IMAGE_DRIFT_BLOCKED", drift_blocked_hint(project, sorted(set(pins) | set(image_refs))[0]))
    if not plan.get("pinned") or plan.get("cli_pull") != "never" or not plan.get("override_file"):
        raise AuthorityError("IMAGE_DRIFT_BLOCKED", "pinned apply lost its override or pull downgrade")
    argv = list(entry.get("argv") or [])
    if "--pull" not in argv or argv[argv.index("--pull") + 1] != "never":
        raise AuthorityError("IMAGE_DRIFT_BLOCKED", "pinned apply refused a floating pull")
    if str(plan["override_file"]) not in [str(item) for item in argv]:
        raise AuthorityError("IMAGE_DRIFT_BLOCKED", "pinned apply omitted the pinned override")
    for service, pin in pins.items():
        meta = validated_pin_metadata(service, pin)
        tag_image = inspect_image(docker, pinned_tag(project, service))
        if tag_image is None or not _image_ids_equal(tag_image.get("Id"), meta["image_id"]):
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", f"pinned tag for {service} was lost or redirected before apply")


def plan_pinned_entry(
    op,
    project,
    files,
    services,
    image_refs,
    *,
    pull,
    authority_root,
    manifest_doc,
    docker,
    accept_image_drift=False,
    recover_tags=True,
    already_locked=False,
    ownership_guard=None,
    registry=None,
    platform=None,
    tx_id="tx-repin",
    base_compose=None,
    now=None,
):
    """Drift guard first, optional digest-first re-pin, then compose argv."""
    if op not in OPERATIONS or OPERATIONS[op].get("compose_op") is None:
        raise AuthorityError("UNKNOWN_OPERATION", f"unknown operations command {op!r}")
    drift = check_image_drift(
        manifest_doc,
        image_refs,
        docker,
        project=project,
        authority_root=authority_root,
        accept_image_drift=accept_image_drift,
        recover_tags=recover_tags,
        already_locked=already_locked,
    )
    current = load_manifest(manifest_path(authority_root)) or manifest_doc
    repinned = None
    needs_repin = bool(drift["drift"] or drift["unpinned"] or drift.get("retired") or drift.get("missing"))
    if accept_image_drift and needs_repin:
        if not recover_tags:
            raise AuthorityError(
                "IMAGE_DRIFT_BLOCKED",
                "read-only planning cannot re-pin accepted image drift",
            )
        if registry is None:
            raise AuthorityError(
                "IMAGE_DRIFT_BLOCKED",
                "accepted image drift cannot fall back to an unpinned floating pull",
            )
        targets = sorted({item["service"] for item in drift["drift"]} | set(drift["unpinned"]))
        repinned = repin_with_accept(
            project,
            image_refs,
            targets,
            authority_root=authority_root,
            manifest_doc=manifest_doc,
            docker=docker,
            registry=registry,
            platform=platform,
            tx_id=tx_id,
            base_compose=base_compose,
            policy="always",
            now=now,
            already_locked=already_locked,
            retired=drift.get("retired") or [],
            ownership_guard=ownership_guard,
        )
        current = repinned["manifest"]
        drift = check_image_drift(
            current,
            image_refs,
            docker,
            project=project,
            authority_root=authority_root,
            accept_image_drift=False,
            recover_tags=recover_tags,
            already_locked=already_locked,
        )
        if drift["drift"] or drift["unpinned"] or drift.get("retired") or drift.get("missing"):
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", "re-pin did not clear image drift")
    elif drift["drift"] or drift["unpinned"] or drift.get("retired") or drift.get("missing"):
        raise AuthorityError(
            "IMAGE_DRIFT_BLOCKED",
            "accepted image drift cannot fall back to an unpinned floating pull",
        )
    current = load_manifest(manifest_path(authority_root)) or current
    recoverable = list(drift.get("recoverable_tags") or []) if not recover_tags else []
    try:
        plan = plan_pull_policy(
            pull,
            current,
            image_refs,
            project=project,
            authority_root=authority_root,
            docker=docker,
            recoverable_missing=recoverable,
        )
    except AuthorityError as exc:
        if exc.code == "CURRENT_TAG_UNVERIFIED":
            raise AuthorityError(
                "IMAGE_DRIFT_BLOCKED",
                f"pinned tag verification failed before apply: {exc.message}",
            ) from exc
        raise
    if current.get("pinned_images") and (not plan.get("pinned") or plan.get("cli_pull") != "never"):
        raise AuthorityError("IMAGE_DRIFT_BLOCKED", "pinned apply refused a floating pull")
    if current.get("pinned_images"):
        override_file = override_path(authority_root)
        if override_file.exists() and not _pinned_override_matches(override_file, project, sorted(image_refs)):
            raise AuthorityError(
                "IMAGE_DRIFT_BLOCKED",
                f"pinned override {override_file} does not match the active pinned service set; "
                "refusing to apply an inconsistent override",
            )
    argv = compose_up_argv_for(op, project, files, services, pull=pull, plan=plan)
    entry = {
        "op": op,
        "drift": drift,
        "repinned": repinned,
        "pull_plan": plan,
        "argv": argv,
        "manifest": current,
    }
    if current.get("pinned_images") and recover_tags:
        _revalidate_pinned_apply(entry, project, image_refs, authority_root, docker)
    elif current.get("pinned_images") and not recoverable:
        _revalidate_pinned_apply(entry, project, image_refs, authority_root, docker)
    return entry


def preflight_existing_pin_refs(authority_root, project, image_refs, docker, *, accept_image_drift=False):
    """Compare an existing pin set before any lock container or shell probe."""
    path = manifest_path(authority_root)
    if not path.exists():
        return None
    doc = load_manifest(path)
    doc = _bind_manifest_identity(doc, project, authority_root)
    pinned = dict(doc.get("pinned_images") or {})
    if not pinned:
        return doc
    validated = {service: validated_pin_metadata(service, entry) for service, entry in pinned.items()}
    unpinned = sorted(service for service in image_refs if service not in pinned)
    missing = sorted(service for service in pinned if service not in image_refs)
    drifted = sorted(
        service
        for service, ref in image_refs.items()
        if service in validated and ref != validated[service]["image_ref"]
    )
    if not accept_image_drift and unpinned:
        raise AuthorityError(
            "UNPINNED_SERVICE_DRIFT",
            "Active services include unpinned names for project "
            + str(project)
            + ": "
            + ", ".join(unpinned)
            + ". Re-run with --accept-image-drift after reviewing the drift.",
        )
    if not accept_image_drift and (drifted or missing):
        service = (drifted or missing)[0]
        if drifted:
            raise AuthorityError("IMAGE_DRIFT_BLOCKED", drift_blocked_hint(project, service))
        raise AuthorityError(
            "IMAGE_DRIFT_BLOCKED",
            "Active services do not match the pinned set for project "
            + str(project)
            + ". Re-run `manifest image-check --accept-image-drift` to report the mismatch.",
        )
    if not accept_image_drift:
        for service, meta in validated.items():
            if service not in image_refs or service in drifted:
                continue
            tag_image = inspect_image(docker, pinned_tag(project, service))
            if tag_image is not None and not _image_ids_equal(tag_image.get("Id"), meta["image_id"]):
                raise AuthorityError(
                    "IMAGE_DRIFT_BLOCKED",
                    f"Project tag {pinned_tag(project, service)} points to image id {tag_image.get('Id')} "
                    f"instead of the pinned {meta['image_id']}. "
                    + _drift_action(),
                )
    return doc


def _plan_ops_readonly(
    op,
    *,
    project,
    authority_root,
    image_refs,
    files,
    services,
    pull,
    docker,
    registry,
    platform,
    accept_image_drift=False,
):
    """Read-only deploy/start/rebuild plan. Never pulls, tags or writes."""
    path = manifest_path(authority_root)
    doc = load_manifest(path) if path.exists() else None
    doc = _bind_manifest_identity(doc, project, authority_root)
    info = inspect_local_write_authority(
        doc,
        op,
        read_only=True,
        docker=docker,
        authority_root=authority_root,
        project=project,
    )
    if not info.get("allowed"):
        err = info.get("error") or {}
        raise AuthorityError(err.get("code") or "AUTHORITY_CONFLICT", err.get("message") or "write authority denied")
    residual = residual_fence_state(authority_root, op, docker=docker, project=project)
    if residual:
        raise AuthorityError("RESIDUAL_FENCE_STATE", "residual fence state blocks this entry")
    pinned = dict(doc.get("pinned_images") or {})
    resolved_platform = resolve_ops_platform(docker, platform)
    if not pinned:
        requested = _compose_gen().effective_pull_policy(pull, pinned=False)
        for service, ref in sorted(image_refs.items()):
            repo, tag, digest = _split_ref(ref)
            if requested in ("missing", "never"):
                candidate = f"{repo}@sha256:{digest}" if digest else ref
                local = inspect_image(docker, candidate)
                if local is None and digest:
                    local = inspect_image(docker, ref)
                if _usable_image(local, resolved_platform):
                    if not digest and not _local_repo_digest(local, repo):
                        if requested == "never":
                            raise AuthorityError(
                                "PINNED_IMAGE_MISSING", f"local image {ref} has no repository digest"
                            )
                        resolve_remote_digest(registry, repo, resolved_platform, tag or "latest")
                    continue
                if requested == "never":
                    raise AuthorityError("PINNED_IMAGE_MISSING", f"image {candidate} is missing locally")
            if not digest:
                resolve_remote_digest(registry, repo, resolved_platform, tag or "latest")
        plan = {
            "requested_pull": _compose_gen().effective_pull_policy(pull, pinned=False),
            "cli_pull": "never",
            "skip_explicit_pull": True,
            "override_file": str(override_path(authority_root)),
            "pinned": True,
            "platform": resolved_platform,
            "plan_only": True,
        }
        argv = compose_up_argv_for(op, project, files, services, pull=pull, plan=plan)
        return {"op": op, "pull_plan": plan, "argv": argv, "prepared": None, "executed": None, "manifest": doc}
    entry = plan_regular_entry(
        op,
        project,
        files,
        services,
        image_refs,
        pull=pull,
        authority_root=authority_root,
        manifest_doc=doc,
        docker=docker,
        accept_image_drift=accept_image_drift,
        recover_tags=False,
        already_locked=True,
    )
    entry["pull_plan"]["platform"] = resolved_platform
    entry["pull_plan"]["plan_only"] = True
    entry["prepared"] = None
    entry["executed"] = None
    entry["manifest"] = doc
    return entry


def _prepare_locked_apply(session, op, project, authority_root, image_refs, files, services, pull,
                          docker, registry, resolved_platform, tx_id, now, accept_image_drift):
    """Prepare the same pinned startup for direct operations and the wizard under both locks."""
    path = manifest_path(authority_root)
    doc = load_manifest(path) if path.exists() else None
    doc = _bind_manifest_identity(doc, project, authority_root)
    pinned = dict(doc.get("pinned_images") or {})
    prepared = None
    if not pinned:
        base_compose = files[0] if files and Path(files[0]).is_file() else None
        prepared = prepare_first_deploy_pins(
            image_refs,
            project=project,
            authority_root=authority_root,
            manifest_doc=doc,
            docker=docker,
            registry=registry,
            platform=resolved_platform,
            policy=pull,
            tx_id=tx_id,
            base_compose=base_compose,
            mode=doc.get("mode"),
            registry_kind=doc.get("registry_kind"),
            release_evidence=doc.get("release_evidence"),
            now=now,
            already_locked=True,
            ownership_guard=session._ownership_guard,
        )
        doc = prepared["manifest"]
    session._ownership_guard()
    entry = plan_regular_entry(
        op,
        project,
        files,
        services,
        image_refs,
        pull=pull,
        authority_root=authority_root,
        manifest_doc=doc,
        docker=docker,
        accept_image_drift=accept_image_drift,
        recover_tags=True,
        already_locked=True,
        ownership_guard=session._ownership_guard,
        registry=registry,
        platform=resolved_platform,
        tx_id=tx_id,
        now=now,
    )
    session._ownership_guard()
    _revalidate_pinned_apply(entry, project, image_refs, authority_root, docker)
    if not _pinned_override_matches(override_path(authority_root), project, sorted(image_refs)):
        raise AuthorityError("IMAGE_DRIFT_BLOCKED", "pinned override missing or inconsistent before apply")
    entry["prepared"] = prepared
    entry["manifest"] = entry.get("manifest") or doc
    entry["pull_plan"]["platform"] = resolved_platform
    return entry


def execute_ops_entry(
    op,
    *,
    project,
    authority_root,
    image_refs,
    files,
    services,
    pull="always",
    docker=None,
    registry=None,
    platform=None,
    tx_id="tx-ops",
    now=None,
    execute=True,
    accept_image_drift=False,
):
    """Run the pinned deploy/start/rebuild path before any floating pull."""
    if op not in ("deploy", "start", "rebuild"):
        raise AuthorityError("UNKNOWN_OPERATION", f"unknown operations command {op!r}")
    docker = docker or DockerClient()
    registry = registry or DockerCliRegistry(docker)
    preflight_existing_pin_refs(
        authority_root,
        project,
        image_refs,
        docker,
        accept_image_drift=accept_image_drift,
    )
    if not execute:
        return _plan_ops_readonly(
            op,
            project=project,
            authority_root=authority_root,
            image_refs=image_refs,
            files=files,
            services=services,
            pull=pull,
            docker=docker,
            registry=registry,
            platform=platform,
            accept_image_drift=accept_image_drift,
        )
    resolved_platform = resolve_ops_platform(docker, platform)
    with WriteAuthoritySession(op, project, docker=docker, authority_root=authority_root, allow_pull=False) as session:
        with pinned_images_lock(authority_root):
            entry = _prepare_locked_apply(
                session, op, project, authority_root, image_refs, files, services, pull,
                docker, registry, resolved_platform, tx_id, now, accept_image_drift,
            )
            rc, out, err = docker.run(*entry["argv"])
            ran = {"rc": rc, "stdout": out, "stderr": err}
            if rc != 0:
                if is_daemon_error(err):
                    raise AuthorityError("DAEMON_UNREACHABLE", err.strip())
                raise AuthorityError("COMPOSE_UP_FAILED", (err or out).strip() or "compose up failed")
            entry["executed"] = ran
            return entry


# ---------------------------------------------------------------------------
# CLI entry point used by app.py and sh_40_ops.sh
# ---------------------------------------------------------------------------


def _cli_parser(prog="deploy-local.sh manifest"):
    import argparse

    parser = argparse.ArgumentParser(prog=prog, description="Authority manifest and image pinning operations.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("version", help="print the manifest schema version")
    for ops_name in ("deploy", "start", "rebuild"):
        ops_p = sub.add_parser(ops_name, help=f"pinned {ops_name} entry")
        ops_p.add_argument("--authority-root", required=True)
        ops_p.add_argument("--project", required=True)
        ops_p.add_argument("--config-refs", required=True, dest="config_refs")
        ops_p.add_argument("--compose-file", action="append", dest="compose_files", required=True)
        ops_p.add_argument("--pull", default="always", choices=("always", "missing", "never"))
        ops_p.add_argument("--platform", default=None)
        ops_p.add_argument("--plan-only", action="store_true", dest="plan_only")
        ops_p.add_argument("--accept-image-drift", action="store_true", dest="accept_image_drift")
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
    hold_p.add_argument("--config-refs")
    hold_p.add_argument("--compose-file", action="append", dest="compose_files")
    hold_p.add_argument("--pull", choices=("always", "missing", "never"), default="always")
    hold_p.add_argument("--accept-image-drift", action="store_true")
    hold_p.add_argument("--ready", required=True)
    hold_p.add_argument("--release-fifo", required=True)
    pre_p = sub.add_parser("precheck-write", help="read-only pending and frozen write-entry check")
    pre_p.add_argument("--authority-root", required=True)
    pre_p.add_argument("--project", required=True)
    pre_p.add_argument("--op", required=True, choices=sorted(OP_MATRIX))
    override_p = sub.add_parser("compose-override", help="print the authority compose override path")
    override_p.add_argument("--authority-root", required=True)
    override_p.add_argument("--project", required=True)

    status_p = sub.add_parser("status", help="compare live containers with the manifest")
    status_p.add_argument("--authority-root")
    status_p.add_argument("--project")
    status_p.add_argument("--json", action="store_true", dest="json_output")
    image_p = sub.add_parser("image-check", help="read-only pre-pull image drift guard")
    image_p.add_argument("--authority-root", required=True)
    image_p.add_argument("--project", required=True)
    image_p.add_argument("--config-refs", required=True, dest="config_refs")
    image_p.add_argument("--accept-image-drift", action="store_true", dest="accept_image_drift")
    authority_p = sub.add_parser("authority", help="authority repair or unlock")
    authority_sub = authority_p.add_subparsers(dest="action")
    repair_p = authority_sub.add_parser("repair", help="rebuild the running mega2-auth anchors")
    repair_p.add_argument("--authority-root")
    repair_p.add_argument("--project")
    unlock_p = authority_sub.add_parser("unlock", help="release a verified dead lock container")
    unlock_p.add_argument("--authority-root")
    unlock_p.add_argument("--lock-id", required=True, dest="lock_id")
    unlock_p.add_argument("--lock-token", required=True, dest="lock_token")
    unlock_p.add_argument("--project")
    return parser


def cli(argv):
    parser = _cli_parser()
    if not argv or argv[0] in ("-h", "--help"):
        parser.print_help()
        return 0
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code in (None, 0):
            return 0
        return int(code) if isinstance(code, int) else 2
    if args.command == "version":
        print(json.dumps({"schema_version": SCHEMA_VERSION}, sort_keys=True))
        return 0
    if args.command in ("deploy", "start", "rebuild"):
        try:
            refs = json.loads(args.config_refs)
            if not isinstance(refs, dict) or not refs:
                raise ValueError("config-refs must be a non-empty JSON object")
        except ValueError as exc:
            print(json.dumps({"error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}, sort_keys=True))
            return 2
        try:
            result = execute_ops_entry(
                args.command,
                project=args.project,
                authority_root=args.authority_root,
                image_refs=refs,
                files=list(args.compose_files),
                services=sorted(refs),
                pull=args.pull,
                platform=args.platform,
                execute=not args.plan_only,
                accept_image_drift=args.accept_image_drift,
            )
        except AuthorityError as exc:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
            return 3
        payload = {
            "op": result["op"],
            "argv": result["argv"],
            "cli_pull": result["pull_plan"]["cli_pull"],
            "pinned": result["pull_plan"]["pinned"],
            "override_file": result["pull_plan"]["override_file"],
            "platform": result["pull_plan"].get("platform"),
            "plan_only": bool(args.plan_only),
        }
        if args.plan_only:
            payload["recoverable_tags"] = list((result.get("drift") or {}).get("recoverable_tags") or [])
        print(json.dumps(payload, sort_keys=True))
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
        project = args.project or (Path(root).name if root else default_project())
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
        docker = DockerClient()
        lock_fd = handle = None
        result = {}
        try:
            check_residual_fence_state(root, "reconcile", project=project)
            doc = load_manifest(manifest_path(root))
            if doc and (doc["project"] != project or not _same_root(doc["authority_root"], root)):
                raise AuthorityError("AUTHORITY_CONFLICT", "manifest identity mismatch")
            try:
                check_residual_fence_state(root, "reconcile", docker=docker, project=project)
            except AuthorityError as exc:
                if exc.code != "DAEMON_UNREACHABLE" or not is_daemon_error(exc.message):
                    raise
                # Offline reconcile is a local durability operation only.
                docker = None
            if docker and inspect_volume(docker, AUTH_NAME_PREFIX + project) is not None:
                image = resolve_anchor_image(project, docker, deploy_images=load_config_refs(root), allow_pull=False)
                handle = acquire_lock(project, root, docker, image, current_owner(root))
            lock_fd = os.open(str(root_path / PROJECT_LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            check_residual_fence_state(root, "reconcile", docker=docker, project=project)
            def guard():
                if handle:
                    _verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
            guard()
            doc = load_manifest(manifest_path(root))
            if doc and (doc["project"] != project or not _same_root(doc["authority_root"], root)):
                raise AuthorityError("AUTHORITY_CONFLICT", "manifest identity mismatch")
            data = sync_manifest_durable(manifest_path(root), ownership_guard=guard)
            result = {"reconciled": True, "manifest": data}
        except AuthorityError as exc:
            result["error"] = exc.as_dict()
        finally:
            if lock_fd is not None:
                _release_project_flock(lock_fd)
            if handle:
                try:
                    release_lock(handle, docker)
                except AuthorityError as exc:
                    result["error"] = exc.as_dict()
        print(json.dumps(result, sort_keys=True, default=str))
        return 3 if "error" in result else 0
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
        mf_st = _stat_path(manifest_path(args.authority_root), follow_symlinks=True)
        if mf_st is not None and stat.S_ISREG(mf_st.st_mode):
            write_authority_compose_override(args.authority_root, args.project)
        print(str(path))
        ov_st = _stat_path(path, follow_symlinks=True)
        return 0 if (ov_st is not None and stat.S_ISREG(ov_st.st_mode)) else 3
    if args.command == "hold-session":
        return hold_write_session(
            args.op,
            args.project,
            args.authority_root,
            deploy_dir=args.deploy_dir,
            ready_path=args.ready,
            release_fifo=args.release_fifo,
            config_refs=args.config_refs,
            compose_files=args.compose_files,
            pull=args.pull,
            accept_image_drift=args.accept_image_drift,
        )

    if args.command == "status":
        root, project = resolve_cli_context(args.authority_root, args.project)
        try:
            manifest_doc = load_manifest(manifest_path(root))
            if manifest_doc is None:
                raise AuthorityError("AUTHORITY_CONFLICT", "manifest missing")
            if manifest_doc.get("project") != project:
                raise AuthorityError("AUTHORITY_CONFLICT", "status project does not match the loaded manifest")
            if not _same_root(manifest_doc.get("authority_root", ""), root):
                raise AuthorityError("AUTHORITY_CONFLICT", "status authority_root does not match the loaded manifest")
            report = deployment_status(
                manifest_doc,
                docker=DockerClient(),
                project=project,
                config_refs=load_config_refs(root),
                authority_root=root,
            )
        except AuthorityError as exc:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
            return 3
        if args.json_output:
            print(json.dumps(report, sort_keys=True))
        else:
            print(f"overall {report['overall']}")
            for service, item in report["services"].items():
                print(f"{service} {item['classification']}")
        return 0 if report["overall"] in ("in_sync", "unmanaged") else 3
    if args.command == "image-check":
        try:
            refs = json.loads(args.config_refs)
            if not isinstance(refs, dict):
                raise ValueError("config-refs must be a JSON object")
        except ValueError as exc:
            print(json.dumps({"error": {"code": "INVALID_ARGUMENT", "message": str(exc)}}, sort_keys=True))
            return 2
        try:
            manifest_doc = load_manifest(manifest_path(args.authority_root))
            _bind_manifest_identity(manifest_doc, args.project, args.authority_root)
            report = check_image_drift(
                manifest_doc,
                refs,
                DockerClient(),
                project=args.project,
                authority_root=args.authority_root,
                accept_image_drift=args.accept_image_drift,
                recover_tags=False,
            )
        except AuthorityError as exc:
            print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
            return 3
        print(json.dumps(report, sort_keys=True))
        return 0
    if args.command == "authority":
        if args.action == "repair":
            root, project = resolve_cli_context(args.authority_root, args.project)
            try:
                result = authority_repair(root, project, DockerClient(), deploy_images=load_config_refs(root))
            except AuthorityError as exc:
                print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
                return 3
            print(json.dumps({"repaired": result["repaired"], "authority_root": root}, sort_keys=True))
            return 0
        if args.action == "unlock":
            root, project = resolve_cli_context(args.authority_root, args.project)
            try:
                result = authority_unlock(
                    root,
                    args.lock_id,
                    args.lock_token,
                    DockerClient(),
                    project=args.project or project,
                )
            except AuthorityError as exc:
                print(json.dumps({"error": exc.as_dict()}, sort_keys=True))
                return 3
            print(json.dumps(result, sort_keys=True))
            return 0
        sys.stderr.write("usage: deploy-local.sh authority repair|unlock [options]\n")
        return 2
    parser.print_help()
    return 2


ManifestError = AuthorityError


def record_test_result(document, summary, *, run_id, mode, at=None):
    """Attach one test summary to a validated authority document."""
    if not isinstance(document, dict):
        raise ManifestError("MANIFEST_CORRUPT", "manifest must be an object")
    validate_manifest(document)
    updated = copy.deepcopy(document)
    previous = updated.get("tests") if isinstance(updated.get("tests"), dict) else {}
    history = list(previous.get("history") or [])
    entry = {
        "run_id": run_id,
        "mode": mode,
        "status": summary.get("status"),
        "counts": dict(summary.get("counts") or {}),
        "skipped": list(summary.get("skipped") or []),
        "at": at or utc_now(),
    }
    history.append(entry)
    history = history[-32:]
    updated["tests"] = {
        "run_id": run_id,
        "mode": mode,
        "status": entry["status"],
        "counts": entry["counts"],
        "skipped": entry["skipped"],
        "history": history,
        "at": entry["at"],
    }
    reject_secrets(updated)
    validate_manifest(updated)
    return updated


def _same_authority_root(document, root):
    recorded = document.get("authority_root")
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        return Path(recorded).resolve() == Path(root).resolve()
    except OSError:
        return str(recorded) == str(root)


def bind_postdeploy_identity(state_dir, project=None):
    """Bind project, deployment_id and generation from the existing authority manifest.

    Missing documents are refused. This helper never creates a manifest and never
    adopts legacy or schema-0 authority.
    """
    root = Path(state_dir)
    path = manifest_path(root)
    loaded = load_manifest(path)
    if loaded is None:
        raise ManifestError("MANIFEST_MISSING", "post-deploy writeback requires an existing authority manifest")
    if not _same_authority_root(loaded, root):
        raise ManifestError("MANIFEST_IDENTITY", "manifest authority_root does not match the state directory")
    bound_project = loaded.get("project")
    if project and bound_project != project:
        raise ManifestError("MANIFEST_IDENTITY", "post-deploy run is bound to a different project")
    info = inspect_local_write_authority(
        loaded,
        "status",
        read_only=True,
        authority_root=root,
        project=bound_project,
        docker=None,
    )
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise ManifestError(error.get("code") or "AUTHORITY_CONFLICT", error.get("message") or "authority refused")
    return (bound_project, loaded.get("deployment_id"), loaded.get("generation"))


def write_postdeploy_result(state_dir, summary, *, run_id, mode, at=None, fsync_parent=fsync_dir, expected_identity=None):
    """Read-modify-write the authority manifest with identity and concurrency checks."""
    root = Path(state_dir)
    path = manifest_path(root)
    if not root.is_dir():
        raise ManifestError("MANIFEST_MISSING", "post-deploy writeback requires an existing authority root")
    lock_path = root / ".postdeploy.lock"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if expected_identity is None:
            expected_identity = bind_postdeploy_identity(root)
        expected_project, expected_deployment, expected_generation = expected_identity
        if manifest_sync_pending(path):
            pending_doc = load_manifest(path)
            if pending_doc is None:
                raise ManifestError("MANIFEST_MISSING", "pending manifest sync has no authority document")
            if not _same_authority_root(pending_doc, root):
                raise ManifestError("MANIFEST_IDENTITY", "pending manifest authority_root does not match the state directory")
            sync_manifest_durable(path, fsync_parent=fsync_parent)
        loaded = load_manifest(path)
        if loaded is None:
            raise ManifestError("MANIFEST_MISSING", "post-deploy writeback requires an existing authority manifest")
        if not _same_authority_root(loaded, root):
            raise ManifestError("MANIFEST_IDENTITY", "manifest authority_root does not match the state directory")
        if loaded.get("project") != expected_project or loaded.get("deployment_id") != expected_deployment:
            raise ManifestError("MANIFEST_IDENTITY", "post-deploy run is bound to a different deployment")
        if expected_generation is not None and loaded.get("generation") != expected_generation:
            raise ManifestError("MANIFEST_IDENTITY", "post-deploy run is bound to a different generation")
        info = inspect_local_write_authority(
            loaded,
            "status",
            read_only=True,
            authority_root=root,
            project=expected_project,
            docker=None,
        )
        if not info.get("allowed"):
            error = info.get("error") or {}
            raise ManifestError(error.get("code") or "AUTHORITY_CONFLICT", error.get("message") or "authority refused")
        identity = (loaded.get("deployment_id"), loaded.get("project"), loaded.get("generation"), loaded.get("authority_tx_id"))
        fresh = load_manifest(path)
        if fresh is None:
            raise ManifestError("MANIFEST_MISSING", "authority manifest disappeared during writeback")
        if (fresh.get("deployment_id"), fresh.get("project")) != identity[:2]:
            raise ManifestError("MANIFEST_IDENTITY", "authority identity changed during writeback")
        if (fresh.get("generation"), fresh.get("authority_tx_id")) != identity[2:]:
            raise ManifestError("MANIFEST_CONCURRENT_MODIFICATION", "authority changed during post-deploy writeback")
        loaded = fresh
        updated = record_test_result(loaded, summary, run_id=run_id, mode=mode, at=at)
        written = sync_manifest_durable(path, updated, fsync_parent=fsync_parent)
        published = load_manifest(path)
        if published is None or (published.get("tests") or {}).get("run_id") != run_id:
            raise ManifestError("MANIFEST_WRITEBACK", "published manifest does not contain the test summary")
        if published.get("deployment_id") != loaded.get("deployment_id") or published.get("project") != loaded.get("project"):
            raise ManifestError("MANIFEST_IDENTITY", "published manifest identity changed")
        if expected_generation is not None and published.get("generation") != expected_generation:
            raise ManifestError("MANIFEST_IDENTITY", "published manifest generation changed")
        return written
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def postdeploy_sync_marker(path):
    path = Path(path)
    return path.with_name(path.name + SYNC_MARKER_SUFFIX)


def sync_marker(path):
    """Alias kept for the DL-77 durability tests."""
    return postdeploy_sync_marker(path)


def pending_sync(path):
    return postdeploy_sync_marker(path).exists() or manifest_sync_pending(path)


def complete_pending_sync(path, *, dir_sync=None):
    """Finish the durability proof a previous `sync_manifest_durable` left open."""
    marker = postdeploy_sync_marker(path)
    parent_sync = dir_sync or fsync_dir
    if marker.exists():
        try:
            parent_sync(Path(path).parent)
        except OSError as exc:
            raise ManifestSyncError("MANIFEST_SYNC_PENDING", "parent directory sync still failing") from exc
        marker.unlink()
        return True
    if manifest_sync_pending(path):
        sync_manifest_durable(path, fsync_parent=parent_sync)
        return True
    return False


AUTHORITY_SIGNATURE_SCHEMA = "mega2.authority-signature.v1"
GENERATION_LOCK_NAME = ".restore-generation.lock"


def current_generation(document):
    """The generation recorded in a manifest document, 0 when absent."""
    return int((document or {}).get("generation") or 0)


def _generation_lock(path):
    lock_path = Path(path).parent / GENERATION_LOCK_NAME
    handle = open(lock_path, "a+", encoding="utf-8")
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def _pending_matches_commit(path, marker, on_disk):
    if not isinstance(marker, dict):
        return False
    intended = marker.get("intended_generation")
    if intended is None:
        return False
    if current_generation(on_disk) != int(intended):
        return False
    tx_id = marker.get("tx_id")
    if tx_id and marker.get("candidate_sha256"):
        return True
    return marker.get("candidate_sha256") is not None or tx_id is not None


def commit_generation(path, document, *, dir_sync=None, replace=os.replace, expected_generation=None, tx_id=None, candidate_sha256=None, held_lock=False):
    """Commit `generation + 1` through `sync_manifest_durable`."""
    path = Path(path)
    lock = None
    if not held_lock:
        lock = _generation_lock(path)
    try:
        if pending_sync(path):
            marker = read_pending_marker(path)
            on_disk = load_manifest(path) if path.is_file() else {}
            same = _pending_matches_commit(path, marker, on_disk)
            if same and tx_id and marker.get("tx_id") not in (None, tx_id):
                same = False
            if same and candidate_sha256 and marker.get("candidate_sha256") not in (None, candidate_sha256):
                same = False
            if same:
                complete_pending_sync(path, dir_sync=dir_sync)
                active = load_manifest(path)
                return {
                    "generation": current_generation(active),
                    "bumped": False,
                    "rolled_forward": True,
                    "document": active,
                }
            intended = (marker or {}).get("intended_generation")
            if intended is not None and current_generation(on_disk) == int(intended):
                raise ManifestSyncError(
                    "MANIFEST_DIR_SYNC_PENDING",
                    "pending marker belongs to another commit of the generation already on disk",
                )
            sync_manifest_durable(path, dir_sync=dir_sync)
        on_disk = load_manifest(path) if path.is_file() else {}
        if expected_generation is not None and current_generation(on_disk) != int(expected_generation):
            raise AuthorityError(
                "RESTORE_GENERATION_MISMATCH",
                "on-disk generation %s does not match expected %s" % (current_generation(on_disk), expected_generation),
            )
        generation = current_generation(on_disk) + 1
        staged = copy.deepcopy(document or {})
        validate_manifest(staged)
        staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
        staged["generation"] = generation
        disk_tx = int((on_disk or {}).get("authority_tx_id") or 0)
        doc_tx = staged.get("authority_tx_id", 0)
        if not isinstance(doc_tx, int) or isinstance(doc_tx, bool) or doc_tx < 0:
            doc_tx = 0
        staged["authority_tx_id"] = max(disk_tx, doc_tx)
        intent = {
            "intended_generation": generation,
            "tx_id": tx_id,
            "candidate_sha256": candidate_sha256,
        }
        try:
            committed = sync_manifest_durable(
                path, staged, dir_sync=dir_sync, replace=replace, pending_intent=intent,
            )
        except AuthorityError as exc:
            if exc.code == "MANIFEST_DIR_SYNC_PENDING":
                raise ManifestSyncError(exc.code, exc.message) from exc
            raise
        return {
            "generation": current_generation(committed),
            "bumped": True,
            "rolled_forward": False,
            "document": committed,
        }
    finally:
        if lock is not None:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()


def activate_generation(path, *, dir_sync=None, tx_id=None, candidate_sha256=None):
    """Roll a pending commit forward only when the on-disk generation matches."""
    path = Path(path)
    if not pending_sync(path):
        return {"rolled_forward": False, "generation": current_generation(load_manifest(path))}
    marker = read_pending_marker(path)
    on_disk = load_manifest(path)
    if not _pending_matches_commit(path, marker, on_disk):
        raise ManifestSyncError(
            "MANIFEST_DIR_SYNC_PENDING",
            "pending marker does not match the manifest generation on disk",
        )
    if tx_id and marker.get("tx_id") not in (None, tx_id):
        raise ManifestSyncError("MANIFEST_DIR_SYNC_PENDING", "pending marker belongs to another transaction")
    if candidate_sha256 and marker.get("candidate_sha256") not in (None, candidate_sha256):
        raise ManifestSyncError("MANIFEST_DIR_SYNC_PENDING", "pending marker belongs to another candidate")
    complete_pending_sync(path, dir_sync=dir_sync)
    return {"rolled_forward": True, "generation": current_generation(load_manifest(path))}


def candidate_digest(document):
    payload = json.dumps(document or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def services_from_pinned_images(pinned):
    """Read-only rows for `update --check`. Does not change manifest durability."""
    rows = []
    if not isinstance(pinned, dict):
        return rows
    for name in sorted(pinned):
        entry = pinned.get(name)
        if not isinstance(entry, dict):
            continue
        digest = entry.get("digest")
        if not digest:
            for item in entry.get("repo_digests") or []:
                digest = item
                break
        if isinstance(digest, str):
            text = digest.strip()
            if "@sha256:" in text:
                text = "sha256:" + text.split("@sha256:", 1)[1]
            elif len(text) == 64 and all(ch in "0123456789abcdef" for ch in text):
                text = "sha256:" + text
            digest = text if text.startswith("sha256:") and len(text) == 71 else None
        else:
            digest = None
        rows.append({
            "name": name,
            "tag": entry.get("image_ref"),
            "repo_digest": digest,
            "image_id": entry.get("image_id"),
            "platform": entry.get("platform"),
        })
    return rows


def record_update_adoption(authority_info, docker=None, *, now=None, dir_sync=None):
    """Persist update adoption fields after the cumulative claim commit."""
    if not isinstance(authority_info, dict):
        raise AuthorityError("AUTHORITY_CONFLICT", "authority info must be a dict")
    if not authority_info.get("allowed"):
        err = authority_info.get("error") or {}
        raise AuthorityError(err.get("code") or "AUTHORITY_CONFLICT", err.get("message") or "authority not allowed")
    root = Path(authority_info["authority_root"])
    path = manifest_path(root)
    document = load_manifest(path)
    if document is None:
        raise AuthorityError("AUTHORITY_CONFLICT", "update adoption requires a manifest")
    challenge = str(document.get("challenge_state") or "clean")
    if challenge in WRITE_DISABLED_CHALLENGE_STATES:
        raise AuthorityError(
            "WRITE_AUTHORITY_FENCED",
            "challenge_state=%s forbids update adoption" % challenge,
        )
    expected = authority_info.get("manifest") or {}
    if expected:
        if expected.get("deployment_id") and document.get("deployment_id") != expected.get("deployment_id"):
            raise AuthorityError("AUTHORITY_CONFLICT", "deployment identity drifted before update adoption")
        if authority_info.get("state") == "v1_ready" and "authority_tx_id" in expected:
            if document.get("authority_tx_id") != expected.get("authority_tx_id"):
                raise AuthorityError("AUTHORITY_CONFLICT", "authority transaction drifted before update adoption")
    residual = residual_fence_state(
        root,
        "update",
        docker=docker,
        project=document.get("project"),
        expected_tx=authority_info.get("expected_tx") or authority_info.get("resume_tx_id"),
    )
    if residual:
        raise AuthorityError("RESIDUAL_FENCE_STATE", "residual fence state blocks update adoption")
    if docker is not None and document.get("deployment_id"):
        verify_anchors(docker, document.get("project"), document.get("deployment_id"), document.get("authority_root"))
    adopted = list(document.get("adopted_ops") or [])
    op = authority_info.get("op") or "update"
    if op not in adopted:
        adopted.append(op)
    document["adopted_ops"] = adopted
    document["authority_state"] = "v1_ready"
    document["adopted_at"] = utc_now() if now is None else now
    if docker is not None:
        document["adoption_docker_calls"] = len(list(getattr(docker, "calls", []) or []))
    return sync_manifest_durable(path, document, dir_sync=dir_sync)


def commit_freeze_intent(path, document, *, tx_id, freeze_seq, dir_sync=None, replace=os.replace):
    """Persist the `cutover-frozen` freeze intent through `sync_manifest_durable`."""
    staged = copy.deepcopy(document or {})
    staged["schema_version"] = staged.get("schema_version", SCHEMA_VERSION)
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = "cutover-frozen"
    staged["freeze_seq"] = int(freeze_seq)
    staged["freeze_intent"] = {"tx_id": tx_id, "freeze_seq": int(freeze_seq), "at": utc_now()}
    return sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)


MIGRATE_EXPORT_ALLOWED_STATES = ("clean", "cutover_committed")
MIGRATE_UNFREEZE_ALLOWED_STATES = ("cutover-frozen", "freezing_failed")


def authority_root_of(manifest_file, authority_root=None):
    return Path(authority_root) if authority_root else Path(manifest_file).parent


def authority_state(document, root):
    """Resolve the authority state from the manifest document and its directory."""
    if not document:
        return "adopt_schema0" if (Path(root) / CLAIM_INTENT_NAME).exists() else "adopt_legacy"
    if document.get("claim_intent"):
        return "resume_claim_intent"
    return "v1_ready"


def op_state_refusal(op, document, challenge, supplied_revoke_commit=None):
    """Operation-indexed state policy for the `migrate` entries."""
    grant = (document or {}).get("active_grant")
    if op == "migrate_export":
        if challenge in MIGRATE_EXPORT_ALLOWED_STATES and grant in (None, "", {}):
            return None
        return {
            "code": "AUTHORITY_STATE_BLOCKED",
            "message": "challenge_state=%s forbids migrate_export" % challenge,
        }
    if op == "migrate_unfreeze":
        if challenge == "revoke_unfreezing" and supplied_revoke_commit is not None:
            if (document or {}).get("consumed_revoke_commit") == supplied_revoke_commit:
                return None
        if challenge in MIGRATE_UNFREEZE_ALLOWED_STATES and grant in (None, "", {}):
            return None
        return {
            "code": "AUTHORITY_STATE_BLOCKED",
            "message": "challenge_state=%s forbids migrate_unfreeze" % challenge,
        }
    return None


def commit_unfreeze_generation(path, document, *, dir_sync=None, replace=os.replace, bump=True):
    """Manual unfreeze bumps `generation` by one; a Class B rollback keeps it (+0)."""
    staged = copy.deepcopy(document or {})
    staged["schema_version"] = staged.get("schema_version", SCHEMA_VERSION)
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = "clean"
    staged["freeze_intent"] = None
    if not bump:
        committed = sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)
        return {
            "generation": current_generation(load_manifest(path)),
            "bumped": False,
            "rolled_forward": False,
            "document": committed,
        }
    return commit_generation(path, staged, dir_sync=dir_sync, replace=replace)


# ---------------------------------------------------------------------------
# DL-36: candidate state roots and the cross-root active_grant lock.
# ---------------------------------------------------------------------------

def candidate_authority_roots(project, *, env=None, home=None, extra_roots=()):
    """Every candidate `$AUTHORITY_ROOT` for one project, deduplicated."""
    environ = os.environ if env is None else env
    home_path = Path(str(home or environ.get("HOME") or "~")).expanduser()
    roots = []

    def add(path):
        candidate = Path(str(path)).expanduser()
        if candidate not in roots:
            roots.append(candidate)

    deploy_dir = environ.get("MEGA2_DEPLOY_DIR")
    if deploy_dir:
        add(Path(deploy_dir) / "secrets" / str(project))
    xdg = environ.get("XDG_CONFIG_HOME")
    if xdg:
        add(Path(xdg) / "mega2" / "secrets" / str(project))
    add(home_path / ".mega2" / "secrets" / str(project))
    for extra in extra_roots or ():
        add(extra)
    return roots


def daemon_authority_root(docker, project):
    """Return the authority root named by the `(DaemonID, project)` anchors.

    `None` means the daemon currently has no anchors for the project. Anchors
    that exist without a usable `com.mega2.authority_root` label fail closed.
    """
    if docker is None:
        return None
    ctr_name, vol_name = auth_names(project)
    auth_ctr = inspect_object(docker, ctr_name)
    auth_vol = inspect_volume(docker, vol_name)
    if auth_ctr is None and auth_vol is None:
        return None
    labels = container_labels(auth_ctr) if auth_ctr is not None else volume_labels(auth_vol)
    root = labels.get(LABEL_AUTHORITY_ROOT)
    if not root:
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "daemon anchors for project %s do not name an authority root" % project,
        )
    return Path(str(root)).expanduser()


def _grant_locks_writes(document):
    if not document:
        return False
    return document.get("active_grant") not in (None, "", {}) or document.get("challenge_state") == "migrated-out"


def _read_candidate_manifest(manifest_file, resolved):
    """Load a candidate manifest; symlink, non-regular or unreadable evidence fails closed."""
    try:
        info = os.lstat(str(manifest_file))
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "candidate authority manifest cannot be read: %s" % resolved,
        ) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "candidate authority manifest is not a regular file: %s" % resolved,
        )
    try:
        return load_manifest(manifest_file)
    except AuthorityError as exc:
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "candidate authority manifest cannot be read: %s" % resolved,
        ) from exc


def foreign_active_grant(project, authority_root, *, env=None, home=None, extra_roots=(), docker=None):
    """Return another root with a grant; unreadable evidence fails closed.

    Candidate directories from the current environment are scanned first. When
    a Docker client is supplied, the daemon anchors are resolved as well, so a
    grant issued under a previous custom root still locks writes after
    `MEGA2_DEPLOY_DIR`, `HOME` and `XDG_CONFIG_HOME` change.
    """
    current = Path(str(authority_root)).expanduser().absolute()
    roots = list(candidate_authority_roots(project, env=env, home=home, extra_roots=extra_roots))
    anchored = daemon_authority_root(docker, project)
    if anchored is not None:
        resolved_anchor = anchored.expanduser().absolute()
        if resolved_anchor not in [Path(str(item)).expanduser().absolute() for item in roots]:
            roots.append(anchored)
    for root in roots:
        resolved = Path(str(root)).expanduser().absolute()
        if _same_root(resolved, current):
            continue
        manifest_file = resolved / MANIFEST_NAME
        document = _read_candidate_manifest(manifest_file, resolved)
        if document is None:
            if anchored is not None and resolved == anchored.expanduser().absolute():
                raise AuthorityError(
                    "AUTHORITY_STATE_BLOCKED",
                    "anchored authority manifest is missing: %s" % resolved,
                )
            continue
        if document.get("project") != project:
            continue
        if _grant_locks_writes(document):
            return {"authority_root": str(resolved), "document": document}
    return None


REVOKE_UNFREEZING_STATE = "revoke_unfreezing"


def _sync_error(exc):
    if isinstance(exc, ManifestSyncError):
        return exc
    if isinstance(exc, AuthorityError) and exc.code == "MANIFEST_DIR_SYNC_PENDING":
        return ManifestSyncError(exc.code, exc.message)
    return None


def commit_revoke_unfreezing(path, document, *, consumed_revoke_commit, tx_id, dir_sync=None,
                             replace=os.replace):
    """`migrated-out -> revoke_unfreezing`: persist the receipt commit and bump once.

    A pending directory-sync marker is reconciled first. The call returns
    without a second bump only when the reconciled manifest is already
    `revoke_unfreezing` for this commit. A marker left by an earlier
    `migrated-out` write does not count as the revoke transition.
    """
    path = Path(path)
    if path.is_symlink():
        raise ManifestError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    supplied = str(consumed_revoke_commit or "")
    if not supplied:
        raise ManifestError("REVOKE_RECEIPT_MISMATCH", "consumed_revoke_commit is required")
    rolled_forward = False
    if pending_sync(path):
        on_disk = load_manifest(path) if path.is_file() else {}
        existing = str((on_disk or {}).get("consumed_revoke_commit") or "")
        if existing and existing != supplied:
            raise ManifestError(
                "REVOKE_RECEIPT_MISMATCH",
                "revoke_unfreezing already consumed %s" % existing,
            )
        try:
            complete_pending_sync(path, dir_sync=dir_sync)
        except (ManifestSyncError, AuthorityError) as exc:
            converted = _sync_error(exc)
            if converted is None:
                raise
            raise converted from exc
        rolled_forward = True
        on_disk = load_manifest(path)
        if (
            str((on_disk or {}).get("challenge_state") or "") == REVOKE_UNFREEZING_STATE
            and str((on_disk or {}).get("consumed_revoke_commit") or "") == supplied
        ):
            return {
                "generation": current_generation(on_disk),
                "bumped": False,
                "rolled_forward": True,
                "document": on_disk,
            }
    on_disk = load_manifest(path) if path.is_file() else {}
    if str((on_disk or {}).get("challenge_state") or "") == REVOKE_UNFREEZING_STATE:
        existing = str(on_disk.get("consumed_revoke_commit") or "")
        if existing and existing != supplied:
            raise ManifestError(
                "REVOKE_RECEIPT_MISMATCH",
                "revoke_unfreezing already consumed %s" % existing,
            )
        return {
            "generation": current_generation(on_disk),
            "bumped": False,
            "rolled_forward": rolled_forward,
            "document": on_disk,
        }
    if str((on_disk or {}).get("challenge_state") or "") != "migrated-out":
        raise ManifestError(
            "AUTHORITY_STATE_BLOCKED",
            "challenge_state=%s forbids migrate_unfreeze_revoke" % (on_disk or {}).get("challenge_state"),
        )
    staged = copy.deepcopy(on_disk or document or {})
    staged["schema_version"] = staged.get("schema_version", SCHEMA_VERSION)
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = REVOKE_UNFREEZING_STATE
    staged["consumed_revoke_commit"] = supplied
    staged["revoke_unfreezing"] = {"tx_id": str(tx_id), "at": utc_now()}
    grant = dict(staged.get("active_grant") or {})
    grant["consumed_revoke_commit"] = supplied
    staged["active_grant"] = grant
    generation = int((on_disk or document or {}).get("generation") or 0) + 1
    staged["generation"] = generation
    try:
        committed = sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)
    except (ManifestSyncError, AuthorityError) as exc:
        converted = _sync_error(exc)
        if converted is None:
            raise
        raise converted from exc
    return {
        "generation": int((committed or {}).get("generation") or 0),
        "bumped": True,
        "rolled_forward": False,
        "document": committed,
    }


def main(argv=None):
    return cli(sys.argv[1:] if argv is None else argv)


GRANT_IDENTITY_FIELDS = (
    "source_deployment_id",
    "source_generation",
    "grant_tx_id",
    "target_id",
    "target_challenge",
    "revoke_commit",
    "freeze_seq",
    "final_snapshot_sha256",
)


def active_grant_identity(document):
    """The identity tuple carried by `active_grant` (timestamps excluded)."""
    grant = (document or {}).get("active_grant")
    if not isinstance(grant, dict):
        return None
    return {key: grant.get(key) for key in GRANT_IDENTITY_FIELDS}


def grant_identity_matches(document, payload):
    """True when `active_grant` records the same identity tuple as `payload`."""
    recorded = active_grant_identity(document)
    if recorded is None:
        return False
    return all(str(recorded.get(key)) == str((payload or {}).get(key)) for key in GRANT_IDENTITY_FIELDS)


def grant_conflict_field(document, payload):
    """The first identity field that conflicts with `active_grant`, else ``None``."""
    recorded = active_grant_identity(document)
    if recorded is None:
        return None
    for key in GRANT_IDENTITY_FIELDS:
        if str(recorded.get(key)) != str((payload or {}).get(key)):
            return key
    return None


def authority_grant_lock_state(document):
    """`active_grant` locks every ordinary write entry in every challenge state."""
    return bool((document or {}).get("active_grant"))


def _wave5de_extend_op_state_refusal(previous):
    def op_state_refusal(op, document, challenge, supplied_revoke_commit=None):
        grant = (document or {}).get("active_grant")
        if op in ("deploy", "start", "rebuild", "backup", "restore", "update"):
            if challenge == "cutover_committed" and grant in (None, "", {}):
                return None
            if challenge in (
                "PENDING", "REVOKED", "committing", "COMMITTED", "migrated-out", "revoke_unfreezing",
            ) or (challenge == "cutover_committed" and grant not in (None, "", {})):
                return {
                    "code": "AUTHORITY_STATE_BLOCKED",
                    "message": "challenge_state=%s forbids %s" % (challenge, op),
                }
        if op == "migrate_authorize_cutover":
            if challenge in ("cutover-frozen", "migrated-out"):
                return None
            return {
                "code": "AUTHORITY_STATE_BLOCKED",
                "message": "challenge_state=%s forbids migrate_authorize_cutover" % challenge,
            }
        if op == "show_grant_pubkey":
            return None
        if op == "migrate_unfreeze_revoke":
            if challenge == "migrated-out" and grant not in (None, "", {}):
                if supplied_revoke_commit is not None and str(grant.get("revoke_commit")) == str(supplied_revoke_commit):
                    return None
            if challenge == "revoke_unfreezing" and supplied_revoke_commit is not None:
                consumed = (document or {}).get("consumed_revoke_commit")
                if consumed is None and isinstance(grant, dict):
                    consumed = grant.get("consumed_revoke_commit")
                if str(consumed or "") == str(supplied_revoke_commit):
                    return None
            return {
                "code": "AUTHORITY_STATE_BLOCKED",
                "message": "challenge_state=%s forbids migrate_unfreeze_revoke" % challenge,
            }
        if op == "migrate_import_drill":
            if challenge in ("clean", "active", "cutover_committed"):
                return None
            return {"code": "AUTHORITY_STATE_BLOCKED", "message": "challenge_state=%s forbids migrate_import_drill" % challenge}
        if op == "migrate_prepare_target":
            if challenge in ("clean", "active", "REVOKED"):
                return None
            return {"code": "AUTHORITY_STATE_BLOCKED", "message": "challenge_state=%s forbids migrate_prepare_target" % challenge}
        if op == "migrate_revoke_cutover":
            if challenge == "PENDING" and grant in (None, "", {}):
                return None
            return {"code": "AUTHORITY_STATE_BLOCKED", "message": "challenge_state=%s forbids migrate_revoke_cutover" % challenge}
        if op == "migrate_import_cutover":
            if challenge == "REVOKED":
                return {"code": "TARGET_REVOKED", "message": "the target challenge is REVOKED; reprepare before importing"}
            if challenge in ("clean", "active", "PENDING", "committing", "COMMITTED"):
                return None
            return {"code": "AUTHORITY_STATE_BLOCKED", "message": "challenge_state=%s forbids migrate_import_cutover" % challenge}
        return previous(op, document, challenge, supplied_revoke_commit)

    return op_state_refusal


op_state_refusal = _wave5de_extend_op_state_refusal(op_state_refusal)


def revoke_unfreezing_matches(document, supplied_revoke_commit):
    """True when a `revoke_unfreezing` manifest already consumed this commit."""
    if str((document or {}).get("challenge_state") or "") != REVOKE_UNFREEZING_STATE:
        return False
    return str(document.get("consumed_revoke_commit") or "") == str(supplied_revoke_commit or "")


# ---------------------------------------------------------------------------
# DL-94: the final `revoke_unfreezing -> clean` convergence (no generation bump)
# and the clean active writable state after every fence is cleared.
# ---------------------------------------------------------------------------

REVOKE_CLEAN_STATE = "clean"
REVOKE_COMPLETION_FIELDS = ("challenge_state", "active_grant", "freeze_intent", "revoke_unfreezing")


def _revoke_tx_id(document):
    block = (document or {}).get("revoke_unfreezing")
    if isinstance(block, dict) and block.get("tx_id"):
        return str(block.get("tx_id"))
    intent = (document or {}).get("freeze_intent")
    if isinstance(intent, dict) and intent.get("tx_id"):
        return str(intent.get("tx_id"))
    return ""


def commit_revoke_complete(path, document, *, consumed_revoke_commit=None, tx_id=None,
                           generation=None, grant_tx_id=None, dir_sync=None, replace=os.replace):
    """Restore the clean active writable state after every revoke fence is gone.

    The generation already advanced once when `revoke_unfreezing` was first
    persisted; converging back to `clean` must never bump it again. Publication
    re-reads the on-disk manifest and refuses a replaced grant, commit,
    generation or transaction.
    """
    path = Path(path)
    if path.is_symlink():
        raise ManifestError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    if pending_sync(path):
        complete_pending_sync(path, dir_sync=dir_sync)
    on_disk = load_manifest(path) if path.is_file() else {}
    state = str((on_disk or {}).get("challenge_state") or "")
    if state != REVOKE_UNFREEZING_STATE:
        raise ManifestError(
            "AUTHORITY_STATE_BLOCKED",
            "challenge_state=%s cannot converge a revoke_unfreezing completion" % (state or "clean"),
        )
    expected_commit = str(
        consumed_revoke_commit
        if consumed_revoke_commit is not None
        else (document or {}).get("consumed_revoke_commit") or ""
    )
    if not expected_commit or str(on_disk.get("consumed_revoke_commit") or "") != expected_commit:
        raise ManifestError(
            "REVOKE_RECEIPT_MISMATCH",
            "publication consumed_revoke_commit does not match the inspected revoke receipt",
        )
    expected_generation = current_generation(on_disk) if generation is None else int(generation)
    if current_generation(on_disk) != expected_generation:
        raise ManifestError(
            "AUTHORITY_STATE_BLOCKED",
            "publication generation %d does not match the inspected generation %d"
            % (current_generation(on_disk), expected_generation),
        )
    expected_tx = str(tx_id if tx_id is not None else _revoke_tx_id(document or on_disk))
    if expected_tx and _revoke_tx_id(on_disk) != expected_tx:
        raise ManifestError(
            "AUTHORITY_STATE_BLOCKED",
            "publication tx_id does not match the inspected revoke transaction",
        )
    inspected_grant = (document or on_disk or {}).get("active_grant")
    live_grant = on_disk.get("active_grant")
    if grant_tx_id is not None:
        live_tx = ""
        if isinstance(live_grant, dict):
            live_tx = str(live_grant.get("grant_tx_id") or "")
        if live_tx != str(grant_tx_id):
            raise ManifestError(
                "AUTHORITY_STATE_BLOCKED",
                "publication active_grant does not match the inspected grant",
            )
    elif inspected_grant != live_grant:
        raise ManifestError(
            "AUTHORITY_STATE_BLOCKED",
            "publication active_grant changed after inspection",
        )
    staged = copy.deepcopy(on_disk)
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = REVOKE_CLEAN_STATE
    staged["active_grant"] = None
    staged["freeze_intent"] = None
    staged["revoke_unfreezing"] = None
    staged["consumed_revoke_commit"] = None
    staged["generation"] = current_generation(on_disk)
    sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)
    return {
        "generation": staged["generation"],
        "bumped": False,
        "rolled_forward": False,
        "document": staged,
    }


def revoke_completion_residue(document):
    """Non-zero when any revoke fence field still marks the manifest."""
    state = document or {}
    residue = {}
    for field in ("active_grant", "freeze_intent", "revoke_unfreezing"):
        value = state.get(field)
        residue[field] = int(value not in (None, "", {}))
    residue["challenge_state"] = int(str(state.get("challenge_state") or "clean") != REVOKE_CLEAN_STATE)
    return residue


def revoke_completion_residue_total(document):
    return sum(int(value) for value in revoke_completion_residue(document).values())


# ---------------------------------------------------------------------------
# DL-96: the `PENDING -> REVOKED` target commit (zero generation bump) and the
# clean single-machine state after `--abandon` / `wipe --confirm-wipe`.
# Source DL-52 / DL-94 helpers above stay unchanged.
# ---------------------------------------------------------------------------

TARGET_REVOKE_SECTION = "target_revoke"
TARGET_REVOKE_FIELDS = ("revoke_commit", "receipt_sha256", "at")
TARGET_REVOKED_STATE = "REVOKED"
TARGET_CLEAN_STATE = "clean"
TARGET_REVOKE_INCOMPLETE_STATES = ("revoking", "revoke_pending", "revoke_unfreezing")


def commit_target_revoked(path, document, *, revoke_commit, receipt_sha256, challenge=None,
                          target_id=None, at=None, dir_sync=None, replace=os.replace):
    """Write `REVOKED` through `sync_manifest_durable` without bumping `generation`."""
    path = Path(path)
    if path.is_symlink():
        raise ManifestError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    if pending_sync(path):
        raise AuthorityError(
            "MANIFEST_DIR_SYNC_REQUIRED",
            "parent directory sync failed after os.replace; reconcile with sync_manifest_durable first",
        )
    on_disk = load_manifest(path) if path.is_file() else {}
    disk_state = str((on_disk or {}).get("challenge_state") or "")
    if disk_state != "PENDING":
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "challenge_state=%s forbids migrate_revoke_cutover" % (disk_state or "missing"),
        )
    if (on_disk or {}).get("active_grant") not in (None, "", {}):
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "an active grant forbids migrate_revoke_cutover",
        )
    staged = copy.deepcopy(document or on_disk or {})
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = TARGET_REVOKED_STATE
    staged[TARGET_REVOKE_SECTION] = {
        "revoke_commit": str(revoke_commit),
        "receipt_sha256": str(receipt_sha256),
        "challenge": str(challenge or ((on_disk or {}).get("target_prepare") or {}).get("challenge") or ""),
        "target_id": str(target_id or ((on_disk or {}).get("target_prepare") or {}).get("target_id") or ""),
        "at": at or utc_now(),
    }
    staged["generation"] = current_generation(on_disk if on_disk else staged)
    sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)
    return staged


def commit_target_clean(path, document, *, mode="abandon", at=None, dir_sync=None, replace=os.replace,
                        challenge=None):
    """`REVOKED -> clean` after `--abandon` or `wipe --confirm-wipe`, keeping the generation."""
    path = Path(path)
    if path.is_symlink():
        raise ManifestError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    if pending_sync(path):
        raise AuthorityError(
            "TARGET_REVOKE_INCOMPLETE",
            "wipe and abandon refuse while the target revoke is still incomplete",
        )
    on_disk = load_manifest(path) if path.is_file() else {}
    disk_state = str((on_disk or {}).get("challenge_state") or "")
    if disk_state in TARGET_REVOKE_INCOMPLETE_STATES:
        raise AuthorityError(
            "TARGET_REVOKE_INCOMPLETE",
            "wipe and abandon refuse while the target revoke is still incomplete",
        )
    if disk_state != TARGET_REVOKED_STATE:
        raise AuthorityError(
            "TARGET_NOT_REVOKED",
            "only a REVOKED target may abandon or wipe (challenge_state=%s)" % (disk_state or "missing"),
        )
    if (on_disk or {}).get("active_grant") not in (None, "", {}):
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "an active grant forbids a REVOKED target exit",
        )
    source = on_disk or document or {}
    verified = str(challenge or "")
    prepare_challenge = str((source.get("target_prepare") or {}).get("challenge") or "")
    if not verified or not prepare_challenge:
        raise AuthorityError(
            "REVOKE_HISTORY_MISSING",
            "REVOKED exit needs the original target_prepare challenge",
        )
    if verified != prepare_challenge:
        raise AuthorityError(
            "REVOKE_RECEIPT_MISMATCH",
            "the prepared challenge does not match the receipt-bound challenge",
        )
    history = revoke_history(source)
    revoke = source.get(TARGET_REVOKE_SECTION) or {}
    history.append(revoke_history_entry(
        source, challenge=verified, mode=mode,
        revoke_commit=revoke.get("revoke_commit") or "", at=at,
    ))
    staged = copy.deepcopy(document or on_disk or {})
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = TARGET_CLEAN_STATE
    staged["target_prepare"] = None
    staged[TARGET_REVOKE_SECTION] = None
    staged["active_grant"] = None
    staged["source_grant_key_sha256"] = None
    staged["target_exit"] = {"mode": str(mode), "at": at or utc_now()}
    staged[REVOKE_HISTORY_SECTION] = history
    retire_cutover_binding(staged)
    staged["generation"] = current_generation(on_disk if on_disk else staged)
    sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)
    return staged


def target_revoke_residue(document):
    """Non-zero while the target still carries prepare, revoke, or fingerprint residue."""
    state = document or {}
    return {
        "challenge_state": int(str(state.get("challenge_state") or TARGET_CLEAN_STATE) != TARGET_CLEAN_STATE),
        "target_prepare": int(bool(state.get("target_prepare"))),
        "target_revoke": int(bool(state.get(TARGET_REVOKE_SECTION))),
        "source_grant_key_sha256": int(bool(state.get("source_grant_key_sha256"))),
        "active_grant": int(state.get("active_grant") not in (None, "", {})),
    }


def target_revoke_residue_total(document):
    return sum(int(value) for value in target_revoke_residue(document).values())


# ---------------------------------------------------------------------------
# DL-151: `revoke_history` keeps the original `challenge` of every revoked
# target after `--abandon` and after `wipe --confirm-wipe`.
# ---------------------------------------------------------------------------

REVOKE_HISTORY_SECTION = "revoke_history"


def revoke_history(document):
    """Return history entries, refusing a malformed section instead of raising a raw error."""
    raw = (document or {}).get(REVOKE_HISTORY_SECTION)
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list):
        raise AuthorityError("REVOKE_HISTORY_INVALID", "revoke_history must be a list of entries")
    entries = []
    for entry in raw:
        if not isinstance(entry, dict) or not str(entry.get("challenge") or ""):
            raise AuthorityError("REVOKE_HISTORY_INVALID", "revoke_history contains a malformed entry")
        entries.append(dict(entry))
    return entries


def revoke_history_original_challenge(document):
    """The `challenge` recorded by the earliest revoke entry, or ``None``."""
    entries = revoke_history(document)
    if not entries:
        return None
    return str(entries[0].get("challenge") or "")


def revoke_history_entry(document, *, challenge, mode, revoke_commit="", at=None):
    history = revoke_history(document)
    return {
        "seq": len(history) + 1,
        "challenge": str(challenge),
        "mode": str(mode),
        "revoke_commit": str(revoke_commit),
        "at": at or utc_now(),
    }


# ---------------------------------------------------------------------------
# DL-112: `--reprepare` mints a fresh challenge and records the previous
# revoke commitment so the old receipt and any grant bound to it are void.
# ---------------------------------------------------------------------------

INVALIDATED_RECEIPTS_SECTION = "invalidated_receipts"


def invalidated_receipts(document):
    """Return the recorded invalidated revoke commitments, refusing a malformed list."""
    raw = (document or {}).get(INVALIDATED_RECEIPTS_SECTION)
    if raw in (None, "", []):
        return []
    if not isinstance(raw, list):
        raise AuthorityError("INVALIDATED_RECEIPTS_INVALID", "invalidated_receipts must be a list")
    commits = []
    for item in raw:
        text = str(item or "")
        if not text:
            raise AuthorityError("INVALIDATED_RECEIPTS_INVALID", "invalidated_receipts contains an empty entry")
        commits.append(text)
    return commits


def receipt_is_invalidated(document, revoke_commit):
    wanted = str(revoke_commit or "")
    return bool(wanted) and wanted in invalidated_receipts(document)


def commit_target_reprepared(path, document, *, challenge, target_id, source_grant_key_sha256,
                             dir_sync=None, replace=os.replace, assets=None):
    """`REVOKED -> PENDING` with a fresh challenge, zero generation bump, old receipt void."""
    path = Path(path)
    if path.is_symlink():
        raise ManifestError("MANIFEST_CORRUPT", "manifest path must not be a symlink")
    if pending_sync(path):
        raise AuthorityError(
            "MANIFEST_DIR_SYNC_REQUIRED",
            "parent directory sync failed after os.replace; reconcile with sync_manifest_durable first",
        )
    on_disk = load_manifest(path) if path.is_file() else {}
    disk_state = str((on_disk or {}).get("challenge_state") or "")
    if disk_state != TARGET_REVOKED_STATE:
        raise AuthorityError(
            "AUTHORITY_STATE_BLOCKED",
            "challenge_state=%s forbids --reprepare" % (disk_state or "missing"),
        )
    if (on_disk or {}).get("active_grant") not in (None, "", {}):
        raise AuthorityError("AUTHORITY_STATE_BLOCKED", "an active grant forbids --reprepare")
    previous = str(((on_disk or {}).get("target_prepare") or {}).get("challenge") or "")
    fresh = str(challenge or "")
    if not fresh or not previous:
        raise AuthorityError("TARGET_CHALLENGE_REUSED", "--reprepare needs the prior challenge and a fresh one")
    if fresh == previous:
        raise AuthorityError("TARGET_CHALLENGE_REUSED", "--reprepare could not mint a fresh challenge")
    history = revoke_history(on_disk or document or {})
    prior = invalidated_receipts(on_disk or document or {})
    old_commit = str(((on_disk or {}).get(TARGET_REVOKE_SECTION) or {}).get("revoke_commit") or "")
    if old_commit and old_commit not in prior:
        prior.append(old_commit)
    staged = copy.deepcopy(document or on_disk or {})
    staged["manifest_version"] = staged.get("manifest_version", MANIFEST_VERSION)
    staged["challenge_state"] = "PENDING"
    staged["source_grant_key_sha256"] = str(source_grant_key_sha256)
    staged["pinned_source_grant_key_sha256"] = str(source_grant_key_sha256)
    staged["target_prepare"] = {
        "target_id": str(target_id),
        "challenge": fresh,
        "source_grant_key_sha256": str(source_grant_key_sha256),
        "prepared_at": utc_now(),
    }
    recorded = [str(item) for item in (assets or ()) if str(item)]
    if recorded:
        staged["target_prepare"]["assets"] = recorded
    staged[TARGET_REVOKE_SECTION] = None
    staged["active_grant"] = None
    staged[REVOKE_HISTORY_SECTION] = history
    staged[INVALIDATED_RECEIPTS_SECTION] = prior
    retire_cutover_binding(staged)
    staged["generation"] = current_generation(on_disk if on_disk else staged)
    sync_manifest_durable(path, staged, dir_sync=dir_sync, replace=replace)
    return staged


if __name__ == "__main__":
    raise SystemExit(main())
