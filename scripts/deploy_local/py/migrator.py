"""Migrate export freeze and unfreeze state machine.

Every host, Docker and PostgreSQL interaction is routed through injected
drivers so the whole freeze sequence can be exercised offline: a driver only
has to answer ``run(argv) -> (returncode, stdout, stderr)`` for the host and
``query(sql, params)`` / ``execute(sql, params)`` for PostgreSQL. The module
never opens a socket, spawns a container or writes outside the authority root
it is handed.
"""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
import platform
import re
import stat
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path
import shutil
import secrets
import urllib.parse
import copy
import io
import subprocess
import tempfile
import time
import errno
import hmac
import datetime
import getpass
import signal
import tarfile
import threading

try:
    from . import backup_restore as br
    from . import ed25519_stdlib as ed25519
    from . import manifest as mf
    from . import platform_probe as probe
    from . import updater as upd
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import backup_restore as br
    import ed25519_stdlib as ed25519
    import manifest as mf
    import platform_probe as probe
    import updater as upd


# ---------------------------------------------------------------------------
# DL-22: `migrate export` write preflight, external PostgreSQL SQL proofs and
# the single `freeze_manifest`.
# ---------------------------------------------------------------------------

MIGRATE_EXPORT_OP = "migrate_export"
MIGRATE_UNFREEZE_OP = "migrate_unfreeze"
FREEZE_STATE_NAME = "pre_freeze_state.json"
FREEZE_STATE_SCHEMA = "mega2.pre-freeze-state.v1"
FREEZE_MANIFEST_SCHEMA = "mega2.freeze-manifest.v1"
STORAGE_FENCE_VERIFIED_NAME = "storage-fence-verified.json"
STORAGE_FENCE_SCHEMA = "mega2.storage-fence-verified.v1"
FREEZE_SERVICE_FIELDS = (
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
EXTERNAL_PG_LOCK_KEYS = (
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
    "lock_phase",
    "apply_order",
)
MANAGED_DB_GUCS = ("default_transaction_read_only", "search_path")
ACL_WRITE_TOKENS = ("GRANT", "REVOKE", "ALTER", "CREATE", "DROP", "UPDATE", "INSERT", "DELETE")

MIGRATE_EXPORT_CLI_OPEN = True
MIGRATE_UNFREEZE_CLI_OPEN = True
MIGRATE_REVOKE_RECEIPT_CLI_OPEN = True


class MigrateError(RuntimeError):
    """A migrate refusal with a stable machine readable code."""

    def __init__(self, code, message=""):
        super().__init__(message or code)
        self.code = code
        self.message = message or code

    def as_dict(self):
        return {"error": {"code": self.code, "message": self.message}}


def freeze_state_path(authority_root):
    return Path(authority_root) / FREEZE_STATE_NAME


def migrate_gate_state():
    """Which `migrate` CLI entries are open in this snapshot."""
    state = {
        "migrate export": bool(globals().get("MIGRATE_EXPORT_CLI_OPEN", False)),
        "migrate unfreeze": bool(globals().get("MIGRATE_UNFREEZE_CLI_OPEN", False)),
        "migrate unfreeze revoke-receipt": bool(globals().get("MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False)),
    }
    if "MIGRATE_CUTOVER_CLI_OPEN" in globals() or "MIGRATE_CUTOVER_EXPORT_CLI_OPEN" in globals():
        state["migrate export cutover"] = bool(globals().get(
            "MIGRATE_CUTOVER_EXPORT_CLI_OPEN", globals().get("MIGRATE_CUTOVER_CLI_OPEN", False)
        ))
    if "MIGRATE_DRILL_CLI_OPEN" in globals():
        state["migrate import drill"] = bool(MIGRATE_DRILL_CLI_OPEN)
        state["migrate import cutover"] = bool(globals().get("MIGRATE_CUTOVER_CLI_OPEN", False))
    if "MIGRATE_DRILL_CLEANUP_CLI_OPEN" in globals():
        state["migrate drill-cleanup"] = bool(MIGRATE_DRILL_CLEANUP_CLI_OPEN)
    if "MIGRATE_TARGET_CLI_OPEN" in globals():
        state["migrate prepare-target"] = bool(MIGRATE_TARGET_CLI_OPEN)
    if "MIGRATE_REVOKE_CUTOVER_CLI_OPEN" in globals():
        state["migrate revoke-cutover"] = bool(MIGRATE_REVOKE_CUTOVER_CLI_OPEN)
    if "MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN" in globals():
        state["migrate authorize-cutover"] = bool(MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN)
        state["migrate cutover"] = False
    return state


def migrate_gate_refusal_code(entry):
    """Refusal code for a `migrate` entry that is still closed, else ``None``."""
    if entry == "migrate export":
        return None if globals().get("MIGRATE_EXPORT_CLI_OPEN", False) else "MIGRATE_EXPORT_NOT_YET_ENABLED"
    if entry == "migrate export drill":
        opened = globals().get("MIGRATE_DRILL_EXPORT_CLI_OPEN", False)
        return None if opened else "MIGRATE_EXPORT_NOT_YET_ENABLED"
    if entry == "migrate export cutover":
        opened = globals().get("MIGRATE_CUTOVER_EXPORT_CLI_OPEN", globals().get("MIGRATE_CUTOVER_CLI_OPEN", False))
        return None if opened else "MIGRATE_CUTOVER_NOT_YET_ENABLED"
    if entry == "migrate unfreeze":
        return None if globals().get("MIGRATE_UNFREEZE_CLI_OPEN", False) else "MIGRATE_UNFREEZE_NOT_YET_ENABLED"
    if entry == "migrate unfreeze revoke-receipt":
        return None if globals().get("MIGRATE_REVOKE_RECEIPT_CLI_OPEN", False) else "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"
    if entry == "migrate import drill":
        if "MIGRATE_DRILL_CLI_OPEN" not in globals():
            return "MIGRATE_DRILL_NOT_YET_ENABLED"
        return None if MIGRATE_DRILL_CLI_OPEN else "MIGRATE_DRILL_NOT_YET_ENABLED"
    if entry == "migrate import cutover":
        return None if globals().get("MIGRATE_CUTOVER_CLI_OPEN", False) else "MIGRATE_CUTOVER_NOT_YET_ENABLED"
    if entry == "migrate drill-cleanup":
        return None if globals().get("MIGRATE_DRILL_CLEANUP_CLI_OPEN", False) else "MIGRATE_DRILL_NOT_YET_ENABLED"
    if entry == "migrate prepare-target":
        return None if globals().get("MIGRATE_TARGET_CLI_OPEN", False) else "MIGRATE_TARGET_NOT_YET_ENABLED"
    if entry == "migrate revoke-cutover":
        return None if globals().get("MIGRATE_REVOKE_CUTOVER_CLI_OPEN", False) else "MIGRATE_REVOKE_CUTOVER_NOT_YET_ENABLED"
    if entry == "migrate cutover":
        return "MIGRATE_ENTRY_UNWIRED"
    if entry == "migrate authorize-cutover":
        return None if globals().get("MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN", False) else "MIGRATE_CUTOVER_NOT_YET_ENABLED"
    if entry == "migrate show-grant-pubkey":
        return None
    raise MigrateError("UNKNOWN_MIGRATE_ENTRY", "unknown migrate entry %r" % entry)


def migrate_export_authority(manifest_path, authority_root=None, *, docker=None, project=None):
    """Canonical (2): the operation-indexed, read-only write authority check.

    `inspect_local_write_authority(manifest, "migrate_export", read_only=True)`
    refuses a frozen or pending state before a single query is issued, so a
    second `migrate export` can never re-enter an existing freeze.
    Passing `docker` makes the inspection verify both authority anchors.
    """
    info = mf.inspect_local_write_authority(
        manifest_path, MIGRATE_EXPORT_OP, read_only=True, authority_root=authority_root,
        docker=docker, project=project,
    )
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(
            error.get("code") or "WRITE_AUTHORITY_REFUSED",
            error.get("message") or "write authority refused %s" % MIGRATE_EXPORT_OP,
        )
    return info


def database_session(pg, database):
    """A session attached to `database`; one connection never answers for another.

    Schema privileges, relation ACLs, default ACLs and the metadata family are
    per-database catalogs, so the attachment is verified before any of them is read.
    """
    factory = getattr(pg, "for_database", None)
    session = factory(str(database)) if callable(factory) else pg
    rows = session.query(br.PG_CURRENT_DATABASE_SQL, ())
    observed = rows[0].get("datname") if len(rows or ()) == 1 and isinstance(rows[0], dict) else None
    if observed != str(database):
        raise MigrateError(
            "EXTERNAL_PG_DATABASE_MISMATCH",
            "the session for database %s is attached to %s" % (database, observed or "?"),
        )
    return session


class ReadOnlyPg:
    """Preflight proxy: only a single read-only SELECT reaches the instance."""

    def __init__(self, pg):
        self._pg = pg
        self.queries = []
        self.refused_writes = []

    def query(self, sql, params=()):
        if not sql_is_read_only(sql):
            self.refused_writes.append((sql, tuple(params)))
            raise MigrateError(
                "WRITE_BEFORE_FREEZE",
                "the read-only migrate preflight refused a non-SELECT statement: %s" % sql,
            )
        self.queries.append((sql, tuple(params)))
        return self._pg.query(sql, params)

    def for_database(self, database):
        """The same read-only audit trail over a session attached to `database`."""
        scoped = ReadOnlyPg(database_session(self._pg, database))
        scoped.queries = self.queries
        scoped.refused_writes = self.refused_writes
        return scoped

    def execute(self, sql, params=()):
        self.refused_writes.append((sql, tuple(params)))
        raise MigrateError(
            "WRITE_BEFORE_FREEZE",
            "the read-only migrate preflight issued a write: %s" % sql,
        )


_SQL_WRITE_WORDS = (
    "INSERT", "UPDATE", "DELETE", "TRUNCATE", "GRANT", "REVOKE", "ALTER",
    "CREATE", "DROP", "SET", "COPY", "CALL", "DO", "VACUUM", "ANALYZE",
    "COMMENT", "SECURITY", "LOCK", "REINDEX", "CLUSTER", "REFRESH",
)


def sql_is_read_only(sql):
    """True only for one SELECT whose text contains no write keyword."""
    text = " ".join(str(sql or "").split())
    if not text:
        return False
    head = text.split(" ", 1)[0].upper()
    if head != "SELECT":
        return False
    words = {word.strip('",();').upper() for word in text.replace("(", " ").replace(")", " ").split()}
    return not any(word in words for word in _SQL_WRITE_WORDS)


def acl_role_privileges(datacl, role):
    """Every privilege letter granted to `role`, across repeated `datacl` entries and representations."""
    wanted = str(role)
    merged = {}
    for grantee, grants, _grantor in parse_datacl(datacl) or ():
        if grantee != wanted:
            continue
        for letter, option in grants.items():
            merged[letter] = bool(merged.get(letter)) or bool(option)
    return "".join(letter + ("*" if merged[letter] else "") for letter in merged)


def acl_has_public_connect(datacl):
    """`datacl` NULL means the default ACL, where PUBLIC may connect."""
    if datacl is None:
        return True
    return "c" in acl_role_privileges(datacl, "")


def managed_role_names(managed_roles):
    names = [str(role) for role in managed_roles]
    if not names:
        raise MigrateError("EXTERNAL_PG_ROLES_MISSING", "no managed role was configured")
    return names


def external_role_attributes(pg, role):
    rows = pg.query(
        "SELECT rolname, rolsuper, rolcreaterole, rolbypassrls FROM pg_roles WHERE rolname = %s",
        (role,),
    )
    if not rows:
        raise MigrateError("EXTERNAL_PG_ROLE_MISSING", "role %s is not visible" % role)
    return rows[0]


def assert_grantor_premise(pg, export_role, control_roles, managed_dbs):
    """AC2: the administrator holds CREATEROLE; the dedicated reader may not.

    The export role is still forbidden from being a superuser and must hold
    `pg_signal_backend`. Every managed database must be visible so the grantor
    is tied to `mega2` and `views`, not only to a global role attribute.
    """
    roles = [str(role) for role in control_roles]
    if not roles:
        raise MigrateError("EXTERNAL_PG_CONTROL_SCOPE", "an administrator control role is required")
    admin = roles[0]
    admin_row = external_role_attributes(pg, admin)
    if admin_row.get("rolsuper"):
        raise MigrateError(
            "EXTERNAL_PG_SUPERUSER_FORBIDDEN",
            "role %s is a superuser; the migrate grant path requires a non-superuser" % admin,
        )
    if not admin_row.get("rolcreaterole"):
        raise MigrateError(
            "EXTERNAL_PG_NO_CREATEROLE",
            "administrator %s lacks CREATEROLE for the managed databases" % admin,
        )
    export_row = external_role_attributes(pg, export_role)
    if export_row.get("rolsuper"):
        raise MigrateError(
            "EXTERNAL_PG_SUPERUSER_FORBIDDEN",
            "export role %s is a superuser" % export_role,
        )
    signal = pg.query(
        "SELECT pg_has_role(%s, 'pg_signal_backend', 'MEMBER') AS ok",
        (export_role,),
    )
    if not signal or not signal[0].get("ok"):
        raise MigrateError(
            "EXTERNAL_PG_NO_SIGNAL_BACKEND",
            "role %s lacks pg_signal_backend membership" % export_role,
        )
    databases = [str(db) for db in managed_dbs]
    owners = pg.query(
        "SELECT d.datname AS db, pg_get_userbyid(d.datdba) AS owner "
        "FROM pg_database d WHERE d.datname = ANY(%s)",
        (databases,),
    )
    seen = {row.get("db") for row in owners}
    missing = [db for db in databases if db not in seen]
    if missing:
        raise MigrateError(
            "EXTERNAL_PG_GRANTOR_UNPROVEN",
            "grantor premise has no database row for %s" % ",".join(missing),
        )
    return {
        "role": export_role,
        "administrator": admin,
        "rolsuper": False,
        "rolcreaterole": True,
        "export_createrole": bool(export_row.get("rolcreaterole")),
        "signal_backend": True,
        "databases": databases,
    }


def assert_managed_and_control_disjoint(managed_roles, control_roles):
    """`$managed_roles ∩ $control_and_migrator_roles == ∅` (the DL-85 check)."""
    managed = [str(role) for role in managed_roles]
    control = [str(role) for role in control_roles]
    overlap = sorted(set(managed).intersection(control))
    if overlap:
        raise MigrateError(
            "EXTERNAL_PG_ROLE_OVERLAP",
            "roles are both managed and control: %s" % ",".join(overlap),
        )
    return {"disjoint": True}


def assert_control_roles_direct_connect(pg, control_roles, managed_dbs, export_role):
    """AC3: every control role and the export role hold an explicit CONNECT."""
    roles = []
    for role in list(control_roles) + [export_role]:
        text = str(role)
        if text not in roles:
            roles.append(text)
    databases = [str(db) for db in managed_dbs]
    if not roles or not databases:
        raise MigrateError("EXTERNAL_PG_CONTROL_SCOPE", "control roles and managed databases are both required")
    rows = pg.query(
        "SELECT r.rolname AS role, d.datname AS db, "
        "has_database_privilege(r.rolname, d.datname, 'CONNECT') AS ok, d.datacl AS datacl "
        "FROM pg_roles r CROSS JOIN pg_database d "
        "WHERE r.rolname = ANY(%s) AND d.datname = ANY(%s)",
        (roles, databases),
    )
    proof = {}
    observed_acl = {}
    for row in rows:
        role = row.get("role")
        db = row.get("db")
        direct = "c" in acl_role_privileges(row.get("datacl"), role)
        allowed = bool(row.get("ok"))
        proof["%s@%s" % (role, db)] = {"direct": direct, "connect": allowed, "datacl": row.get("datacl")}
        observed_acl.setdefault(db, row.get("datacl"))
        if not direct or not allowed:
            raise MigrateError(
                "EXTERNAL_PG_CONTROL_CONNECT_MISSING",
                "control role %s has no direct explicit CONNECT on %s" % (role, db),
            )
    missing = [
        "%s@%s" % (role, db)
        for role in roles
        for db in databases
        if "%s@%s" % (role, db) not in proof
    ]
    if missing:
        raise MigrateError(
            "EXTERNAL_PG_CONTROL_CONNECT_MISSING",
            "no CONNECT proof for %s" % ",".join(missing),
        )
    return {"roles": roles, "databases": databases, "proof": proof, "datacl": observed_acl}


def _expand_inherited_groups(managed, memberships):
    expanded = set(managed)
    changed = True
    while changed:
        changed = False
        for row in memberships:
            parent = str(row.get("parent") or "")
            member = str(row.get("member") or "")
            if member in expanded and parent and parent not in expanded:
                expanded.add(parent)
                changed = True
    return sorted(expanded)


def prove_managed_roles_isolated_from_unrelated(pg, managed_dbs, managed_roles, unrelated_db, control_roles=()):
    """AC4: managed roles and the groups they inherit do not share database `B`."""
    if unrelated_db is None or str(unrelated_db).strip() == "":
        raise MigrateError(
            "BACKUP_CONSISTENCY_UNPROVABLE",
            "unrelated database B was not configured; isolation is unproved",
        )
    roles = managed_role_names(managed_roles)
    control = {str(role) for role in control_roles}
    databases = [str(db) for db in managed_dbs]
    checks = []
    try:
        rows = pg.query("SELECT datname, datacl FROM pg_database WHERE datname = %s", (unrelated_db,))
        if not rows:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "unrelated database %s cannot be read back" % unrelated_db,
            )
        memberships = pg.query(
            "SELECT pg_get_userbyid(m.roleid) AS parent, pg_get_userbyid(m.member) AS member "
            "FROM pg_auth_members m",
            (),
        )
        expanded = _expand_inherited_groups(roles, memberships)
        inherited = [role for role in expanded if role not in set(roles)]
        checks.append({"check": "inherited", "shared": inherited})
        datacl = rows[0].get("datacl")
        public_connect = acl_has_public_connect(datacl)
        granted = sorted(role for role in expanded if "c" in acl_role_privileges(datacl, role))
        checks.append({"check": "acl", "shared": granted, "public_connect": public_connect})
        if granted:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "managed roles hold CONNECT on unrelated database %s: %s" % (unrelated_db, ",".join(granted)),
            )
        sessions = pg.query(
            "SELECT usename, datname FROM pg_stat_activity WHERE usename = ANY(%s) AND NOT (datname = ANY(%s))",
            (expanded, databases),
        )
        checks.append({"check": "sessions", "shared": [row.get("usename") for row in sessions]})
        if sessions:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "managed roles hold sessions on an unrelated database: %s"
                % ",".join(sorted(str(row.get("usename")) for row in sessions)),
            )
        outsiders = sorted({
            str(row.get("member"))
            for row in memberships
            if str(row.get("parent")) in set(roles)
            and str(row.get("member")) not in set(roles)
            and str(row.get("member")) not in control
        })
        checks.append({"check": "memberships", "shared": outsiders})
        if outsiders:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "managed roles share a group with a non-managed member: %s" % ",".join(outsiders),
            )
        depends = pg.query(
            "SELECT count(*) AS shared FROM pg_shdepend s JOIN pg_database d ON d.oid = s.dbid "
            "WHERE d.datname = %s AND s.refclassid = 'pg_authid'::regclass "
            "AND s.refobjid IN (SELECT oid FROM pg_roles WHERE rolname = ANY(%s))",
            (unrelated_db, expanded),
        )
        if not isinstance(depends, (list, tuple)) or len(depends) != 1 or not isinstance(depends[0], dict):
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "unrelated database %s ownership read-back did not return exactly one row" % unrelated_db,
            )
        shared = depends[0].get("shared")
        if type(shared) is not int or shared < 0:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "unrelated database %s ownership count is not a non-negative integer" % unrelated_db,
            )
        checks.append({"check": "shdepend", "shared": shared})
        if shared:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "managed roles own %d object(s) inside unrelated database %s" % (shared, unrelated_db),
            )
        owned_db = pg.query(
            "SELECT d.datname FROM pg_database d WHERE d.datname = %s "
            "AND d.datdba IN (SELECT oid FROM pg_roles WHERE rolname = ANY(%s))",
            (unrelated_db, expanded),
        )
        checks.append({"check": "datdba", "shared": [row.get("datname") for row in owned_db]})
        if owned_db:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "managed roles own unrelated database %s" % unrelated_db,
            )
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError(
            "BACKUP_CONSISTENCY_UNPROVABLE",
            "unrelated database %s read-back failed: %s" % (unrelated_db, exc),
        ) from exc
    return {"unrelated_db": unrelated_db, "proved": True, "checks": checks, "expanded_roles": expanded}


def assert_business_dsn_schema_create(pg, targets):
    """AC5: each business DSN role holds CREATE on its own database and schema."""
    if not targets:
        raise MigrateError("EXTERNAL_PG_SCHEMA_CREATE_MISSING", "no business DSN target was configured")
    proof = []
    for target in targets:
        role = target["role"]
        schema = target["schema"]
        database = target["database"]
        try:
            rows = database_session(pg, database).query(
                "SELECT has_schema_privilege(%s, %s, 'CREATE') AS ok, current_database() AS db, %s AS expected_db",
                (role, schema, database),
            )
        except MigrateError:
            raise
        except Exception as exc:
            raise MigrateError(
                "EXTERNAL_PG_SCHEMA_CREATE_MISSING",
                "schema CREATE on %s.%s could not be read: %s" % (database, schema, exc),
            ) from exc
        if not rows or rows[0].get("db") != database or not rows[0].get("ok"):
            raise MigrateError(
                "EXTERNAL_PG_SCHEMA_CREATE_MISSING",
                "role %s lacks CREATE on schema %s of database %s" % (role, schema, database),
            )
        proof.append({"role": role, "schema": schema, "database": database, "create": True})
    return {"create": True, "targets": proof}


def ordered_managed_dbs(managed_dbs, apply_order, maintenance_db=None):
    """The single apply order: `apply_order` first, then the remaining names."""
    databases = [str(db) for db in managed_dbs]
    if len(set(databases)) != len(databases):
        raise MigrateError("EXTERNAL_PG_DATABASE_DUPLICATE", "managed databases repeat an entry")
    order = [str(db) for db in apply_order or () if str(db) in set(databases)]
    order.extend(sorted(db for db in databases if db not in set(order)))
    if maintenance_db and maintenance_db in set(order):
        raise MigrateError(
            "EXTERNAL_PG_MAINTENANCE_SCOPE",
            "the maintenance database %s must not be a managed database" % maintenance_db,
        )
    return order


def _require_complete_rows(rows, expected, label):
    if rows is None:
        raise MigrateError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "%s read-back returned no result" % label)
    return list(rows)


def sample_managed_db_preimage(pg, managed_dbs, apply_order, managed_roles=(), *, maintenance_db=None):
    """AC6: read every documented preimage field from the catalog."""
    order = ordered_managed_dbs(managed_dbs, apply_order, maintenance_db)
    roles = [str(role) for role in managed_roles]
    databases = {}
    for db in order:
        rows = _require_complete_rows(
            pg.query("SELECT datname, datacl, datconnlimit FROM pg_database WHERE datname = %s", (db,)),
            [db],
            db,
        )
        if not rows:
            raise MigrateError("EXTERNAL_PG_DATABASE_MISSING", "managed database %s is not visible" % db)
        row = rows[0]
        datacl = row.get("datacl")
        settings = _require_complete_rows(pg.query(
            "SELECT setconfig FROM pg_db_role_setting WHERE setdatabase = "
            "(SELECT oid FROM pg_database WHERE datname = %s) AND setrole = 0",
            (db,),
        ), [], "db settings")
        role_settings = _require_complete_rows(pg.query(
            "SELECT setrole, setconfig FROM pg_db_role_setting WHERE setdatabase = "
            "(SELECT oid FROM pg_database WHERE datname = %s) AND setrole <> 0",
            (db,),
        ), [], "role settings")
        gucs = _require_complete_rows(database_session(pg, db).query(
            "SELECT name, setting, %s AS db FROM pg_settings WHERE name = ANY(%s) AND source <> 'default'",
            (db, list(MANAGED_DB_GUCS)),
        ), [], "gucs")
        grants = _require_complete_rows(pg.query(
            "SELECT r.rolname AS role, has_database_privilege(r.rolname, %s, 'CONNECT') AS ok "
            "FROM pg_roles r WHERE r.rolname = ANY(%s)",
            (db, roles),
        ), roles, "role connect") if roles else []
        if roles and {item.get("role") for item in grants} != set(roles):
            raise MigrateError(
                "EXTERNAL_PG_PREIMAGE_INCOMPLETE",
                "managed role CONNECT read-back for %s is incomplete" % db,
            )
        session = database_session(pg, db)
        schema_acl = _require_complete_rows(session.query(
            "SELECT n.nspname AS schema, c.relname AS relation, c.relacl AS acl "
            "FROM pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid "
            "WHERE n.nspname <> 'pg_catalog' AND %s = %s",
            (db, db),
        ), [], "schema acl")
        default_acl = _require_complete_rows(session.query(
            "SELECT d.defaclrole, d.defaclnamespace, d.defaclacl FROM pg_default_acl d WHERE %s = %s",
            (db, db),
        ), [], "default acl")
        memberships = _require_complete_rows(pg.query(
            "SELECT pg_get_userbyid(m.roleid) AS parent, pg_get_userbyid(m.member) AS member "
            "FROM pg_auth_members m WHERE pg_get_userbyid(m.member) = ANY(%s)",
            (roles,),
        ), [], "memberships") if roles else []
        limits = _require_complete_rows(pg.query(
            "SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = ANY(%s)",
            (roles,),
        ), roles, "connlimit") if roles else []
        if roles and {item.get("rolname") for item in limits} != set(roles):
            raise MigrateError(
                "EXTERNAL_PG_PREIMAGE_INCOMPLETE",
                "connection limits for %s are incomplete" % db,
            )
        databases[db] = {
            "orig_managed_db_acl": datacl,
            "orig_managed_db_settings": (settings[0].get("setconfig") if settings else []) or [],
            "orig_datacl": datacl,
            "orig_schema_table_acl": [
                {"schema": item.get("schema"), "relation": item.get("relation"), "acl": item.get("acl")}
                for item in schema_acl
            ],
            "orig_role_privs": grants,
            "orig_db_gucs": {item.get("name"): item.get("setting") for item in gucs if item.get("db") in (None, db)},
            "orig_connlimit": int(row.get("datconnlimit") if row.get("datconnlimit") is not None else -1),
            "orig_default_acl": [dict(item) for item in default_acl],
            "orig_role_memberships": [
                {"parent": item.get("parent"), "member": item.get("member")} for item in memberships
            ],
            "orig_db_settings": (settings[0].get("setconfig") if settings else []) or [],
            "orig_role_connlimits": {item.get("rolname"): int(item.get("rolconnlimit")) for item in limits},
            "orig_role_settings": [
                {"setrole": item.get("setrole"), "setconfig": item.get("setconfig")} for item in role_settings
            ],
            "public_connect": acl_has_public_connect(datacl),
            "role_connect": {item.get("role"): bool(item.get("ok")) for item in grants},
        }
    return {
        "apply_order": order,
        "lock_phase": "unmodified",
        "maintenance_db": maintenance_db,
        "mechanism": "revoke_connect",
        "databases": databases,
    }


def build_freeze_manifest(
    *,
    project,
    deployment_id,
    generation,
    freeze_seq,
    services,
    managed_dbs,
    managed_roles,
    control_roles,
    external_pg_lock_state,
    mount_groups,
    binds,
    ports,
    redis,
    rustfs,
    storage_paths,
    source_grant_key_sha256=None,
):
    """AC6: one authoritative `freeze_manifest` built from the sampled preimage."""
    databases = external_pg_lock_state.get("databases") or {}
    manifest = {
        "schema": FREEZE_MANIFEST_SCHEMA,
        "version": 1,
        "project": project,
        "deployment_id": deployment_id,
        "generation": int(generation),
        "freeze_seq": int(freeze_seq),
        "services": [dict(item) for item in services],
        "external_pg": {
            "managed_dbs": [str(db) for db in managed_dbs],
            "managed_roles": [str(role) for role in managed_roles],
            "control_roles": [str(role) for role in control_roles],
            "lock_state": external_pg_lock_state,
            "orig_managed_db_acl": {
                db: entry.get("orig_managed_db_acl") for db, entry in databases.items()
            },
            "orig_managed_db_settings": {
                db: entry.get("orig_managed_db_settings") for db, entry in databases.items()
            },
        },
        "mount_groups": dict(mount_groups or {}),
        "binds": [dict(item) for item in binds],
        "ports": dict(ports or {}),
        "redis": dict(redis or {}),
        "rustfs": dict(rustfs or {}),
        "storage_paths": list(storage_paths or ()),
        "source_grant_key_sha256": source_grant_key_sha256,
    }
    validate_freeze_manifest(manifest)
    return manifest


_PREIMAGE_FIELDS = (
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


def validate_freeze_manifest(manifest):
    """A frozen manifest names one project, deployment and generation, and every database."""
    if manifest.get("schema") != FREEZE_MANIFEST_SCHEMA:
        raise MigrateError("FREEZE_MANIFEST_SCHEMA", "unexpected freeze_manifest schema")
    if not manifest.get("project") or not manifest.get("deployment_id"):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze_manifest is missing project or deployment_id")
    external = manifest.get("external_pg") or {}
    databases = [str(db) for db in external.get("managed_dbs") or ()]
    lock_state = external.get("lock_state") or {}
    order = [str(db) for db in lock_state.get("apply_order") or ()]
    if sorted(databases) != sorted(order) or len(order) != len(set(order)):
        raise MigrateError(
            "FREEZE_MANIFEST_DUPLICATE",
            "the freeze_manifest must carry every managed database exactly once",
        )
    database_map = lock_state.get("databases") or {}
    if set(database_map) != set(order):
        raise MigrateError(
            "FREEZE_MANIFEST_INCOMPLETE",
            "freeze_manifest database map does not match apply_order",
        )
    for db in order:
        entry = database_map.get(db) or {}
        missing = [field for field in _PREIMAGE_FIELDS if field not in entry]
        if missing:
            raise MigrateError(
                "FREEZE_MANIFEST_INCOMPLETE",
                "database %s lacks preimage fields %s" % (db, ",".join(missing)),
            )
    if not manifest.get("services"):
        raise MigrateError("FREEZE_MANIFEST_SERVICES", "the freeze_manifest carries no service tuple")
    for entry in manifest["services"]:
        missing = [field for field in FREEZE_SERVICE_FIELDS if field not in entry]
        if missing:
            raise MigrateError(
                "FREEZE_SERVICE_INCOMPLETE",
                "service tuple lacks %s" % ",".join(missing),
            )
    return manifest


def assert_preflight_left_no_trace(authority_root, statements):
    """AC8: a refused preflight leaves the historical site byte-for-byte intact."""
    offending = [statement for statement in statements if not sql_is_read_only(statement)]
    if offending:
        raise MigrateError("WRITE_BEFORE_FREEZE", "preflight issued a write: %s" % offending[0])
    return {"authority_root": str(authority_root), "statements": len(statements), "writes": 0}


def assert_export_entry_clear(authority_root, locks_held, docker):
    """Canonical (1): both locks are held and no residual freeze evidence remains."""
    if locks_held is not True:
        raise MigrateError(
            "FREEZE_LOCKS_REQUIRED",
            "migrate export requires both freeze locks before any catalog read",
        )
    if docker is None or not hasattr(docker, "orphan_freeze_tags"):
        raise MigrateError(
            "MIGRATE_RESIDUAL_READER_REQUIRED",
            "migrate export requires a Docker reader for orphan freeze tags",
        )
    root = Path(authority_root)
    residual = []
    if freeze_state_path(root).exists():
        pending_anchor = False
        try:
            pending = json.loads(freeze_state_path(root).read_text(encoding="utf-8"))
            pending_anchor = pending.get("stage") == "anchor-pending"
        except (OSError, ValueError):
            pending_anchor = False
        if not pending_anchor:
            residual.append(FREEZE_STATE_NAME)
    residual.extend(path.name for path in sorted(root.glob("rollback-compose-*.yml")))
    orphans = list(docker.orphan_freeze_tags() or [])
    if residual or orphans:
        raise MigrateError(
            "FREEZE_RESIDUAL_PRESENT",
            "existing freeze evidence blocks a new export: %s" % ",".join(residual + orphans),
        )
    return {"locks_held": True, "residuals": 0}


def _business_targets(managed_dbs, business_dsn_role, schema, business_targets):
    if business_targets:
        targets = list(business_targets)
        missing = sorted({str(db) for db in managed_dbs} - {str(item.get("database")) for item in targets})
        if missing:
            raise MigrateError(
                "EXTERNAL_PG_SCHEMA_CREATE_MISSING",
                "no business DSN target covers managed database(s) %s" % ",".join(missing),
            )
        return targets
    role = business_dsn_role
    return [{"role": role, "schema": schema, "database": str(db)} for db in managed_dbs]


def _acl_same(left, right):
    return list(left or []) == list(right or [])


def migrate_export_preflight(
    *,
    manifest_path,
    authority_root,
    pg,
    managed_dbs,
    managed_roles,
    control_roles,
    apply_order,
    maintenance_db,
    export_role,
    unrelated_db,
    schema,
    business_dsn_role,
    freeze_inputs,
    locks_held=False,
    docker=None,
    business_targets=None,
    class_a=None,
):
    """The whole read-only preflight: locks, residuals, authority, then SQL proofs."""
    assert_export_entry_clear(authority_root, locks_held, docker)
    authority = migrate_export_authority(manifest_path, authority_root, docker=docker)
    assert_managed_and_control_disjoint(managed_roles, control_roles)
    reader = ReadOnlyPg(pg)
    grantor = assert_grantor_premise(reader, export_role, control_roles, managed_dbs)
    connect = assert_control_roles_direct_connect(reader, control_roles, managed_dbs, export_role)
    isolation = prove_managed_roles_isolated_from_unrelated(
        reader, managed_dbs, managed_roles, unrelated_db, control_roles=control_roles,
    )
    prepared = assert_no_managed_prepared_xacts(reader, managed_dbs)
    targets = _business_targets(managed_dbs, business_dsn_role, schema, business_targets)
    schema_create = assert_business_dsn_schema_create(reader, targets)
    lock_state = sample_managed_db_preimage(
        reader, managed_dbs, apply_order, managed_roles=managed_roles, maintenance_db=maintenance_db
    )
    for db, entry in lock_state["databases"].items():
        proved = connect["datacl"].get(db)
        if not _acl_same(proved, entry.get("orig_datacl")):
            raise MigrateError(
                "PREIMAGE_DRIFT",
                "sampled datacl for %s does not match the CONNECT proof" % db,
            )
    authority_doc = authority.get("manifest") or {}
    inputs = dict(freeze_inputs or {})
    if inputs.get("project") != authority_doc.get("project"):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze project does not match the inspected authority")
    if inputs.get("deployment_id") != authority_doc.get("deployment_id"):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze deployment_id does not match the inspected authority")
    if int(inputs.get("generation")) != int(authority_doc.get("generation")):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze generation does not match the inspected authority")
    inputs.update({
        "project": authority_doc.get("project"),
        "deployment_id": authority_doc.get("deployment_id"),
        "generation": int(authority_doc.get("generation")),
        "managed_dbs": list(managed_dbs),
        "managed_roles": list(managed_roles),
        "control_roles": list(control_roles),
        "external_pg_lock_state": lock_state,
    })
    freeze_manifest = build_freeze_manifest(**inputs)
    class_a_proof = None
    if class_a is not None:
        class_a_proof = class_a_precheck(freeze_manifest, **dict(class_a))
    statements = [sql for sql, _params in reader.queries]
    try:
        trace = assert_preflight_left_no_trace(authority_root, statements)
    except BaseException:
        _release_class_a_lock(class_a_proof)
        raise
    result = {
        "stage": "migrate-export-preflight",
        "authority": {"op": authority["op"], "state": authority["state"], "allowed": True},
        "grantor": grantor,
        "control_connect": connect,
        "isolation": isolation,
        "prepared_xacts": prepared,
        "schema_create": schema_create,
        "lock_state": lock_state,
        "freeze_manifest": freeze_manifest,
        "trace": trace,
        "writes": len(reader.refused_writes),
    }
    if class_a_proof is not None:
        result["class_a"] = class_a_proof
    return result


def parse_migrate_args(argv):
    """Cumulative migrate parser. Diagnostics never echo argument values.

    Later cards add commands; earlier options stay accepted. Every command has
    its own registered options, a value-taking option never swallows another
    option or `--unencrypted`, and a repeated option is refused.
    """
    options = {
        "command": None, "intent": None, "revoke_receipt": None, "archive": None,
        "from_backup": None, "quiesce_briefly": False, "passphrase_file": None,
        "passphrase_fd": None, "output_dir": None, "dry_run": False, "positional": [],
        "run_id": None, "drill_policy": None, "source_grant_key_sha256": None,
        "abandon": False, "wipe": False, "confirm_wipe": False, "reprepare": False,
        "grant_receipt": None, "map_image": None, "target_server_address": None,
    }
    pending = list(argv)
    if not pending:
        raise MigrateError("MISSING_SUBCOMMAND", "migrate needs a subcommand")
    command = pending.pop(0)
    allowed_commands = (
        "export", "unfreeze", "authorize-cutover", "show-grant-pubkey", "import",
        "prepare-target", "revoke-cutover", "cutover", "drill-cleanup",
    )
    if command not in allowed_commands:
        raise MigrateError("UNKNOWN_MIGRATE_COMMAND", "unknown migrate command")
    options["command"] = command
    flag_keys = {
        "--quiesce-briefly": "quiesce_briefly",
        "--dry-run": "dry_run",
        "--abandon": "abandon",
        "--wipe": "wipe",
        "--confirm-wipe": "confirm_wipe",
        "--reprepare": "reprepare",
    }
    value_keys = {
        "--intent": "intent",
        "--from-backup": "from_backup",
        "--revoke-receipt": "revoke_receipt",
        "--passphrase-file": "passphrase_file",
        "--passphrase-fd": "passphrase_fd",
        "--output-dir": "output_dir",
        "--run-id": "run_id",
        "--drill-policy": "drill_policy",
        "--source-grant-key-sha256": "source_grant_key_sha256",
        "--grant-receipt": "grant_receipt",
        "--map-image": "map_image",
        "--target-server-address": "target_server_address",
    }
    registered = {
        "export": ("--intent", "--from-backup", "--passphrase-file", "--passphrase-fd",
                   "--output-dir", "--quiesce-briefly"),
        "unfreeze": ("--revoke-receipt",),
        "authorize-cutover": ("--grant-receipt", "--dry-run"),
        "show-grant-pubkey": ("--dry-run",),
        "import": ("--intent", "--passphrase-file", "--passphrase-fd", "--run-id",
                   "--drill-policy", "--map-image", "--grant-receipt", "--target-server-address", "--dry-run"),
        "prepare-target": ("--source-grant-key-sha256", "--abandon", "--wipe", "--confirm-wipe",
                           "--reprepare", "--dry-run"),
        "revoke-cutover": ("--abandon", "--wipe", "--confirm-wipe", "--dry-run"),
        "drill-cleanup": ("--run-id", "--drill-policy", "--dry-run"),
        "cutover": ("--dry-run",),
    }[command]
    seen = set()

    def refuse_unencrypted(value):
        if value == "--unencrypted" or str(value).startswith("--unencrypted="):
            raise MigrateError("UNENCRYPTED_REMOVED", "migrate export no longer accepts --unencrypted")

    def take_value(name):
        if name == "--revoke-receipt" and (not pending or pending[0] == "" or str(pending[0]).startswith("-")):
            refuse_unencrypted(pending[0] if pending else "")
            raise MigrateError(REVOKE_RECEIPT_REQUIRED_CODE, "migrate unfreeze --revoke-receipt needs a receipt file")
        if not pending:
            raise MigrateError("MISSING_VALUE", "%s needs a value" % name)
        value = pending.pop(0)
        refuse_unencrypted(value)
        if value == "" or str(value).startswith("-"):
            raise MigrateError("MISSING_VALUE", "%s needs a non-option value" % name)
        return value

    while pending:
        token = str(pending.pop(0))
        refuse_unencrypted(token)
        if not token.startswith("-"):
            if command in ("import", "export") and options["archive"] is None:
                options["archive"] = token
                options["positional"].append(token)
                continue
            if command == "authorize-cutover" and options["grant_receipt"] is None:
                options["grant_receipt"] = token
                options["positional"].append(token)
                continue
            if command in ("drill-cleanup", "cutover"):
                options["positional"].append(token)
                continue
            raise MigrateError("UNRESOLVED_ARGUMENT", "unexpected migrate argument")
        name, has_equals, inline = token.partition("=")
        if name not in registered or (name not in flag_keys and name not in value_keys):
            raise MigrateError("UNKNOWN_ARGUMENT", "the argument is not registered")
        if name in seen:
            raise MigrateError("UNKNOWN_ARGUMENT", "duplicate migrate option")
        if name in flag_keys:
            if has_equals:
                raise MigrateError("UNKNOWN_ARGUMENT", "the flag does not take a value")
            options[flag_keys[name]] = True
            seen.add(name)
            continue
        if has_equals:
            refuse_unencrypted(inline)
            if name == "--revoke-receipt" and (inline == "" or inline.startswith("-")):
                raise MigrateError(
                    REVOKE_RECEIPT_REQUIRED_CODE, "migrate unfreeze --revoke-receipt needs a receipt file",
                )
            if inline == "" or inline.startswith("-"):
                raise MigrateError("MISSING_VALUE", "%s needs a non-option value" % name)
            value = inline
        else:
            value = take_value(name)
        key = value_keys[name]
        if key == "passphrase_fd":
            try:
                value = int(value)
            except (TypeError, ValueError) as exc:
                raise MigrateError("PASSPHRASE_FD_INVALID", "--passphrase-fd needs an integer") from exc
        if key == "grant_receipt" and options["grant_receipt"] is not None:
            raise MigrateError("UNKNOWN_ARGUMENT", "duplicate migrate option")
        options[key] = value
        seen.add(name)
    if command == "export" and options["intent"] not in ("cutover", "drill"):
        raise MigrateError("MIGRATE_EXPORT_INTENT", "migrate export needs --intent=cutover or --intent=drill")
    if command == "export" and options["archive"] is not None and options["intent"] != "cutover":
        raise MigrateError("UNRESOLVED_ARGUMENT", "unexpected migrate argument")
    if command in ("unfreeze", "cutover", "drill-cleanup") and options["intent"] is not None:
        raise MigrateError("UNKNOWN_ARGUMENT", "migrate %s takes no --intent" % command)
    if command == "unfreeze" and options["revoke_receipt"] is None and "--revoke-receipt" in seen:
        raise MigrateError("MISSING_VALUE", "--revoke-receipt needs a receipt path")
    if options["passphrase_file"] and options["passphrase_fd"] is not None:
        raise MigrateError("PASSPHRASE_SOURCE_CONFLICT", "use --passphrase-file or --passphrase-fd, not both")
    if command == "import" and options["intent"] not in ("drill", "cutover"):
        raise MigrateError("MIGRATE_IMPORT_INTENT", "migrate import needs --intent=drill or --intent=cutover")
    if command == "import" and options["intent"] == "drill" and options["target_server_address"]:
        raise MigrateError("UNKNOWN_ARGUMENT", "--target-server-address belongs to --intent=cutover")
    if command == "import" and options["intent"] == "drill" and options["archive"] is None:
        # The closed gate answers first; the missing path is reported once the drill gate is open.
        if migrate_gate_refusal_code("migrate import drill") is None:
            raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE,
                               "migrate import --intent=drill needs an archive path")
    return options


def migrate_cli(argv, *, out=None, err=None, drivers=None, dispatch=None):
    """`deploy-local.sh migrate ...` entry. Returns the process exit code.

    Every subcommand resolves to one gated entry (`migrate_entry_for`). A closed
    entry refuses with its `*_NOT_YET_ENABLED` code before any driver is touched;
    an open entry runs its `DEFAULT_DISPATCH` handler.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        options = parse_migrate_args(argv)
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    if options.get("unencrypted"):
        print(json.dumps(MigrateError("UNENCRYPTED_REMOVED", "migrate export no longer accepts --unencrypted").as_dict()), file=err)
        return 2
    if options["command"] == "export" and (options.get("passphrase_file") or options.get("passphrase_fd") is not None):
        # DL-72: the passphrase source is validated (and read exactly once) before any export work.
        try:
            resolved = resolve_export_passphrase(options)
        except MigrateError as exc:
            print(json.dumps(exc.as_dict()), file=err)
            return 2
        drivers = dict(drivers or {})
        if drivers.get("passphrase") is None:
            drivers["passphrase"] = resolved["passphrase"]
    entry = migrate_entry_for(options)
    code = migrate_gate_refusal_code(entry)
    if code:
        message = "%s is not open in this snapshot" % entry
        if entry == "migrate export" and options.get("intent") == "cutover" and "MIGRATE_CUTOVER_CLI_OPEN" in globals():
            message += "; supply a bundle path for DL-154 cutover export (supersedes MIGRATE_CUTOVER_NOT_YET_ENABLED)"
        print(json.dumps(MigrateError(code, message).as_dict()), file=err)
        return 2
    if entry == "migrate export drill" or (entry == "migrate export" and options.get("intent") == "drill"):
        # DL-114: a drill export needs exactly one consistent source before its handler runs.
        try:
            source = drill_consistency_source(options)
        except MigrateError as exc:
            print(json.dumps(exc.as_dict()), file=err)
            return 2
        options["source"] = source
    handlers = DEFAULT_DISPATCH if dispatch is None else dispatch
    handler = handlers.get(entry)
    if handler is None and entry == "migrate export drill":
        handler = handlers.get("migrate export")
    if handler is None and entry == "migrate show-grant-pubkey":
        handler = show_grant_pubkey_command
    if handler is None:
        print(json.dumps(MigrateError("MIGRATE_ENTRY_UNWIRED", "%s has no handler yet" % entry).as_dict()), file=err)
        return 2
    return handler(options, drivers=drivers, out=out, err=err)




def main(argv=None):
    """Script entry used by the shell adapters and the bundled `run_py` path."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    return migrate_cli(arguments)


# ---------------------------------------------------------------------------
# DL-91: Class A exclusive mount preflight and the platform Class A check.
# ---------------------------------------------------------------------------

ALLOWED_MOUNT_METADATA = (
    "lost+found",
    ".Trashes",
    ".Spotlight-V100",
    ".fseventsd",
    ".DocumentRevisions-V100",
    ".TemporaryItems",
    ".DS_Store",
    ".VolumeIcon.icns",
    ".apdisk",
)
OWNER_MARKER_PREFIX = ".mega2-owner-"
FROZEN_MARKER_PREFIX = ".mega2-frozen-"
FREEZE_DROPIN_NAME = "99-mega2-freeze.conf"
DARWIN_FORBIDDEN_TOOLS = ("findmnt", "systemctl")


def systemd_mount_unit(mount):
    """systemd mount unit for one mount-group path."""
    path = os.path.abspath(str(mount))
    if path == os.sep:
        return "-.mount"
    escaped = []
    for char in path.lstrip(os.sep):
        if char == os.sep:
            escaped.append("-")
        elif char.isascii() and (char.isalnum() or char in "_:" or (char == "." and escaped)):
            escaped.append(char)
        else:
            # systemd escapes the UTF-8 bytes of the path, and a leading dot.
            escaped.extend("\\x%02x" % byte for byte in os.fsencode(char))
    return "".join(escaped) + ".mount"


def mount_group_entries(freeze_manifest):
    """Every bind of the freeze manifest as `(mount_point, src_path)` pairs."""
    entries = []
    for bind in freeze_manifest.get("binds") or ():
        entries.append((str(bind.get("mount")), str(bind.get("src_path"))))
    if not entries:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the freeze manifest names no bind")
    return entries


def mount_allowlist(freeze_manifest, mount):
    """Metadata plus the declared members of this mount group, not bind basenames."""
    allowed = set(ALLOWED_MOUNT_METADATA)
    groups = freeze_manifest.get("mount_groups") or {}
    for name in groups.get(mount, ()):
        allowed.add(str(name))
    return allowed


def _marker_allowed(name, project, freeze_manifest=None, mount=None):
    if str(name).startswith(FROZEN_MARKER_PREFIX):
        return True
    if str(name).startswith(OWNER_MARKER_PREFIX):
        if bool(project) and str(name) == OWNER_MARKER_PREFIX + str(project):
            return True
        return _canonical_owner_marker_allowed(name, freeze_manifest, mount)
    return False


def check_mount_groups_exclusive(freeze_manifest, *, listdir=os.listdir):
    """AC1/AC2: canonical, same-device, distinct, non-nested members of each group."""
    groups = freeze_manifest.get("mount_groups") or {}
    entries = mount_group_entries(freeze_manifest)
    if not groups:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the freeze manifest names no mount group")
    project = str(freeze_manifest.get("project") or "")
    seen = []
    for mount, src in entries:
        members = [str(name) for name in groups.get(mount, ())]
        if mount not in groups:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s is outside every mount group" % src)
        norm_mount = os.path.normpath(mount)
        norm_src = os.path.normpath(src)
        if norm_src == norm_mount:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind source equals the mount point: %s" % src)
        relative = os.path.relpath(norm_src, norm_mount)
        if relative.startswith("..") or os.path.isabs(relative):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s escapes mount group %s" % (src, mount))
        parts = relative.split(os.sep)
        if len(parts) != 1 or parts[0] in ("", "."):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s is nested inside mount group %s" % (src, mount))
        if parts[0] not in members:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "bind %s is not a member of mount group %s" % (src, mount),
            )
        try:
            src_stat = os.lstat(src)
            mount_stat = os.lstat(mount)
        except OSError as exc:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "bind %s cannot be stated: %s" % (src, exc),
            ) from exc
        if stat.S_ISLNK(mount_stat.st_mode) or not stat.S_ISDIR(mount_stat.st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "mount point %s is not a real directory" % mount)
        canon_mount = os.path.realpath(mount)
        canon_src = os.path.realpath(src)
        if canon_src == canon_mount or not canon_src.startswith(canon_mount + os.sep):
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "bind %s does not resolve inside %s" % (src, mount),
            )
        if stat.S_ISLNK(src_stat.st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s is a symlink" % src)
        try:
            followed = os.stat(src)
            mount_followed = os.stat(mount)
        except OSError as exc:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "bind %s cannot be stated: %s" % (src, exc),
            ) from exc
        if not stat.S_ISDIR(followed.st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s is not a directory" % src)
        if followed.st_dev != mount_followed.st_dev:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s is on a different device from %s" % (src, mount))
        if canon_src in seen:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s duplicates another source" % src)
        for previous in seen:
            if canon_src.startswith(previous + os.sep) or previous.startswith(canon_src + os.sep):
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s nests another source" % src)
        seen.append(canon_src)
    observed_all = {}
    for mount in sorted(groups):
        try:
            observed = listdir(mount)
        except OSError as exc:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "mount point %s cannot be listed: %s" % (mount, exc),
            ) from exc
        allowed = mount_allowlist(freeze_manifest, mount)
        for name in sorted(observed):
            if name in allowed or _marker_allowed(name, project, freeze_manifest, mount):
                continue
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "mount %s holds a foreign entry outside the exclusive allowlist: %s" % (mount, name),
            )
        observed_all[mount] = sorted(observed)
    return {"mounts": sorted(groups), "entries": observed_all, "foreign": []}


def _system_layer(layers):
    if layers and len(tuple(layers)) > 1:
        return tuple(layers)[1]
    return probe.PERSISTENT_SYSTEMD_LAYERS[1]


def _owned_freeze_dropin(entry, unit_name, layers):
    unit = str(unit_name)
    if unit.endswith(".mount"):
        unit = unit[: -len(".mount")]
    expected = os.path.normpath(os.path.join(_system_layer(layers), "%s.mount.d" % unit, FREEZE_DROPIN_NAME))
    if os.path.normpath(entry.get("path") or "") != expected:
        return False
    values = entry.get("values") or {}
    if set(entry.get("keys") or []) - {"Options"}:
        return False
    options = values.get("Options")
    if options is None:
        try:
            options = next(
                line.split("=", 1)[1]
                for line in Path(str(entry.get("path"))).read_text(encoding="utf-8").splitlines()
                if line.strip().startswith("Options=")
            )
        except (OSError, StopIteration):
            return False
    tokens = [token.strip() for token in str(options or "").split(",") if token.strip()]
    return "ro" in tokens and "rw" not in tokens


def conflicting_mount_dropins(unit_name, *, branch, layers=None, extra_roots=None, reader=None):
    """AC4: `[Mount]` drop-ins that would defeat the persistent `ro` configuration."""
    try:
        conflicts = probe.scan_dropin_conflicts(
            unit_name,
            layers=layers or probe.PERSISTENT_SYSTEMD_LAYERS,
            extra_roots=extra_roots if extra_roots is not None else probe.RUN_SYSTEMD_LAYERS,
            reader=reader,
        )
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "systemd drop-in scan failed: %s" % exc,
        ) from exc
    blocking = []
    for root in extra_roots if extra_roots is not None else probe.RUN_SYSTEMD_LAYERS:
        for directory in probe.dropin_dir_names(str(unit_name)):
            candidate = os.path.join(str(root), directory)
            if os.path.islink(candidate):
                blocking.append({"path": candidate, "reason": "symlink"})
    for entry in conflicts:
        name = os.path.basename(entry["path"])
        if entry["reason"] == "symlink" or entry["reason"] == "not_directory":
            blocking.append(entry)
        elif branch == "fstab":
            blocking.append(entry)
        elif name == FREEZE_DROPIN_NAME:
            if not _owned_freeze_dropin(entry, unit_name, layers):
                blocking.append(entry)
        elif name > FREEZE_DROPIN_NAME:
            blocking.append(entry)
    return blocking


def linux_fstab_precheck(fstab_path="/etc/fstab", *, lstat=os.lstat, unit_name=None, branch="fstab",
                         layers=None, extra_roots=None, reader=None):
    """AC3/AC4: no symlinked `/etc/fstab` and no conflicting `D(unit)` `[Mount]` drop-in."""
    try:
        info = lstat(fstab_path)
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s cannot be stated: %s" % (fstab_path, exc)) from exc
    if info is not None and stat.S_ISLNK(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is a symlink" % fstab_path)
    if info is not None and not stat.S_ISREG(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not a regular file" % fstab_path)
    conflicts = []
    if unit_name:
        conflicts = conflicting_mount_dropins(
            unit_name, branch=branch, layers=layers, extra_roots=extra_roots, reader=reader,
        )
    if conflicts:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "conflicting [Mount] drop-in %s" % conflicts[0]["path"],
        )
    return {"fstab": fstab_path, "unit": unit_name, "branch": branch, "conflicts": []}


def run_darwin_tool(host, argv):
    """AC5: the Darwin path uses `diskutil`, `/sbin/mount`, `lsof`, `ps` only."""
    name = os.path.basename(str(argv[0]))
    if name in DARWIN_FORBIDDEN_TOOLS:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the Darwin precheck must never call %s" % name)
    try:
        return host.run(argv)
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "platform tool failed: %s" % exc) from exc


def darwin_class_a_precheck(freeze_manifest, *, host, fstab_path="/private/etc/fstab"):
    """AC5: Darwin Class A probing without a single `findmnt` or `systemctl` call."""
    mounts = sorted((freeze_manifest.get("mount_groups") or {}).keys())
    if not mounts:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the freeze manifest names no mount group")
    proof = {}
    for mount in mounts:
        rc, _out, err = run_darwin_tool(host, ["/usr/sbin/diskutil", "info", "-plist", mount])
        if rc != 0:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "diskutil info failed for %s: %s" % (mount, str(err).strip()))
        proof[mount] = {"diskutil": True}
    rc, _out, err = run_darwin_tool(host, ["/sbin/mount"])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the mount table cannot be read: %s" % str(err).strip())
    try:
        if fstab_path and stat.S_ISLNK(os.lstat(fstab_path).st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is a symlink" % fstab_path)
    except FileNotFoundError:
        pass
    except MigrateError:
        raise
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s cannot be stated: %s" % (fstab_path, exc)) from exc
    return {"mounts": mounts, "proof": proof, "fstab": fstab_path}


def class_a_precheck(freeze_manifest, *, system, host=None, fstab_path=None, etc_path=None, unit_name=None,
                     branch="fstab", lstat=os.lstat, listdir=os.listdir, layers=None, extra_roots=None,
                     reader=None, held_lock=None):
    """AC6: the whole Class A preflight; every refusal carries `STORAGE_FENCE_UNPROVABLE`.

    `held_lock` is the Darwin fstab handle of an earlier Class A pass. It is
    revalidated and reused, because a second `flock` on the same file from
    another descriptor would conflict with it; the caller stays its owner.
    """
    try:
        exclusive = check_mount_groups_exclusive(freeze_manifest, listdir=listdir)
        if system == "Linux":
            groups = freeze_manifest.get("mount_groups") or {}
            units = [systemd_mount_unit(mount) for mount in sorted(groups)]
            if unit_name and unit_name not in units:
                units.append(unit_name)
            if not units:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Linux Class A has no mount unit to scan")
            proofs = []
            for unit in units:
                proofs.append(linux_fstab_precheck(
                    fstab_path or "/etc/fstab", lstat=lstat, unit_name=unit, branch=branch,
                    layers=layers, extra_roots=extra_roots, reader=reader,
                ))
            platform_proof = {"system": "Linux", "units": [item["unit"] for item in proofs], "checks": proofs}
        elif system == "Darwin":
            resolved_fstab = fstab_path or DARWIN_FSTAB_PATH
            resolved_etc = (
                etc_path
                if etc_path is not None
                else (os.path.dirname(str(resolved_fstab)) or "/" if fstab_path is not None else DARWIN_ETC)
            )
            base_proof = darwin_class_a_precheck(
                freeze_manifest, host=host, fstab_path=resolved_fstab,
            )
            groups = list((freeze_manifest.get("mount_groups") or {}).keys())
            fstab_proof = darwin_fstab_precheck(
                host,
                fstab_path=resolved_fstab,
                etc_path=resolved_etc,
                mounts=groups,
                held_lock=held_lock,
            )
            platform_proof = {
                "mounts": base_proof["mounts"],
                "proof": base_proof["proof"],
                "fstab": base_proof["fstab"],
                "darwin": {key: value for key, value in fstab_proof.items() if key != "lock"},
                "lock": fstab_proof.get("lock"),
            }
        else:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "unsupported host platform %r" % system)
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Class A precheck failed: %s" % exc) from exc
    return {"stage": "class-a-precheck", "exclusive": exclusive, "platform": platform_proof}


# ---------------------------------------------------------------------------
# DL-109: Darwin fstab / vifs / volume precheck and managed prepared xacts.
# ---------------------------------------------------------------------------

DARWIN_ETC = "/private/etc"
DARWIN_FSTAB_PATH = "/private/etc/fstab"
_UUID_RE = re.compile(
    r"^[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}$"
)


def fd_sha256(fd):
    """SHA-256 of a held file descriptor, leaving the offset at zero."""
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        block = os.read(fd, 65536)
        if not block:
            break
        digest.update(block)
    os.lseek(fd, 0, os.SEEK_SET)
    return digest.hexdigest()


def _normalized_uuid(value):
    text = str(value or "").strip()
    if not _UUID_RE.match(text):
        return None
    return text.lower()


def darwin_etc_volume_precheck(host, *, etc_path=DARWIN_ETC, mounts=(), root_path="/"):
    """`/private/etc` is a real directory; each freeze mount is an independent volume."""
    try:
        info = os.lstat(etc_path)
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot stat %s: %s" % (etc_path, exc)) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not a real directory" % etc_path)
    mount_list = [str(mount) for mount in mounts]
    if not mount_list:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Darwin volume proof needs the freeze mount points")
    try:
        root_volume = probe.diskutil_info(host, root_path)
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "root volume proof failed: %s" % exc) from exc
    if not isinstance(root_volume, dict):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "root diskutil proof is not a dictionary")
    root_uuid = _normalized_uuid(root_volume.get("VolumeUUID"))
    if root_uuid is None:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "root volume has no VolumeUUID")
    proofs = []
    for mount in mount_list:
        try:
            volume = probe.diskutil_info(host, mount)
        except MigrateError:
            raise
        except Exception as exc:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "diskutil info failed for %s: %s" % (mount, exc)) from exc
        if not isinstance(volume, dict):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "diskutil proof for %s is not a dictionary" % mount)
        uuid = _normalized_uuid(volume.get("VolumeUUID"))
        mount_point = str(volume.get("MountPoint") or "").strip()
        if uuid is None or not mount_point:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "volume proof for %s lacks a UUID or mount point" % mount,
            )
        if mount_point in probe.DARWIN_RESTRICTED_VOLUMES or uuid == root_uuid:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "%s sits on restricted or root volume %s" % (mount, mount_point),
            )
        proofs.append({"mount": mount, "volume_uuid": uuid, "mount_point": mount_point, "root_uuid": root_uuid})
    return {
        "etc": etc_path,
        "volume_uuid": proofs[0]["volume_uuid"],
        "mount_point": proofs[0]["mount_point"],
        "root_uuid": root_uuid,
        "mounts": proofs,
    }


def darwin_vifs_precheck(host):
    """A running vifs refuses with `FSTAB_LOCK_BUSY`; a failed probe is unprovable."""
    try:
        running = probe.vifs_running(host)
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "vifs probe failed: %s" % exc) from exc
    if running:
        raise MigrateError("FSTAB_LOCK_BUSY", "vifs is running; the Darwin mount table is busy")
    return {"vifs": False}


def probe_fstab_existence(path=DARWIN_FSTAB_PATH, *, lstat=os.lstat):
    """`lstat` only. Abnormal types refuse and absence does not create the file."""
    try:
        info = lstat(path)
    except FileNotFoundError:
        return {"existed": False, "type": "absent"}
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot lstat %s: %s" % (path, exc)) from exc
    if stat.S_ISLNK(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is a symlink" % path)
    if not stat.S_ISREG(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not a regular file" % path)
    return {
        "existed": True, "type": "regular", "dev": info.st_dev, "ino": info.st_ino,
        "mode": info.st_mode, "size": info.st_size,
    }


def _close_quietly(handle):
    """Close a raw descriptor (DL-109 lock fds) or a file-like handle, ignoring errors."""
    if handle is None:
        return
    if isinstance(handle, int) and not isinstance(handle, bool):
        try:
            os.close(handle)
        except OSError:
            pass
        return
    close = getattr(handle, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def acquire_darwin_fstab_lock(path=DARWIN_FSTAB_PATH, *, lstat=os.lstat, open_fn=os.open, fstat=os.fstat,
                              flock=fcntl.flock):
    """Hold an existing regular fstab with `O_NOFOLLOW` and a non-blocking flock."""
    existence = probe_fstab_existence(path, lstat=lstat)
    if not existence["existed"]:
        return {"existed": False, "path": path, "fd": None}
    original = (existence["dev"], existence["ino"])
    fd = None
    try:
        fd = open_fn(path, os.O_RDWR | os.O_NOFOLLOW)
        try:
            flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise MigrateError("FSTAB_LOCK_BUSY", "%s is held by another writer: %s" % (path, exc)) from exc
        held = fstat(fd)
        current = lstat(path)
        if not stat.S_ISREG(held.st_mode) or not stat.S_ISREG(current.st_mode) or stat.S_ISLNK(current.st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not the regular file that was observed" % path)
        observed = (held.st_dev, held.st_ino)
        if observed != original or observed != (current.st_dev, current.st_ino):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s changed while the lock was taken" % path)
        digest = fd_sha256(fd)
    except MigrateError:
        _close_quietly(fd)
        raise
    except OSError as exc:
        _close_quietly(fd)
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot lock %s: %s" % (path, exc)) from exc
    return {
        "existed": True, "path": path, "fd": fd, "dev": held.st_dev, "ino": held.st_ino, "sha256": digest,
    }


def verify_darwin_fstab_lock(handle, *, path=None, lstat=os.lstat, fstat=os.fstat):
    """The held descriptor still names the original regular file and bytes."""
    path = path or handle.get("path")
    fd = handle.get("fd")
    if not handle.get("existed"):
        try:
            lstat(path)
        except FileNotFoundError:
            return {"consistent": True, "existed": False}
        except OSError as exc:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot lstat %s: %s" % (path, exc)) from exc
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s appeared after the preflight" % path)
    if fd is None:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the lock for %s was lost" % path)
    try:
        held = fstat(fd)
        now = lstat(path)
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot recheck %s: %s" % (path, exc)) from exc
    identity = (held.st_dev, held.st_ino)
    if not stat.S_ISREG(held.st_mode) or identity != (now.st_dev, now.st_ino) or identity != (handle["dev"], handle["ino"]):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s was replaced while the lock was held" % path)
    try:
        digest = fd_sha256(fd)
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot reread %s: %s" % (path, exc)) from exc
    if digest != handle["sha256"]:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s content changed while the lock was held" % path)
    return {"consistent": True, "existed": True, "sha256": digest}


def release_darwin_fstab_lock(handle):
    """Drop the held flock and close the descriptor."""
    fd = handle.get("fd")
    if fd is not None:
        os.close(fd)
        handle["fd"] = None
    return {"released": True, "path": handle.get("path")}


def darwin_fstab_precheck(host, *, fstab_path=DARWIN_FSTAB_PATH, etc_path=DARWIN_ETC, mounts=(),
                          lstat=os.lstat, open_fn=os.open, fstat=os.fstat, flock=fcntl.flock, held_lock=None):
    """Volume, vifs, existence and the held lock. A lock taken here is released on refusal."""
    volume = darwin_etc_volume_precheck(host, etc_path=etc_path, mounts=mounts)
    busy = darwin_vifs_precheck(host)
    existence = probe_fstab_existence(fstab_path, lstat=lstat)
    if held_lock is not None:
        if str(held_lock.get("path")) != str(fstab_path):
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "the held fstab lock names %s, not %s" % (held_lock.get("path"), fstab_path),
            )
        verify_darwin_fstab_lock(held_lock, path=fstab_path, lstat=lstat, fstat=fstat)
        return {"volume": volume, "vifs": busy["vifs"], "existence": existence, "lock": held_lock}
    handle = acquire_darwin_fstab_lock(fstab_path, lstat=lstat, open_fn=open_fn, fstat=fstat, flock=flock)
    try:
        if handle.get("existed"):
            verify_darwin_fstab_lock(handle, path=fstab_path, lstat=lstat, fstat=fstat)
    except Exception:
        release_darwin_fstab_lock(handle)
        raise
    return {"volume": volume, "vifs": busy["vifs"], "existence": existence, "lock": handle}


def assert_no_managed_prepared_xacts(pg, managed_dbs, *, phase="migrate-preflight"):
    """One real `count(*)` for `$managed_dbs` only. Missing evidence is not zero."""
    try:
        rows = pg.query(br.PREPARED_XACTS_SQL, (list(managed_dbs),))
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError(
            "BACKUP_CONSISTENCY_UNPROVABLE", "prepared-transaction read-back failed: %s" % exc,
        ) from exc
    if len(rows) != 1 or rows[0].get("pending") is None:
        raise MigrateError(
            "BACKUP_CONSISTENCY_UNPROVABLE", "prepared-transaction count returned no single row",
        )
    pending = rows[0].get("pending")
    if type(pending) is not int:
        raise MigrateError(
            "BACKUP_CONSISTENCY_UNPROVABLE", "prepared-transaction count is not an integer",
        )
    if pending < 0:
        raise MigrateError("BACKUP_CONSISTENCY_UNPROVABLE", "prepared-transaction count is negative")
    if pending:
        raise MigrateError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "phase=%s still holds %d prepared transaction(s)" % (phase, pending),
        )
    return {"phase": phase, "pending": 0, "managed_dbs": [str(db) for db in managed_dbs]}


# ---------------------------------------------------------------------------
# DL-68: Phase 1 freeze records, rollback pins, CID barrier and renames.
# ---------------------------------------------------------------------------

FREEZE_ROLLBACK_TAG_TEMPLATE = "mega2-rollback/%s/%s:%s"
REVOKE_CONNECT_TEMPLATE = "REVOKE CONNECT ON DATABASE %s FROM PUBLIC, %s"
LOCKED_CONNECT_SQL = (
    "SELECT r.rolname AS role, has_database_privilege(r.rolname, %s, 'CONNECT') AS ok "
    "FROM pg_roles r WHERE r.rolname = ANY(%s)"
)
FREEZE_RESUME_STAGES = ("anchor-pending",)


class DockerCallAdapter:
    """Normalize list-form and DockerClient `*args` calls to separate strings."""

    def __init__(self, docker):
        self.docker = docker

    def run(self, *args):
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            args = tuple(args[0])
        return self.docker.run(*[str(part) for part in args])

    def orphan_freeze_tags(self):
        reader = getattr(self.docker, "orphan_freeze_tags", None)
        if reader is None:
            raise MigrateError(
                "MIGRATE_RESIDUAL_READER_REQUIRED",
                "migrate export requires a Docker reader for orphan freeze tags",
            )
        return reader()

    def __getattr__(self, name):
        return getattr(self.docker, name)


def sql_identifier(name):
    text = str(name)
    if not re.fullmatch(r"[a-z0-9_]+", text or ""):
        raise MigrateError("UNSAFE_IDENTIFIER", "refusing to quote identifier %r" % name)
    return text


def freeze_rollback_tag(tx_id, service, project="mega2"):
    """Project-scoped rollback tag. The shared `:latest` tag is never used."""
    tag = FREEZE_ROLLBACK_TAG_TEMPLATE % (project, tx_id, service)
    if ":latest" in tag or not tag.startswith("mega2-rollback/"):
        raise MigrateError("SHARED_LATEST_MUTATION", "rollback tag %s is not a project rollback tag" % tag)
    return tag


def _image_repo_digests(docker, image_id):
    if docker is None or not image_id:
        raise MigrateError("ROLLBACK_IMAGE_MISSING", "image inspect needs an image id")
    rc, out, err = docker.run("image", "inspect", image_id)
    if rc != 0:
        raise MigrateError("ROLLBACK_IMAGE_MISSING", "image inspect failed for %s: %s" % (image_id, str(err).strip()))
    try:
        payload = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise MigrateError("ROLLBACK_IMAGE_MISSING", "image inspect for %s was not JSON" % image_id) from exc
    document = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(document, dict):
        raise MigrateError("ROLLBACK_IMAGE_MISSING", "image inspect for %s returned no object" % image_id)
    digests = [str(item) for item in (document.get("RepoDigests") or ()) if item]
    if not digests:
        raise MigrateError(
            "ROLLBACK_IMAGE_MISSING",
            "image %s has no RepoDigests; a locally built image without a digest cannot be pinned" % image_id,
        )
    return digests


def freeze_service_tuple(raw, *, rollback_tag, rendered_compose_sha256, service=None, existed=True, docker=None):
    """The standard 11-field service snapshot, pinned to the image id.

    The canonical fields come from `br.service_snapshot`; a container inspect
    carries no RepoDigests, so the image's digests are looked up first.
    """
    policy = (raw.get("HostConfig") or {}).get("RestartPolicy") or {}
    image_id = str(raw.get("Image") or "")
    if existed and (not image_id or image_id.endswith(":latest")):
        raise MigrateError("SHARED_LATEST_MUTATION", "freeze snapshot for %s has no immutable image id" % service)
    digest = str(rendered_compose_sha256 or "")
    if existed and len(digest) != 64:
        raise MigrateError("FREEZE_SERVICE_INCOMPLETE", "service %s lacks rendered_compose_sha256" % service)
    digests = _image_repo_digests(docker, image_id) if existed else []
    snapshot = br.service_snapshot(raw, {"repo_digests": list(digests)})
    entry = {
        "service": service or snapshot["service"],
        "existed": bool(existed),
        "cid": str(raw.get("Id") or snapshot.get("cid") or ""),
        "image_ref": snapshot["image_ref"],
        "image_id": image_id or str(snapshot.get("image_id") or ""),
        "repo_digests": list(digests),
        "rollback_tag": rollback_tag,
        "rendered_compose_sha256": digest,
        "was_running": bool(snapshot["was_running"]),
        "restart_policy": snapshot["restart_policy"],
        "max_retry_count": int(policy.get("MaximumRetryCount") or 0),
    }
    if existed and not entry["cid"]:
        raise MigrateError("FREEZE_SERVICE_INCOMPLETE", "service %s has no container id" % entry["service"])
    missing = [field for field in FREEZE_SERVICE_FIELDS if field not in entry]
    if missing:
        raise MigrateError("FREEZE_SERVICE_INCOMPLETE", "service tuple lacks %s" % ",".join(missing))
    return entry


def absent_service_tuple(service):
    return {
        "service": service,
        "existed": False,
        "cid": "",
        "image_ref": "",
        "image_id": "",
        "repo_digests": [],
        "rollback_tag": "",
        "rendered_compose_sha256": "",
        "was_running": False,
        "restart_policy": "",
        "max_retry_count": 0,
    }


def validate_pre_freeze_state(document):
    if document.get("schema") != FREEZE_STATE_SCHEMA:
        raise MigrateError("FREEZE_STATE_SCHEMA", "unexpected pre_freeze_state schema")
    services = document.get("services") or {}
    if not services:
        raise MigrateError("FREEZE_STATE_EMPTY", "pre_freeze_state carries no service tuple")
    for name, entry in services.items():
        missing = [field for field in FREEZE_SERVICE_FIELDS if field not in entry]
        if missing:
            raise MigrateError("FREEZE_SERVICE_INCOMPLETE", "service %s lacks %s" % (name, ",".join(missing)))
    lock_state = document.get("external_pg_lock_state")
    if not isinstance(lock_state, dict):
        raise MigrateError("FREEZE_STATE_PG_LOCK", "pre_freeze_state lacks the external_pg_lock_state preimage")
    if lock_state.get("no_external_pg") is True:
        if lock_state.get("apply_order"):
            raise MigrateError("FREEZE_STATE_PG_LOCK", "no_external_pg state still names managed databases")
        return document
    if not lock_state.get("apply_order"):
        raise MigrateError("FREEZE_STATE_PG_LOCK", "pre_freeze_state lacks the external_pg_lock_state preimage")
    for key in ("orig_managed_db_acl", "orig_managed_db_settings"):
        for db in lock_state.get("apply_order") or ():
            entry = (lock_state.get("databases") or {}).get(db) or {}
            if key not in entry:
                raise MigrateError("FREEZE_STATE_PG_LOCK", "database %s lacks %s" % (db, key))
    return document


def build_pre_freeze_state(*, tx_id, project, freeze_seq, services, freeze_manifest, fstab=None,
                           systemd=None, lvm=None, created_at=None):
    document = {
        "schema": FREEZE_STATE_SCHEMA,
        "tx_id": tx_id,
        "project": project,
        "created_at": created_at or br.utc_now(),
        "stage": "prepared",
        "lock_phase": "unmodified",
        "freeze_seq": int(freeze_seq),
        "services": {name: dict(entry) for name, entry in services.items()},
        "absent_services": sorted(name for name, entry in services.items() if not entry.get("existed")),
        "external_pg_lock_state": freeze_manifest["external_pg"]["lock_state"],
        "mount_groups": dict(freeze_manifest.get("mount_groups") or {}),
        "binds": [dict(item) for item in (freeze_manifest.get("binds") or ())],
        "ports": dict(freeze_manifest.get("ports") or {}),
        "fstab": dict(fstab or {}),
        "systemd": dict(systemd or {}),
        "lvm": dict(lvm or {}),
        "freeze_manifest_sha256": hashlib.sha256(
            json.dumps(freeze_manifest, sort_keys=True).encode("utf-8")
        ).hexdigest(),
        "frozen": False,
    }
    validate_pre_freeze_state(document)
    return document


def write_pre_freeze_state(authority_root, document):
    validate_pre_freeze_state(document)
    path = freeze_state_path(authority_root)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    br.write_private_file(path, payload, mode=0o600)
    return path


def read_pre_freeze_state(authority_root):
    path = freeze_state_path(authority_root)
    if path.is_symlink() or not path.is_file():
        raise MigrateError("FREEZE_STATE_MISSING", "no %s under the authority root" % FREEZE_STATE_NAME)
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MigrateError("FREEZE_STATE_MISSING", "%s is not a regular file" % FREEZE_STATE_NAME)
        if info.st_size > 8 * 1024 * 1024:
            raise MigrateError("FREEZE_STATE_SCHEMA", "%s exceeds the read bound" % FREEZE_STATE_NAME)
        chunks = []
        total = 0
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            total += len(block)
            if total > 8 * 1024 * 1024:
                raise MigrateError("FREEZE_STATE_SCHEMA", "%s exceeds the read bound" % FREEZE_STATE_NAME)
            chunks.append(block)
    finally:
        os.close(fd)
    try:
        document = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        # DL-51: unparseable bytes are a corrupt freeze state; structural
        # problems stay FREEZE_STATE_SCHEMA from validate_pre_freeze_state.
        raise MigrateError("FREEZE_STATE_CORRUPT", "%s is unreadable: %s" % (FREEZE_STATE_NAME, exc)) from exc
    return validate_pre_freeze_state(document)


def tag_freeze_rollback_images(docker, services, tx_id):
    tags = {}
    for name in sorted(services):
        snapshot = services[name]
        if not snapshot.get("existed"):
            continue
        tag = snapshot.get("rollback_tag") or ""
        if not tag or ":latest" in tag or tag == snapshot.get("image_ref"):
            raise MigrateError("SHARED_LATEST_MUTATION", "service %s has no rollback tag to pin" % name)
        rc, _out, err = docker.run("tag", snapshot["image_id"], tag)
        if rc != 0:
            raise MigrateError("ROLLBACK_TAG_FAILED", "docker tag failed for %s: %s" % (name, str(err).strip()))
        tags[name] = tag
    return tags


def render_freeze_rollback_compose(tx_id, services):
    lines = [
        "# rollback-compose-%s.yml" % tx_id,
        "# fixed before the stop window; every image is a rollback tag, never the shared floating tag",
        "services:",
    ]
    for name in sorted(services):
        snapshot = services[name]
        if not snapshot.get("existed"):
            continue
        tag = snapshot.get("rollback_tag") or ""
        if not tag or ":latest" in tag:
            raise MigrateError("SHARED_LATEST_MUTATION", "service %s has no rollback tag to pin" % name)
        lines.append("  %s:" % name)
        lines.append("    image: %s" % tag)
        lines.append("    pull_policy: never")
    return "\n".join(lines) + "\n"


def write_freeze_rollback_compose(authority_root, services, tx_id):
    text = render_freeze_rollback_compose(tx_id, services)
    path = br.rollback_compose_path(authority_root, tx_id)
    br.write_private_file(path, text, mode=0o600)
    return path


def _connect_rows(pg, db, roles):
    rows = pg.query(LOCKED_CONNECT_SQL, (db, list(roles)))
    found = {}
    for row in rows:
        role = row.get("role")
        if role not in roles or not isinstance(row.get("ok"), bool):
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "CONNECT read-back for %s is missing or not boolean" % db,
            )
        found[role] = row["ok"]
    return found


def lock_managed_pg_for_freeze(pg, state, managed_roles, control_roles=()):
    """REVOKE CONNECT, then require every managed role false and every control role true."""
    roles = [str(role) for role in managed_roles]
    controls = [str(role) for role in control_roles]
    if not roles or not state.get("apply_order"):
        if state.get("no_external_pg") is True:
            state["lock_phase"] = "no-external-pg"
            state["revoked"] = False
            state["statements"] = []
            return state
        raise MigrateError("FREEZE_STATE_PG_LOCK", "freeze has no managed role or database to lock")
    role_sql = ", ".join(sql_identifier(role) for role in roles)
    state["lock_phase"] = "revoking"
    statements = []
    for db in state.get("apply_order") or ():
        sql = REVOKE_CONNECT_TEMPLATE % (sql_identifier(db), role_sql)
        pg.execute(sql, ())
        statements.append(sql)
    state["statements"] = statements
    verify_managed_pg_locked(pg, state, roles, controls)
    state["lock_phase"] = "revoked"
    state["revoked"] = True
    state["roles"] = roles
    state["control_roles"] = controls
    return state


def verify_managed_pg_locked(pg, state, managed_roles, control_roles=()):
    """Read back a REVOKE CONNECT: every managed role is out, every control role is in."""
    roles = [str(role) for role in managed_roles]
    controls = [str(role) for role in control_roles]
    for db in state.get("apply_order") or ():
        found = _connect_rows(pg, db, roles)
        for role, allowed in found.items():
            if allowed:
                raise MigrateError(
                    "EXTERNAL_PG_CONNECT_STILL_OPEN",
                    "role %s can still connect to %s after REVOKE CONNECT" % (role, db),
                )
        if set(found) != set(roles):
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "CONNECT read-back for %s does not cover %s" % (db, ",".join(roles)),
            )
        if controls:
            kept = _connect_rows(pg, db, controls)
            if set(kept) != set(controls):
                raise MigrateError(
                    "BACKUP_CONSISTENCY_UNPROVABLE",
                    "control CONNECT read-back for %s is incomplete" % db,
                )
            for role, allowed in kept.items():
                if not allowed:
                    raise MigrateError(
                        "EXTERNAL_PG_CONTROL_CONNECT_MISSING",
                        "control role %s lost CONNECT on %s" % (role, db),
                    )
    return True


def quarantine_path_for(mount, src, tx_id):
    return str(Path(str(mount)) / (".mega2-frozen-%s-%s" % (tx_id, Path(str(src)).name)))


def capture_tree_modes(root):
    """Record every POSIX mode below `root` before any chmod or rename.

    A symlink is never recorded: `chmod` follows it, so a recorded link mode
    would be written onto the link target instead of the link itself.
    """
    root = Path(str(root))
    modes = {}
    for rel in _tree_relative_paths(root):
        path = root if rel == "." else root / rel
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            continue
        modes[rel] = stat.S_IMODE(info.st_mode)
    return modes


def _rename_noreplace(src, target):
    """Atomically rename without replacing an existing target, or fail closed."""
    system = platform.system()
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if system == "Darwin":
            result = libc.renamex_np(os.fsencode(src), os.fsencode(target), 0x4)
        elif system == "Linux":
            number = 316 if platform.machine() in ("x86_64", "amd64") else 276
            result = libc.syscall(number, -100, os.fsencode(src), -100, os.fsencode(target), 1)
        else:
            raise MigrateError("FREEZE_RENAME_ATOMIC_UNSUPPORTED", "no atomic no-replace rename on this host")
    except AttributeError as exc:
        raise MigrateError("FREEZE_RENAME_ATOMIC_UNSUPPORTED", "atomic no-replace rename is unavailable") from exc
    if result != 0:
        error = ctypes.get_errno()
        if error in (17, 66):
            raise MigrateError("FREEZE_RENAME_COLLISION", "frozen path already exists: %s" % target)
        raise MigrateError("FREEZE_RENAME_FAILED", "cannot rename %s: %s" % (src, os.strerror(error)))


def _sync_parent(path):
    fd = os.open(str(Path(path).parent), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def assert_mount_group_coverage(freeze_manifest):
    """Every declared group member has exactly one bind, and every group is covered."""
    groups = freeze_manifest.get("mount_groups") or {}
    if not groups:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the freeze manifest names no mount group")
    covered = {str(mount): [] for mount in groups}
    seen = set()
    for bind in freeze_manifest.get("binds") or ():
        mount = str(bind.get("mount"))
        src = str(bind.get("src_path"))
        name = Path(src).name
        if mount not in covered:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "bind %s is outside every mount group" % src)
        key = (mount, name)
        if key in seen:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "mount group %s repeats member %s" % (mount, name))
        seen.add(key)
        covered[mount].append(name)
    for mount, members in groups.items():
        declared = [str(name) for name in members]
        if len(declared) != len(set(declared)):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "mount group %s repeats a member" % mount)
        if sorted(declared) != sorted(covered.get(str(mount), ())):
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "mount group %s is not covered by exactly its declared members" % mount,
            )
    return covered


def plan_phase1_renames(freeze_manifest, tx_id):
    assert_mount_group_coverage(freeze_manifest)
    groups = freeze_manifest.get("mount_groups") or {}
    entries = mount_group_entries(freeze_manifest)
    planned = []
    seen = set()
    for mount in sorted(groups):
        for entry_mount, src in entries:
            if entry_mount != mount:
                continue
            target = quarantine_path_for(mount, src, tx_id)
            if target in seen:
                raise MigrateError("FREEZE_RENAME_COLLISION", "frozen path already exists: %s" % target)
            if os.path.lexists(target):
                raise MigrateError("FREEZE_RENAME_COLLISION", "frozen path already exists: %s" % target)
            if not os.path.lexists(src):
                raise MigrateError("FREEZE_RENAME_SOURCE_MISSING", "source path is missing: %s" % src)
            seen.add(target)
            info = os.lstat(src)
            planned.append({
                "mount": mount, "src": src, "frozen": target, "dev": info.st_dev, "ino": info.st_ino,
                "owner_markers": owner_marker_names(src), "sibling_markers": sibling_owner_markers(src),
            })
    if not planned:
        raise MigrateError("FREEZE_RENAME_FAILED", "phase 1 has no bind to rename")
    return planned


def sibling_owner_markers(src):
    """The canonical `.mega2-owner-<role>-<digest>.json` files that sit beside one bind."""
    cg = _compose_gen()
    names = []
    for role in BIND_ROLES:
        try:
            marker = Path(str(cg.owner_marker_path(str(src), role)))
        except Exception:
            # A bind the marker producer would refuse has no canonical marker.
            continue
        if os.path.lexists(str(marker)):
            names.append(marker.name)
    return sorted(set(names))


def freeze_phase1_renames(freeze_manifest, tx_id, *, planned=None, progress=None):
    """Rename every planned bind. `progress` persists each completed rename before the next one."""
    planned = list(planned or plan_phase1_renames(freeze_manifest, tx_id))
    for item in planned:
        if os.path.lexists(item["frozen"]):
            raise MigrateError("FREEZE_RENAME_COLLISION", "frozen path already exists: %s" % item["frozen"])
    renamed = []
    for item in planned:
        src = item["src"]
        target = item["frozen"]
        if os.path.lexists(target):
            raise MigrateError("FREEZE_RENAME_COLLISION", "frozen path already exists: %s" % target)
        if not os.path.lexists(src):
            raise MigrateError("FREEZE_RENAME_SOURCE_MISSING", "source path is missing: %s" % src)
        _rename_noreplace(src, target)
        _sync_parent(src)
        _sync_parent(target)
        if os.path.lexists(src) or not os.path.isdir(target):
            raise MigrateError("FREEZE_RENAME_FAILED", "rename of %s did not land on %s" % (src, target))
        renamed.append({
            "mount": item["mount"], "src": src, "frozen": target,
            "owner_markers": owner_marker_names(target),
            "sibling_markers": list(item.get("sibling_markers") or ()),
        })
        if progress is not None:
            progress(list(renamed))
    return {"tx_id": tx_id, "renamed": renamed, "groups": sorted((freeze_manifest.get("mount_groups") or {}))}


def _freeze_scope_ok(freeze_manifest, managed_roles, control_roles):
    """Reject narrowed PG scope before any authority or SQL mutation."""
    ext = freeze_manifest.get("external_pg") or {}
    lock = ext.get("lock_state") or {}
    no_pg = lock.get("no_external_pg") is True
    dbs = list(ext.get("managed_dbs") or ())
    roles = list(ext.get("managed_roles") or ())
    controls = list(ext.get("control_roles") or ())
    order = list(lock.get("apply_order") or ())
    if no_pg:
        if dbs or roles or order or managed_roles:
            raise MigrateError("FREEZE_STATE_PG_LOCK", "no_external_pg contradicts managed database or role scope")
        return
    if set(dbs) != set(order):
        raise MigrateError("FREEZE_STATE_PG_LOCK", "apply_order does not cover every managed database")
    if not roles or list(managed_roles or ()) != roles:
        raise MigrateError("FREEZE_STATE_PG_LOCK", "managed role scope does not match the freeze manifest")
    if list(control_roles or ()) != controls:
        raise MigrateError("FREEZE_STATE_PG_LOCK", "control role scope does not match the freeze manifest")
    records = lock.get("databases") or {}
    for db in order:
        entry = records.get(db)
        if not isinstance(entry, dict):
            raise MigrateError("FREEZE_STATE_PG_LOCK", "database %s lacks its preimage" % db)
        missing = [field for field in _PREIMAGE_FIELDS if field not in entry]
        if missing:
            raise MigrateError("FREEZE_MANIFEST_INCOMPLETE", "database %s lacks %s" % (db, ",".join(missing)))


def _bind_freeze_preflight(freeze_manifest, authority_doc, freeze_seq):
    validate_freeze_manifest(freeze_manifest)
    if "generation" not in freeze_manifest:
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze_manifest is missing generation")
    if authority_doc is None:
        return
    if freeze_manifest.get("project") != authority_doc.get("project"):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze project does not match the inspected authority")
    if freeze_manifest.get("deployment_id") != authority_doc.get("deployment_id"):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze deployment_id does not match the inspected authority")
    if int(freeze_manifest.get("generation")) != int(authority_doc.get("generation")):
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze generation does not match the inspected authority")
    if int(freeze_seq) < 0:
        raise MigrateError("FREEZE_MANIFEST_IDENTITY", "freeze sequence is not a non-negative integer")


def _inspect_live_container(docker, name):
    rc, out, err = docker.run("inspect", name)
    if rc != 0:
        return None
    try:
        payload = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise MigrateError("FREEZE_INVENTORY_MISMATCH", "container inspect for %s was not JSON" % name) from exc
    document = payload[0] if isinstance(payload, list) and payload else payload
    if not isinstance(document, dict):
        raise MigrateError("FREEZE_INVENTORY_MISMATCH", "container inspect for %s returned no object" % name)
    return document


def reconcile_freeze_inventory(docker, project, freeze_manifest, containers):
    """Require the caller snapshot, the freeze manifest and the live inventory to agree."""
    declared = []
    for entry in freeze_manifest.get("services") or ():
        name = str(entry.get("service") or "")
        if not name:
            raise MigrateError("FREEZE_MANIFEST_SERVICES", "freeze manifest service tuple has no name")
        declared.append(name)
    if len(declared) != len(set(declared)):
        raise MigrateError("FREEZE_MANIFEST_SERVICES", "freeze manifest repeats a service")
    if set(containers) != set(declared):
        raise MigrateError("FREEZE_INVENTORY_MISMATCH", "caller containers do not match the freeze manifest services")
    rc, out, err = docker.run("ps", "-a", "--format", "{{.Names}}")
    if rc != 0:
        raise MigrateError("FREEZE_INVENTORY_MISMATCH", "live container inventory cannot be read: %s" % str(err).strip())
    live_names = set()
    for line in str(out or "").splitlines():
        name = line.strip().lstrip("/")
        if name:
            live_names.add(name)
    ignored_prefixes = ("mega2-lock-", "mega2-auth-")
    for name in sorted(declared):
        raw = containers[name]
        live = _inspect_live_container(docker, name)
        if raw is None:
            if live is not None or name in live_names:
                raise MigrateError(
                    "FREEZE_INVENTORY_MISMATCH",
                    "service %s is absent from the snapshot but still present on the engine" % name,
                )
            continue
        if live is None:
            raise MigrateError("FREEZE_INVENTORY_MISMATCH", "service %s is missing from the live inventory" % name)
        if str(live.get("Id") or "") != str(raw.get("Id") or ""):
            raise MigrateError("FREEZE_INVENTORY_MISMATCH", "service %s container id does not match the live inventory" % name)
        if str(live.get("Image") or "") != str(raw.get("Image") or ""):
            raise MigrateError("FREEZE_INVENTORY_MISMATCH", "service %s image id does not match the live inventory" % name)
    for name in sorted(live_names):
        if name.startswith(ignored_prefixes):
            continue
        if name in declared:
            continue
        if name.startswith(str(project) + "-") or name in declared:
            raise MigrateError("FREEZE_INVENTORY_MISMATCH", "live service %s is outside the freeze snapshot" % name)
    return {"services": declared, "live": sorted(live_names)}


def recovery_records_from_class_a(class_a, *, system, fstab_path=None):
    """Derive durable recovery records from the Class A proof. Missing proof is refused."""
    platform_proof = (class_a or {}).get("platform") or {}
    if system == "Darwin":
        darwin = platform_proof.get("darwin") or {}
        existence = darwin.get("existence")
        if not isinstance(existence, dict) or "existed" not in existence:
            raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "Darwin Class A did not record fstab existence")
        fstab = {
            "path": str(fstab_path or platform_proof.get("fstab") or ""),
            "existed": bool(existence.get("existed")),
            "type": existence.get("type"),
            "created_by_mega2": False,
            "owned_entries": [],
        }
        if existence.get("existed"):
            for key in ("dev", "ino", "mode", "size"):
                if key not in existence:
                    raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "Darwin fstab proof lacks %s" % key)
                fstab[key] = existence.get(key)
            if Path(fstab["path"]).is_file():
                # A same-size in-place edit keeps dev, ino and size.
                fstab["sha256"] = file_digest(fstab["path"])
        return {"fstab": fstab, "systemd": {}, "lvm": {}}
    if system == "Linux":
        checks = platform_proof.get("checks")
        if not isinstance(checks, list) or not checks:
            raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "Linux Class A did not record fstab or systemd proof")
        units = []
        for item in checks:
            if not isinstance(item, dict) or not item.get("unit"):
                raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "Linux Class A unit proof is incomplete")
            units.append(item.get("unit"))
        return {
            "fstab": {"path": str(fstab_path or "/etc/fstab"), "units": units,
                      "created_by_mega2": False, "owned_entries": []},
            "systemd": {"units": units, "branch": "fstab"},
            "lvm": {},
        }
    raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "unsupported host platform %r" % system)


def _release_class_a_lock(class_a):
    handle = ((class_a or {}).get("platform") or {}).get("lock")
    if isinstance(handle, dict) and handle.get("fd") is not None:
        release_darwin_fstab_lock(handle)


def _persist(authority_root, document, stage):
    document["stage"] = stage
    write_pre_freeze_state(authority_root, document)
    return document


def _same_tx_resume(authority_root, tx_id):
    path = freeze_state_path(authority_root)
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError("FREEZE_STATE_SCHEMA", "pre_freeze_state cannot be read: %s" % exc) from exc
    if document.get("tx_id") == tx_id and document.get("stage") in FREEZE_RESUME_STAGES:
        return document
    return None


@contextmanager
def _freeze_lock_scope(authority_root, project, docker):
    """Hold the runtime lock and project flock across the whole write entry."""
    root = Path(authority_root)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    exists, starttime = mf.process_state(os.getpid())
    if not exists or starttime is None or str(starttime) == "":
        raise MigrateError("LOCK_IDENTITY_MISMATCH", "freeze lock owner start time cannot be established")
    owner = dict(mf.host_identity())
    owner.update({"pid": str(os.getpid()), "pid_starttime": str(starttime)})
    try:
        anchor_image = mf.resolve_anchor_image(project, docker)
        handle = mf.acquire_lock(project, root, docker, anchor_image, owner)
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    lock_fd = None
    project_lock = None
    try:
        lock_fd = os.open(str(root / ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            # `migrate unfreeze` and `authorize-cutover` serialize on these two files.
            project_lock = upd.acquire_dual_lock(project, authority_root=root)
        except upd.LockError as exc:
            raise MigrateError(exc.code, exc.message) from exc
        mf._verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
        yield handle
    finally:
        if project_lock is not None:
            upd.release_dual_lock(project_lock)
        if lock_fd is not None:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        try:
            mf.release_lock(handle, docker)
        except mf.AuthorityError as exc:
            raise MigrateError(exc.code, exc.message) from exc


def write_authority_anchors(manifest_path, authority_root, document, *, tx_id, freeze_seq, mega2_root=None,
                            dir_sync=None, replace=os.replace, authority_info=None, docker=None):
    """Publish both anchors from the inspected authority and committed bytes."""
    if mega2_root is None:
        raise MigrateError("FREEZE_ANCHOR_REQUIRED", "phase 1 requires both authority anchors")
    if docker is None:
        raise MigrateError("FREEZE_ANCHOR_REQUIRED", "phase 1 requires the locked Docker reader")
    current = mf.load_manifest(manifest_path)
    if current is None:
        raise MigrateError("FREEZE_ANCHOR_REQUIRED", "no manifest was established for the freeze")
    info = authority_info or {}
    project = current.get("project") or info.get("project")
    try:
        mf.verify_anchors(docker, project, current.get("deployment_id"), current.get("authority_root"))
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    anchor = mf.commit_freeze_intent(
        manifest_path, current, freeze_seq=freeze_seq, tx_id=tx_id, dir_sync=dir_sync, replace=replace,
    )
    committed = Path(manifest_path).read_bytes()
    artifact = br.resign_authority_artifact(
        mega2_root, anchor, generation=anchor.get("generation"), manifest_bytes=committed
    )
    if not artifact:
        raise MigrateError("FREEZE_ANCHOR_REQUIRED", "authority artifact was not published")
    return {"manifest": anchor, "authority_artifact": artifact, "authority_root": str(authority_root)}


def _adopt_before_prepared(manifest_path, authority_info, docker):
    if authority_info.get("state") == "v1_ready":
        return authority_info
    try:
        adopted = mf.commit_local_write_authority_adoption(authority_info, docker)
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    manifest = adopted.get("manifest") or mf.load_manifest(manifest_path)
    if manifest is None:
        raise MigrateError("FREEZE_ANCHOR_REQUIRED", "adoption did not publish a manifest")
    refreshed = dict(authority_info)
    refreshed["state"] = "v1_ready"
    refreshed["manifest"] = manifest
    refreshed["deployment_id"] = manifest.get("deployment_id")
    return refreshed


def run_phase1_freeze(
    *,
    manifest_path,
    authority_root,
    tx_id,
    project,
    freeze_seq,
    freeze_manifest,
    containers,
    rendered_compose_sha256,
    docker,
    pg,
    managed_roles,
    mega2_root=None,
    fstab=None,
    systemd=None,
    lvm=None,
    dir_sync=None,
    system=None,
    host=None,
    fstab_path=None,
    unit_name=None,
    branch="fstab",
    listdir=os.listdir,
    layers=None,
    extra_roots=None,
    control_roles=None,
    held_lock=None,
    class_a_preflight=None,
):
    """Locks, every read-only check, adoption, durable records, CID barrier, then renames.

    `held_lock` is the `_freeze_lock_scope` handle of a caller that keeps the
    project locked past Phase 1. `class_a_preflight` is an earlier Class A proof
    whose Darwin fstab lock this call takes over: it is revalidated here and
    released on every exit.
    """
    docker = DockerCallAdapter(docker)
    controls = list(
        control_roles if control_roles is not None
        else (freeze_manifest.get("external_pg") or {}).get("control_roles") or ()
    )
    _freeze_scope_ok(freeze_manifest, managed_roles, controls)
    external_scope = freeze_manifest.get("external_pg") or {}
    if (external_scope.get("lock_state") or {}).get("no_external_pg") is not True:
        if controls != list(external_scope.get("control_roles") or ()):
            raise MigrateError("FREEZE_STATE_PG_LOCK", "control role scope does not match the freeze manifest")
    validate_freeze_manifest(freeze_manifest)
    assert_mount_group_coverage(freeze_manifest)
    host_system = system or platform.system()
    if held_lock is not None:
        mf._verify_lock_container(docker, held_lock.cid, held_lock.token, expected_name=held_lock.name)
    with nullcontext(held_lock) if held_lock is not None else _freeze_lock_scope(authority_root, project, docker):
        class_a = class_a_preflight
        try:
            resume = _same_tx_resume(authority_root, tx_id)
            if resume is None:
                if freeze_state_path(authority_root).exists():
                    # Only the same transaction may resume an anchor-pending freeze.
                    raise MigrateError(
                        "FREEZE_RESIDUAL_PRESENT",
                        "another transaction's %s blocks a new export" % FREEZE_STATE_NAME,
                    )
                assert_export_entry_clear(authority_root, True, docker)
            try:
                authority_info = migrate_export_authority(
                    manifest_path, authority_root, docker=docker, project=project,
                )
            except MigrateError:
                if resume is None:
                    raise
                authority_info = {
                    "state": "v1_ready",
                    "allowed": True,
                    "manifest": mf.load_manifest(manifest_path),
                    "project": project,
                }
            if resume is not None:
                authority_doc = authority_info.get("manifest") or mf.load_manifest(manifest_path)
                if authority_doc is not None and authority_doc.get("challenge_state") not in ("cutover-frozen", "clean"):
                    raise MigrateError(
                        "AUTHORITY_STATE_BLOCKED", "anchor-pending resume found an unexpected challenge state",
                    )
                document = resume
                anchors = write_authority_anchors(
                    manifest_path, authority_root, document,
                    tx_id=tx_id, freeze_seq=freeze_seq, mega2_root=mega2_root,
                    dir_sync=dir_sync, authority_info=authority_info, docker=docker,
                )
            else:
                adopting = authority_info.get("state") != "v1_ready"
                if not adopting:
                    authority_doc = authority_info.get("manifest") or mf.load_manifest(manifest_path)
                    _bind_freeze_preflight(freeze_manifest, authority_doc, freeze_seq)
                managed_dbs = list((freeze_manifest.get("external_pg") or {}).get("managed_dbs") or ())
                lock_state = (freeze_manifest.get("external_pg") or {}).get("lock_state") or {}
                if lock_state.get("no_external_pg") is not True:
                    assert_no_managed_prepared_xacts(pg, managed_dbs)
                fresh = class_a_precheck(
                    freeze_manifest,
                    system=host_system,
                    host=host,
                    fstab_path=fstab_path,
                    unit_name=unit_name,
                    branch=branch,
                    listdir=listdir,
                    layers=layers,
                    extra_roots=extra_roots,
                    held_lock=((class_a_preflight or {}).get("platform") or {}).get("lock"),
                )
                class_a = fresh
                reconcile_freeze_inventory(docker, project, freeze_manifest, containers)
                services = {}
                for service in sorted(containers):
                    raw = containers[service]
                    if raw is None:
                        services[service] = absent_service_tuple(service)
                        continue
                    services[service] = freeze_service_tuple(
                        raw,
                        rollback_tag=freeze_rollback_tag(tx_id, service, project),
                        rendered_compose_sha256=rendered_compose_sha256.get(service, ""),
                        service=service,
                        docker=docker,
                    )
                records = recovery_records_from_class_a(class_a, system=host_system, fstab_path=fstab_path)
                if lvm:
                    records["lvm"] = record_freeze_volumes(lvm, host=host)
                planned = plan_phase1_renames(freeze_manifest, tx_id)
                if adopting:
                    # The first authority write: every read-only refusal is behind us.
                    authority_info = _adopt_before_prepared(manifest_path, authority_info, docker)
                    authority_doc = authority_info.get("manifest") or mf.load_manifest(manifest_path)
                    if authority_doc is not None:
                        freeze_manifest = dict(freeze_manifest)
                        freeze_manifest["project"] = authority_doc.get("project")
                        freeze_manifest["deployment_id"] = authority_doc.get("deployment_id")
                        freeze_manifest["generation"] = authority_doc.get("generation")
                    _bind_freeze_preflight(freeze_manifest, authority_doc, freeze_seq)
                document = build_pre_freeze_state(
                    tx_id=tx_id, project=project, freeze_seq=freeze_seq, services=services,
                    freeze_manifest=freeze_manifest,
                    fstab=records["fstab"], systemd=records["systemd"], lvm=records["lvm"],
                )
                document["planned_renames"] = planned
                document["tree_modes"] = {
                    item["src"]: capture_tree_modes(item["src"]) for item in document["planned_renames"]
                }
                document["rollback_compose"] = br.rollback_compose_path(authority_root, tx_id).name
                document["deployment_id"] = (authority_doc or {}).get("deployment_id")
                document["generation"] = (authority_doc or {}).get("generation")
                document["authority_root"] = str(authority_root)
                # The settled residual-fence check owns a pre-freeze record only
                # when it names its writer op (manifest.PRE_FREEZE_WRITER_OPS).
                document["op"] = MIGRATE_EXPORT_OP
                document.setdefault("project", (authority_doc or {}).get("project") or project)
                validate_pre_freeze_state(document)
                _persist(authority_root, document, "prepared")
                try:
                    anchors = write_authority_anchors(
                        manifest_path, authority_root, document,
                        tx_id=tx_id, freeze_seq=freeze_seq, mega2_root=mega2_root,
                        dir_sync=dir_sync, authority_info=authority_info, docker=docker,
                    )
                except Exception:
                    _persist(authority_root, document, "anchor-pending")
                    raise
            document["authority_artifact"] = anchors["authority_artifact"]["path"]
            tags = tag_freeze_rollback_images(docker, document["services"], tx_id)
            document["rollback_tags"] = tags
            _persist(authority_root, document, "tagged")
            compose = write_freeze_rollback_compose(authority_root, document["services"], tx_id)
            document["rollback_compose"] = compose.name
            _persist(authority_root, document, "compose")
            document["external_pg_lock_state"]["lock_phase"] = "revoking"
            _persist(authority_root, document, "revoking")
            lock_managed_pg_for_freeze(pg, document["external_pg_lock_state"], managed_roles, controls)
            _persist(authority_root, document, "revoked")
            present = sorted(name for name, entry in document["services"].items() if entry["existed"])
            # The CID-targeted barrier addresses every present container by its captured id.
            try:
                barrier = close_freeze_stop_barrier(
                    docker, {name: document["services"][name] for name in present},
                )
            except br.BackupError as exc:
                raise MigrateError(exc.code, getattr(exc, "message", str(exc))) from exc
            document["barrier"] = barrier["fields"]
            _persist(authority_root, document, "stopped")

            def record_rename(done):
                document["renamed"] = done
                write_pre_freeze_state(authority_root, document)

            renamed = freeze_phase1_renames(
                freeze_manifest, tx_id, planned=document["planned_renames"], progress=record_rename,
            )
            document["renamed"] = renamed["renamed"]
            _persist(authority_root, document, "phase1")
        finally:
            _release_class_a_lock(class_a)
    return {
        "tx_id": tx_id,
        "class_a": None if resume is not None else class_a,
        "anchors": anchors,
        "state": document,
        "tags": tags,
        "rollback_compose": compose.name,
        "pg_lock": {
            "statements": document["external_pg_lock_state"].get("statements") or [],
            "apply_order": document["external_pg_lock_state"].get("apply_order") or [],
        },
        "barrier": barrier["fields"],
        "renamed": renamed["renamed"],
    }




BIND_ROLES = ("postgres", "redis", "rustfs", "mega2")


CANONICAL_OWNER_MARKER_RE = re.compile(
    r"^\.mega2-owner-(postgres|redis|rustfs|mega2)-([0-9a-f]{12})\.json$"
)


def _compose_gen():
    """Lazy import of the marker producer so this module stays standalone importable."""
    try:
        from . import compose_gen as cg
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import compose_gen as cg
    return cg


def _canonical_owner_marker_allowed(name, freeze_manifest, mount):
    """Accept only the exact canonical sibling marker compose_gen writes for a bind on this mount.

    The digest is derived by the producer helper over the canonical physical bind
    path, the marker must physically sit in this mount root, it must be a regular
    file opened without following a symlink, and its recorded ``project``,
    ``role`` and ``realpath`` must agree with this freeze manifest.
    """
    match = CANONICAL_OWNER_MARKER_RE.match(str(name))
    if match is None or not isinstance(freeze_manifest, dict) or not mount:
        return False
    role = match.group(1)
    cg = _compose_gen()
    project = str(freeze_manifest.get("project") or "")
    if not project:
        return False
    try:
        mount_key = cg._compare_path_key(cg._canonical_physical_path(str(mount)))
    except OSError:
        return False
    for bind in freeze_manifest.get("binds") or ():
        if not isinstance(bind, dict):
            continue
        if str(bind.get("mount") or "") != str(mount):
            continue
        src = str(bind.get("src_path") or "")
        if not src:
            continue
        declared = bind.get("role")
        if declared not in (None, "") and str(declared) != role:
            continue
        try:
            expected = cg.owner_marker_path(src, role)
            src_key = cg._compare_path_key(cg._canonical_physical_path(src))
        except Exception:
            continue
        if os.path.basename(expected) != str(name):
            continue
        if cg._compare_path_key(os.path.dirname(expected)) != mount_key:
            continue
        doc = cg._open_regular_json_no_follow(expected, "STORAGE_FENCE_UNPROVABLE", role, strict=False)
        if not isinstance(doc, dict):
            return False
        if str(doc.get("role") or "") != role:
            return False
        if str(doc.get("project") or "") != project:
            return False
        recorded = doc.get("realpath")
        if not isinstance(recorded, str) or not recorded:
            return False
        try:
            if cg._compare_path_key(cg._canonical_physical_path(recorded)) != src_key:
                return False
        except OSError:
            return False
        return True
    return False



UNRELATED_LIVE_SQL = "SELECT 1 AS live"


CONTROL_DATA_SHUTDOWN = "shut down"


def tree_digest(root):
    """A stable digest of a directory tree (relative names, modes, sizes, bytes)."""
    digest = hashlib.sha256()
    root = Path(str(root))
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
        rel = path.relative_to(root).as_posix()
        info = os.lstat(path)
        digest.update(rel.encode("utf-8") + b"\0")
        digest.update(oct(stat.S_IMODE(info.st_mode)).encode("ascii") + b"\0")
        digest.update(str(info.st_size).encode("ascii") + b"\0")
        if stat.S_ISREG(info.st_mode):
            digest.update(path.read_bytes())
    return digest.hexdigest()


def external_pg_socket_dir(pg, socket_dir=None):
    """The local socket directory an isolated `--network none` dump can reach.

    A container without a network cannot reach a TCP endpoint, so a remote DSN
    is refused before the freeze instead of failing after CONNECT was revoked.
    """
    if socket_dir is None:
        match = re.search(r"(?:^|[\s?&])host=([^\s&]+)", str(getattr(pg, "dsn", "") or ""))
        socket_dir = urllib.parse.unquote(match.group(1)).strip("'") if match else ""
    text = str(socket_dir or "")
    if not text.startswith("/"):
        raise MigrateError(
            "PG_EXPORT_ENDPOINT_UNSUPPORTED",
            "the isolated external pg_dump needs a local PostgreSQL socket directory, not a TCP endpoint",
        )
    return text


def external_pg_dump_argv(image, out_dir, database, export_role, *, socket_dir):
    """The least-privilege `pg_dump -Fc` argv for one managed database."""
    return [
        "run", "--rm", "--network", "none",
        "-v", "%s:%s:ro" % (socket_dir, "/run/postgresql"),
        "-v", "%s:/export:rw" % out_dir,
        "--entrypoint", "pg_dump", image,
        "-Fc", "-h", "/run/postgresql", "-U", export_role,
        "-d", database, "-f", "/export/%s.dump" % database,
    ]


PG_CUSTOM_DUMP_MAGIC = b"PGDMP"


def require_custom_dump(path, database):
    """An exit code is not a dump: require a regular `pg_dump -Fc` file."""
    dump = Path(str(path))
    try:
        info = os.lstat(str(dump))
        head = b""
        if stat.S_ISREG(info.st_mode):
            with open(str(dump), "rb") as handle:
                head = handle.read(len(PG_CUSTOM_DUMP_MAGIC))
    except OSError as exc:
        raise MigrateError("PG_EXPORT_FAILED", "dump for %s is missing: %s" % (database, exc)) from exc
    if head != PG_CUSTOM_DUMP_MAGIC:
        raise MigrateError(
            "PG_EXPORT_FAILED", "dump for %s is not a regular custom-format pg_dump file" % database,
        )
    return {"database": str(database), "dump": str(dump), "size": info.st_size}


def dump_external_managed_pg(docker, image, out_dir, databases, export_role, *, socket_dir):
    """AC5: isolated `pg_dump -Fc` as `export_role` over every enabled database."""
    if not databases:
        raise MigrateError("PG_EXPORT_FAILED", "no enabled database was selected for the export")
    if export_role in ("", "postgres"):
        raise MigrateError("PG_EXPORT_FAILED", "export_role must be a dedicated least-privilege role")
    br.ensure_private_dir(out_dir)
    docker = DockerCallAdapter(docker)
    dumps = []
    for database in databases:
        argv = external_pg_dump_argv(image, out_dir, database, export_role, socket_dir=socket_dir)
        dest = Path(str(out_dir)) / ("%s.dump" % database)
        if os.path.lexists(str(dest)):
            raise MigrateError("PG_EXPORT_FAILED", "dump destination %s already exists" % dest)
        rc, _out, err = docker.run(argv)
        if rc != 0:
            raise MigrateError("PG_EXPORT_FAILED", "pg_dump failed for %s: %s" % (database, str(err).strip()))
        dumps.append(dict(require_custom_dump(dest, database), role=export_role))
    return {"databases": list(databases), "dumps": dumps, "format": "custom", "role": export_role,
            "network": "none"}


def control_data_state(docker, image, copy_dir):
    """AC7: exactly one `Database cluster state:` field equal to `shut down`."""
    argv = [
        "run", "--rm", "--network", "none",
        "-v", "%s:/var/lib/postgresql/data:ro" % copy_dir,
        "--entrypoint", "pg_controldata", image, "/var/lib/postgresql/data",
    ]
    rc, out, err = DockerCallAdapter(docker).run(argv)
    if rc != 0:
        raise MigrateError("PGDATA_NOT_CLEAN", "pg_controldata failed: %s" % str(err).strip())
    states = []
    for line in str(out or "").splitlines():
        if line.startswith("Database cluster state:"):
            states.append(line.split(":", 1)[1].strip())
    if len(states) != 1 or states[0] != CONTROL_DATA_SHUTDOWN:
        raise MigrateError(
            "PGDATA_NOT_CLEAN",
            "pg_controldata does not report exactly one clean shutdown: %s" % (states or out),
        )
    return {"state": CONTROL_DATA_SHUTDOWN, "argv": argv}


def _disjoint_paths(source, work_root):
    """AC8: source and workspace must be distinct, unaliased, non-nested paths."""
    src = Path(str(source)).resolve()
    work = Path(str(work_root)).resolve()
    if src == work or src in work.parents or work in src.parents:
        raise MigrateError(
            "PGDATA_WORKSPACE_CONFLICT",
            "PGDATA source %s and workspace %s overlap" % (source, work_root),
        )
    return src, work


def frozen_pgdata_dump(docker, image, pgdata, work_root, databases, *, user="postgres"):
    """AC6-AC8: dump the embedded `PGDATA` from an isolated server on its `0700` copy."""
    src, work = _disjoint_paths(pgdata, work_root)
    copy_dir = work / "pgdata-copy"
    socket_dir = work / "socket"
    out_dir = work / "export"
    before = tree_digest(src)
    created = False
    try:
        copy = br.frozen_pgdata_copy(src, copy_dir)
        created = True
        control = control_data_state(docker, image, copy_dir)
        exported = br.isolated_pg_export(
            DockerCallAdapter(docker), image, copy_dir, socket_dir, out_dir, list(databases),
            user=user, live_dir=src,
        )
        dumps = [require_custom_dump(item["dump"], item["database"]) for item in exported["dumps"]]
    except br.BackupError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    finally:
        # The copy holds plaintext database files; only this call's own copy is removed.
        if created:
            shutil.rmtree(str(copy_dir))
            shutil.rmtree(str(socket_dir), ignore_errors=True)
    if tree_digest(src) != before:
        raise MigrateError("PGDATA_MUTATED", "the source PGDATA changed during the frozen export")
    return {
        "copy": copy,
        "dumps": dumps,
        "control": control,
        "network": exported["network"],
        "source_digest": before,
        "source_unchanged": True,
    }


def assert_unrelated_database_untouched(pg, unrelated_db, statements):
    """AC4: the unrelated database `B` stays reachable and is never named."""
    for statement in statements:
        if br.statements_touch_database([statement], unrelated_db):
            raise MigrateError(
                "EXTERNAL_PG_UNRELATED_TOUCHED",
                "a migrate statement names unrelated database %s" % unrelated_db,
            )
    rows = pg.query(UNRELATED_LIVE_SQL, ())
    if not rows or not rows[0].get("live"):
        raise MigrateError("EXTERNAL_PG_UNRELATED_UNREACHABLE", "unrelated database %s is not reachable" % unrelated_db)
    return {"unrelated_db": unrelated_db, "live": True, "statements": len(statements)}


def _validate_freeze_scope(managed_dbs, managed_roles, lock_state, *, unrelated_db=None, maintenance_db=None):
    """Refuse any scope drift before the first REVOKE."""
    dbs = [str(db) for db in managed_dbs]
    if not dbs:
        raise MigrateError("FREEZE_STATE_PG_LOCK", "no managed database was recorded for the freeze")
    if not managed_roles:
        raise MigrateError("FREEZE_STATE_PG_LOCK", "no managed role was recorded for the freeze")
    order = [str(db) for db in (lock_state.get("apply_order") or [])]
    if set(order) != set(dbs):
        raise MigrateError(
            "FREEZE_SCOPE_MISMATCH",
            "apply_order %s does not match managed_dbs %s" % (order, dbs),
        )
    if unrelated_db and unrelated_db in dbs:
        raise MigrateError("EXTERNAL_PG_UNRELATED_TOUCHED", "unrelated database %s entered the freeze scope" % unrelated_db)
    if maintenance_db and maintenance_db in dbs:
        raise MigrateError("EXTERNAL_PG_MAINTENANCE_SCOPE", "maintenance database %s entered the freeze scope" % maintenance_db)


def _verify_terminated(pg, drained, managed_dbs, managed_roles):
    """AC2-3: a failed signal or a surviving session is not a completed drain."""
    for value in drained.get("terminated") or []:
        if value is False or value is None or value == 0:
            raise MigrateError(
                "EXTERNAL_PG_DRAIN_FAILED",
                "pg_terminate_backend did not evict a managed session",
            )
    rows = pg.query(
        "SELECT pid FROM pg_stat_activity WHERE datname = ANY(%s) AND usename = ANY(%s)",
        (list(managed_dbs), list(managed_roles)),
    )
    if rows:
        raise MigrateError(
            "EXTERNAL_PG_DRAIN_FAILED",
            "%d managed session(s) survived the scoped drain" % len(rows),
        )
    return drained


def _phase1_export_plan(pg, managed_dbs, databases, embedded_databases, *, docker, pgdata, pg_socket_dir):
    """Refuse an incomplete or unreachable dump plan before CONNECT is revoked."""
    managed = {str(db) for db in managed_dbs}
    external = {str(db) for db in databases or ()}
    embedded = {str(db) for db in embedded_databases or ()}
    if embedded and not pgdata:
        raise MigrateError("PG_EXPORT_FAILED", "embedded databases were selected without a PGDATA source")
    if docker is None or (external | embedded) != managed:
        raise MigrateError(
            "PG_EXPORT_FAILED",
            "the dump plan %s does not cover exactly the managed databases %s"
            % (sorted(external | embedded), sorted(managed)),
        )
    return external_pg_socket_dir(pg, pg_socket_dir) if external else None


def check_phase1_dump_plan(*, pg, lock_state, managed_dbs, managed_roles, docker=None, databases=(),
                           unrelated_db=None, maintenance_db=None, pgdata=None, embedded_databases=(),
                           unrelated_pg=None, pg_socket_dir=None, **_unused):
    """The read-only half of DL-74: scope, dump coverage, endpoint and database `B`.

    It runs before Phase 1, so an unusable plan leaves CONNECT, the services
    and the trees untouched, and again inside `phase1_disable_and_dump`.
    """
    _validate_freeze_scope(managed_dbs, managed_roles, lock_state, unrelated_db=unrelated_db, maintenance_db=maintenance_db)
    socket_dir = _phase1_export_plan(
        pg, managed_dbs, databases, embedded_databases,
        docker=docker, pgdata=pgdata, pg_socket_dir=pg_socket_dir,
    )
    instance = None
    if unrelated_db:
        # AC4: `B` is proven through its own session, before the first mutation.
        instance = _instance_identity(pg)
        probe_unrelated_database_b(unrelated_pg, unrelated_db, instance=instance)
    return {"socket_dir": socket_dir, "instance": instance}


def phase1_disable_and_dump(*, pg, lock_state, managed_dbs, managed_roles, docker=None, image=None,
                            out_dir=None, databases=(), export_role="mega2_export", unrelated_db=None,
                            maintenance_db=None, pgdata=None, work_root=None, embedded_databases=(),
                            control_roles=(), unrelated_pg=None, pg_socket_dir=None, services=None):
    """DL-74: scope proof, one REVOKE per database, scoped drain, 2PC recheck, dumps.

    `services` are the frozen 11-field tuples; their captured container ids are
    the stop barrier. A `lock_state` that Phase 1 already revoked is read back
    and never revoked a second time.
    """
    plan = check_phase1_dump_plan(
        pg=pg, lock_state=lock_state, managed_dbs=managed_dbs, managed_roles=managed_roles, docker=docker,
        databases=databases, unrelated_db=unrelated_db, maintenance_db=maintenance_db, pgdata=pgdata,
        embedded_databases=embedded_databases, unrelated_pg=unrelated_pg, pg_socket_dir=pg_socket_dir,
    )
    socket_dir, instance = plan["socket_dir"], plan["instance"]
    assert_phase1_stop_barrier(docker, services)
    if lock_state.get("revoked") is True and lock_state.get("lock_phase") == "revoked":
        verify_managed_pg_locked(pg, lock_state, managed_roles, control_roles)
    else:
        lock_state = lock_managed_pg_for_freeze(pg, lock_state, managed_roles, control_roles)
    statements = list(lock_state.get("statements") or ())
    drained = br.drain_external_pg_sessions(pg, managed_dbs, managed_roles, maintenance_db=maintenance_db)
    statements.append(br.DRAIN_SQL)
    _verify_terminated(pg, drained, managed_dbs, managed_roles)
    prepared = assert_no_managed_prepared_xacts(pg, managed_dbs, phase="migrate-phase1")
    external = None
    if databases and docker is not None:
        external = dump_external_managed_pg(
            docker, image, out_dir, databases, export_role, socket_dir=socket_dir,
        )
    embedded = None
    if pgdata and docker is not None:
        embedded = frozen_pgdata_dump(docker, image, pgdata, work_root, embedded_databases)
    unrelated = None
    if unrelated_db:
        unrelated = assert_unrelated_database_untouched(pg, unrelated_db, statements)
        unrelated["probe"] = probe_unrelated_database_b(unrelated_pg, unrelated_db, instance=instance)
    return {
        "lock_state": lock_state,
        "drain": drained,
        "prepared_xacts": prepared,
        "external": external,
        "embedded": embedded,
        "unrelated": unrelated,
    }



QUALIFIED_FAMILY_TABLE = "mst2_metadata_family_identity"


QUALIFIED_FAMILY_TRIGGER = "mst2_metadata_identity_immutable"


QUALIFIED_FAMILY_TRIGGER_SQL = (
    "SELECT count(*) AS triggers FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
    "WHERE c.relname = %s AND t.tgname = %s AND NOT t.tgisinternal AND t.tgenabled <> 'D'"
)


def qualified_metadata_family_entry(database, oid, binding):
    """The `qualified_metadata_family` binding block of one database entry."""
    return {
        "database": database,
        "database_oid": int(oid),
        "table": QUALIFIED_FAMILY_TABLE,
        "trigger": QUALIFIED_FAMILY_TRIGGER,
        "bound": bool(binding),
    }


def collect_freeze_pg_identity(pg, managed_dbs):
    """AC1: the mst2 identity of every managed database, read through its own session."""
    try:
        document = br.collect_pg_physical_identity(
            pg, list(managed_dbs), connect=lambda database: database_session(pg, database),
        )
    except br.BackupError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    for database, entry in document["databases"].items():
        bound = entry["has_mst2_physical_identity_binding"]
        if bound:
            rows = database_session(pg, database).query(
                QUALIFIED_FAMILY_TRIGGER_SQL, (QUALIFIED_FAMILY_TABLE, QUALIFIED_FAMILY_TRIGGER),
            )
            count = rows[0].get("triggers") if len(rows or ()) == 1 else None
            if type(count) is not int or count < 1:
                raise MigrateError(
                    "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
                    "database %s has no enabled %s trigger on %s"
                    % (database, QUALIFIED_FAMILY_TRIGGER, QUALIFIED_FAMILY_TABLE),
                )
        entry["qualified_metadata_family"] = qualified_metadata_family_entry(database, entry["oid"], bound)
    validate_freeze_pg_identity(document)
    return document


def validate_freeze_pg_identity(document):
    """The frozen identity must carry a consistent `qualified_metadata_family` per database."""
    br.validate_pg_identity(document)
    for database, entry in (document.get("databases") or {}).items():
        family = entry.get("qualified_metadata_family")
        if not isinstance(family, dict) or not family:
            raise MigrateError(
                "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
                "database %s carries no qualified_metadata_family binding" % database,
            )
        for key in ("database", "database_oid", "table", "trigger", "bound"):
            if key not in family:
                raise MigrateError(
                    "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
                    "database %s qualified_metadata_family lacks %s" % (database, key),
                )
        if family["database"] != database:
            raise MigrateError(
                "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
                "qualified_metadata_family names %s, not %s" % (family["database"], database),
            )
        if not isinstance(family["database_oid"], int) or isinstance(family["database_oid"], bool):
            raise MigrateError("PG_IDENTITY_QUALIFIED_FAMILY_MISSING", "database_oid must be an integer")
        if family["table"] != QUALIFIED_FAMILY_TABLE or family["trigger"] != QUALIFIED_FAMILY_TRIGGER:
            raise MigrateError("PG_IDENTITY_QUALIFIED_FAMILY_MISSING", "unexpected qualified binding names")
        if family["bound"] is not bool(entry.get("has_mst2_physical_identity_binding")):
            raise MigrateError(
                "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
                "qualified bound flag contradicts has_mst2_physical_identity_binding for %s" % database,
            )
    return document


def write_freeze_pg_identity(path, document):
    """Write the frozen identity as `0600` through the shared atomic writer."""
    validate_freeze_pg_identity(document)
    return br.write_pg_physical_identity(path, document)


def _walk_no_follow(root):
    """Yield every entry under root without following symlinks."""
    for dirpath, dirnames, filenames in os.walk(str(root), followlinks=False):
        for name in sorted(dirnames + filenames):
            yield Path(dirpath) / name


def seal_frozen_groups(renamed, *, chmod=os.chmod, modes=None, authority_root=None, document=None):
    """AC2: after the dump lands, remove every write bit without following links.

    DL-111: every group's mode map is captured before the first `chmod`, so a
    crash between the seal and the durable write can never record an
    already-sealed mode as the original one. A supplied `modes` map is reused.
    DL-144: a symlinked group root is refused, and when `authority_root` and
    `document` are supplied the modes are persisted into the freeze state so a
    retry never mistakes sealed modes for originals.
    """
    for entry in renamed:
        root = _renamed_root(entry)
        if os.path.islink(root):
            raise MigrateError("FREEZE_SEAL_SYMLINK", "frozen group root is a symlink: %s" % root)
    captured = {str(root): dict(entry) for root, entry in (modes or {}).items()}
    if not captured:
        captured = capture_sealed_modes(renamed)
    sealed = []
    for entry in renamed:
        root = _renamed_root(entry)
        if root not in captured:
            raise MigrateError("FREEZE_STATE_MODES", "no captured mode map for %s" % root)
        for rel in sorted(captured[root]):
            path = Path(root) if rel == "." else Path(root) / rel
            info = os.lstat(str(path))
            if stat.S_ISLNK(info.st_mode):
                continue
            chmod(str(path), stat.S_IMODE(info.st_mode) & ~0o222)
        sealed.append(root)
    writable = 0
    for root in sealed:
        for path in _tree_paths_nofollow(root):
            info = os.lstat(str(path))
            if not stat.S_ISLNK(info.st_mode) and stat.S_IMODE(info.st_mode) & 0o222:
                writable += 1
    if authority_root is not None and document is not None:
        updated = dict(document)
        updated["seal_modes"] = captured
        updated["sealed_groups"] = sealed
        write_pre_freeze_state(authority_root, updated)
    if writable:
        raise MigrateError(
            "FREEZE_SEAL_INCOMPLETE", "%d path(s) are still writable after the freeze seal" % writable,
        )
    return {"sealed": sealed, "modes": captured, "writable": writable}


def export_identity_and_seal(*, pg, managed_dbs, renamed, identity_path, chmod=os.chmod,
                             dump_result=None, authority_root=None, document=None,
                             freeze_document=None):
    """DL-144: require completed dumps, write the identity, then seal every group.

    DL-111: when a freeze state is in play, the recorded `sealed_modes` map is
    durably written before the first `chmod a-w`, and an already recorded map
    is reused on a rerun. DL-93: without an explicit `authority_root`, the
    freeze state beside `identity_path` is the persistence target, and the
    seal is marked on it once every group is sealed. Without any freeze state
    the call refuses with `FREEZE_STATE_MODES` before writing anything.
    """
    if not renamed:
        raise MigrateError("FREEZE_SEAL_EMPTY", "no frozen group was recorded to seal")
    root = authority_root
    if root is None:
        candidate = Path(str(identity_path)).resolve().parent
        if freeze_state_path(candidate).is_file():
            root = candidate
    if freeze_document is None:
        freeze_document = document
    if root is None:
        # DL-111 AC3: the original POSIX write bits must be durably recorded
        # before the first `chmod a-w`, so sealing without a freeze state refuses.
        raise MigrateError(
            "FREEZE_STATE_MODES",
            "sealing requires a freeze document and an authority root to persist sealed_modes",
        )
    if root is not None and freeze_document is None:
        if not freeze_state_path(root).is_file():
            raise MigrateError(
                "FREEZE_STATE_MODES",
                "sealing requires a freeze document and an authority root for sealed_modes",
            )
        freeze_document = read_pre_freeze_state(root)
    dumps = {str(item.get("database")): item for item in (dump_result or {}).get("dumps") or ()}
    undumped = sorted({str(db) for db in managed_dbs} - set(dumps))
    if undumped:
        # The seal follows the dumps; sealing first would freeze an unexported group.
        raise MigrateError("PG_EXPORT_FAILED", "no completed dump was recorded for %s" % ",".join(undumped))
    for database in sorted(dumps):
        require_custom_dump(dumps[database].get("dump"), database)
    document_id = collect_freeze_pg_identity(pg, managed_dbs)
    path = write_freeze_pg_identity(identity_path, document_id)
    recorded = _recorded_sealed_modes(freeze_document) or _persisted_sealed_modes(root)
    roots = [_renamed_root(entry) for entry in renamed]
    missing = [item for item in roots if item not in recorded]
    if recorded and missing:
        raise MigrateError(
            "FREEZE_STATE_MODES",
            "the recorded sealed_modes do not cover frozen groups: %s" % ",".join(missing),
        )
    modes = recorded or capture_sealed_modes(renamed)
    bind_sealed_modes(freeze_document, {"modes": modes})
    write_pre_freeze_state(root, freeze_document)
    seal = seal_frozen_groups(renamed, chmod=chmod, modes=modes)
    persist_sealed_modes(root, seal["modes"])
    return {"identity": {"path": str(path), "document": document_id}, "seal": seal}



APPLE_VIFS_HEADER = (
    "#",
    "# Warning - this file should only be modified with vifs(8)",
    "#",
    "# Failure to do so is unsupported and may be destructive.",
    "#",
)


MOUNT_OPTION_KEYS = ("What", "Where", "Type", "Options")


def full_fsync(fd, *, fcntl_module=fcntl):
    """`F_FULLFSYNC` on Darwin, `fsync` elsewhere."""
    mode = getattr(fcntl_module, "F_FULLFSYNC", None)
    if mode is not None:
        fcntl_module.fcntl(fd, mode)
    else:
        os.fsync(fd)


def fstab_source(entry):
    if entry.get("source"):
        return str(entry["source"])
    if entry.get("volume_uuid"):
        return "UUID=%s" % entry["volume_uuid"]
    return ""


def fstab_line_for(entry):
    """One `fstab(5)` line: `<source> <mount point> <type> <options>`."""
    source = fstab_source(entry)
    if not source:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "an fstab entry carries no source or volume_uuid")
    return "%s %s %s %s" % (
        source, entry["mount_point"], entry.get("fs_type", "auto"), entry.get("options", "ro"),
    )


def _validate_owned_entries(owned_entries):
    """Every owned row must carry a source, a mount point and a normalizable type."""
    for entry in owned_entries:
        if not str(entry.get("mount_point") or ""):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "an owned fstab entry has no mount point")
        if not fstab_source(entry):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "an owned fstab entry carries no source or volume_uuid")
        fs_type = entry.get("fs_type", "auto")
        if fs_type is None or str(fs_type).strip() == "":
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "an owned fstab entry has an empty fs_type")
        _swap_ro_token(entry.get("options", "ro"))
    return list(owned_entries)


def render_fstab(owned_entries, existing_lines=(), *, created_by_mega2=False):
    """The full fstab text: preserved lines, the Apple header when created, owned `ro` entries."""
    lines = []
    if created_by_mega2:
        lines.extend(APPLE_VIFS_HEADER)
    lines.extend(list(existing_lines))
    seen_mounts = set()
    seen_sources = set()
    for entry in _validate_owned_entries(owned_entries):
        mount = str(entry["mount_point"])
        source = fstab_source(entry)
        if mount in seen_mounts or source in seen_sources:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "duplicate owned fstab entry for %s" % mount)
        seen_mounts.add(mount)
        seen_sources.add(source)
        lines.append(fstab_line_for(dict(entry, options=_swap_ro_token(entry.get("options", "ro")))))
    return "\n".join(lines) + "\n"


def _replace_options_field(body, new_options):
    """Replace the fourth fstab field and keep the original separators."""
    index = 0
    length = len(body)
    seen = 0
    while index < length and seen < 3:
        while index < length and body[index] in " \t":
            index += 1
        while index < length and body[index] not in " \t":
            index += 1
        seen += 1
    while index < length and body[index] in " \t":
        index += 1
    start = index
    while index < length and body[index] not in " \t":
        index += 1
    if start == index:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab line has no options field: %r" % body)
    return body[:start] + new_options + body[index:]


def _swap_ro_token(options):
    """Replace only the `rw`/`ro` token and keep every other mount option."""
    tokens = [part for part in str(options or "").split(",") if part != ""]
    swapped = []
    saw = False
    for token in tokens:
        if token in ("rw", "ro"):
            if not saw:
                swapped.append("ro")
                saw = True
            continue
        swapped.append(token)
    if not saw:
        swapped.insert(0, "ro")
    if "rw" in swapped:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab options still contain rw: %r" % options)
    return ",".join(swapped)


def _split_keepends(text):
    if text == "":
        return []
    return text.splitlines(keepends=True)


def _line_body_and_ending(line):
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    if line.endswith("\r"):
        return line[:-1], "\r"
    return line, ""


def commit_fstab_once(path, text, *, existed_before, created_by_mega2, lock_handle=None, lstat=os.lstat,
                      fstat=os.fstat, fullfsync=full_fsync, on_stage=None,
                      expected_identity=None):
    """AC3: the single atomic fstab commit after every group's Phase 1."""
    path = Path(str(path))
    mode = 0o644
    snapshot = expected_identity
    if existed_before:
        if snapshot is None and not path.exists() and not path.is_symlink():
            raise MigrateError("FSTAB_ENTRY_CONFLICT", "%s vanished before the fstab commit" % path)
        try:
            info = lstat(str(path))
        except OSError as exc:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot stat %s: %s" % (path, exc)) from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not a regular fstab file" % path)
        mode = stat.S_IMODE(info.st_mode) or 0o644
        if lock_handle is None:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "an existing fstab commit requires the held lock")
        # An external edit against the caller's pre-render identity is a conflict
        # (DL-146), reported before the lock identity recheck.
        _assert_fstab_unchanged(path, snapshot, lstat=lstat)
        verify_darwin_fstab_lock(lock_handle, path=str(path), lstat=lstat, fstat=fstat)
        if snapshot is None:
            # Without the caller's pre-render identity, pin the fstab now so a
            # concurrent `vi`/replace is refused instead of being overwritten.
            snapshot = _fstab_identity(path, lstat=lstat)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    staged = None
    fd = None
    for _attempt in range(16):
        candidate = path.parent / (".%s.%s.tmp" % (path.name, secrets.token_hex(8)))
        try:
            fd = os.open(str(candidate), flags, 0o600)
        except FileExistsError:
            continue
        staged = candidate
        break
    if staged is None or fd is None:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot stage a unique fstab temp for %s" % path)
    committed = False
    try:
        payload = text.encode("utf-8", errors="surrogateescape")
        if on_stage is not None:
            # Creation intent and the staged inode are durable before the first
            # byte is written, so even a failed write stays recoverable.
            staged_info = fstat(fd)
            on_stage({
                "staged": str(staged),
                "dev": staged_info.st_dev,
                "ino": staged_info.st_ino,
                "operation": "replace" if existed_before else "link",
                "sha256": hashlib.sha256(payload).hexdigest(),
            })
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        fullfsync(fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.fchmod(fd, mode)
        if existed_before:
            # A live edit is reported as such before the lock identity recheck.
            _assert_fstab_unchanged(path, snapshot, lstat=lstat)
            if lock_handle is not None:
                verify_darwin_fstab_lock(lock_handle, path=str(path), lstat=lstat, fstat=fstat)
            os.replace(str(staged), str(path))
            operation = "replace"
        else:
            try:
                os.link(str(staged), str(path))
            except FileExistsError as exc:
                raise MigrateError(
                    "FSTAB_CREATE_CONFLICT", "%s appeared while the freeze committed" % path
                ) from exc
            os.unlink(str(staged))
            operation = "link"
        info = lstat(str(path))
        if on_stage is not None:
            # The link or replace itself is durable progress, even when the
            # parent directory sync that follows fails.
            on_stage({
                "staged": str(staged),
                "dev": info.st_dev,
                "ino": info.st_ino,
                "operation": operation,
                "committed": True,
            })
        parent = os.open(str(path.parent), os.O_RDONLY)
        try:
            fullfsync(parent)
        finally:
            os.close(parent)
        committed = True
        return {
            "path": str(path),
            "operation": operation,
            "fd": fd,
            "dev": info.st_dev,
            "ino": info.st_ino,
            "existed_before": bool(existed_before),
            "created_by_mega2": bool(created_by_mega2),
        }
    except BaseException:
        if not committed:
            _close_quietly(fd)
            try:
                os.unlink(str(staged))
            except OSError:
                pass
        raise


def _close_committed(committed):
    if not committed:
        return
    fd = committed.get("fd")
    if fd is not None:
        _close_quietly(fd)
        committed["fd"] = None


def validate_committed_darwin_fstab(committed, expected_entries, *, lstat=os.lstat, fstat=os.fstat,
                                    fullfsync=full_fsync):
    """AC3: identity, unique `ro` entries, then a double `F_FULLFSYNC` and release."""
    path = committed["path"]
    fd = committed["fd"]
    try:
        held = fstat(fd)
        now = lstat(path)
        if (held.st_dev, held.st_ino) != (now.st_dev, now.st_ino) or (
            now.st_dev, now.st_ino
        ) != (committed["dev"], committed["ino"]):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not the committed inode" % path)
        entries = []
        raw = Path(path).read_bytes().decode("utf-8", errors="surrogateescape")
        for line in raw.splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            fields = text.split()
            if len(fields) < 4 or len(fields) > 6:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab line is not 4-6 columns: %r" % text)
            entries.append(fields)
        owned_mounts = []
        owned_sources = []
        for wanted in expected_entries:
            source = fstab_source(wanted)
            mount = str(wanted["mount_point"])
            match = [fields for fields in entries if fields[0] == source and fields[1] == mount]
            mount_rows = [fields for fields in entries if fields[1] == mount]
            source_rows = [fields for fields in entries if fields[0] == source]
            if len(match) != 1 or len(mount_rows) != 1 or len(source_rows) != 1:
                raise MigrateError(
                    "STORAGE_FENCE_UNPROVABLE",
                    "committed fstab does not have one unambiguous row for %s" % mount,
                )
            options = match[0][3].split(",")
            if "ro" not in options or "rw" in options:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "committed entry for %s is not ro" % mount)
            owned_mounts.append(mount)
            owned_sources.append(source)
        if len(set(owned_mounts)) != len(owned_mounts) or len(set(owned_sources)) != len(owned_sources):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "expected fstab entries are not unique")
        fullfsync(fd)
        parent = os.open(str(Path(path).parent), os.O_RDONLY)
        try:
            fullfsync(parent)
            fullfsync(fd)
            fullfsync(parent)
        finally:
            os.close(parent)
        os.close(fd)
        committed["fd"] = None
        return {"validated": True, "entries": len(entries), "path": path, "fullfsync": 2}
    except BaseException:
        _close_committed(committed)
        raise


def persistent_mount_ro_proof(mp, unit_name, fstab_entry=None, *, layers=None, extra_roots=None, reader=None):
    """AC1: the persistent evaluation must yield `Where == mp` and `ro` without `rw`."""
    try:
        result = probe.evaluate_persistent_systemd_mount(
            mp, unit_name, fstab_entry=fstab_entry, layers=layers, extra_roots=extra_roots, reader=reader,
        )
    except ValueError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", str(exc)) from exc
    options = [part.strip() for part in (result["persistent_options"] or "").split(",") if part.strip()]
    if result["persistent_where"] != str(mp) or "ro" not in options or "rw" in options:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the persistent systemd mount for %s is not ro" % mp)
    if not result.get("persistent_what"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the persistent systemd mount for %s has no What" % mp)
    return result


def reconcile_systemd_dropins(host, unit_name, matched_dropins, *, reader=None):
    """AC2: `systemctl show -p DropInPaths` stripped of `/run/*` equals `matched_dropins`."""
    rc, out, err = host.run(["systemctl", "show", "-p", "DropInPaths", unit_name])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl show failed for %s: %s" % (unit_name, err.strip()))
    try:
        paths = probe.parse_dropin_paths(out)
    except ValueError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", str(exc)) from exc
    persistent = sorted(path for path in paths if not path.startswith("/run/"))
    volatile = sorted(path for path in paths if path.startswith("/run/"))
    if persistent != sorted(str(item) for item in matched_dropins):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "DropInPaths of %s does not match the persistent evaluation" % unit_name,
        )
    read = reader or (lambda path: Path(str(path)).read_text(encoding="utf-8"))
    for path in volatile:
        try:
            text = read(path)
        except OSError as exc:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot read volatile drop-in %s" % path) from exc
        parsed = probe.parse_mount_dropin(text)
        keys = [key for key in MOUNT_OPTION_KEYS if key in parsed]
        if keys:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "volatile drop-in %s changes [Mount] %s" % (path, ",".join(keys)),
            )
    return {"unit": str(unit_name), "persistent": persistent, "volatile": volatile, "matched": len(persistent)}


def _fstab_fields(line):
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    fields = stripped.split()
    if len(fields) < 4 or len(fields) > 6:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab line is not 4-6 columns: %r" % stripped)
    return fields


def _rewrite_owned_fstab(text, owned_entries):
    """Swap only the `rw`/`ro` token of owned entries and keep every other byte.

    Duplicate owned mount points are refused. Foreign duplicates, including two
    swap lines, stay untouched. The original raw line is returned for restore.
    """
    owned_by_mount = {}
    for entry in owned_entries:
        mount = str(entry["mount_point"])
        if mount in owned_by_mount:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "duplicate owned mount point %s" % mount)
        owned_by_mount[mount] = entry
    originals = {}
    seen_owned = set()
    kept = []
    replaced = set()
    for raw in _split_keepends(text):
        body, ending = _line_body_and_ending(raw)
        fields = _fstab_fields(body)
        if not fields:
            kept.append(raw)
            continue
        mount_point = fields[1]
        if mount_point not in owned_by_mount:
            kept.append(raw)
            continue
        if mount_point in seen_owned:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "duplicate fstab entries for mount point %s" % mount_point,
            )
        seen_owned.add(mount_point)
        originals[mount_point] = body
        entry = owned_by_mount[mount_point]
        source = fstab_source(entry)
        if source and fields[0] != source:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "owned fstab source for %s is %s, not %s" % (mount_point, fields[0], source),
            )
        options = _swap_ro_token(fields[3])
        rebuilt = _replace_options_field(body, options)
        kept.append(rebuilt + ending)
        replaced.add(mount_point)
    for entry in owned_entries:
        mount = str(entry["mount_point"])
        if mount not in replaced:
            line = fstab_line_for(dict(entry, options=_swap_ro_token(entry.get("options", "ro"))))
            ending = "\n" if (not kept or kept[-1].endswith("\n") or text.endswith("\n") or not text) else "\n"
            if kept and not kept[-1].endswith(("\n", "\r")):
                kept[-1] = kept[-1] + "\n"
            kept.append(line + ending)
    rewritten = "".join(kept)
    if text.endswith("\n") and rewritten and not rewritten.endswith("\n"):
        rewritten += "\n"
    if not text and rewritten and not rewritten.endswith("\n"):
        rewritten += "\n"
    return rewritten, originals


def _owned_rows_of(text, owned_entries):
    """The complete rows Stage 1 is about to publish for its own mounts."""
    mounts = {str(entry["mount_point"]) for entry in owned_entries}
    rows = []
    for line in _split_keepends(text):
        fields = _fstab_fields(_line_body_and_ending(line)[0])
        if fields and fields[1] in mounts:
            rows.append({
                "source": fields[0], "mount_point": fields[1], "fs_type": fields[2], "options": fields[3],
            })
    if {row["mount_point"] for row in rows} != mounts:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the rendered fstab lacks an owned mount row")
    return rows


def _journal_fstab_originals(authority_root, document, originals, *, branch, path=None, owned=(), created=False):
    """Journal what a later unfreeze must undo, before the table is published.

    `original_lines` only ever holds fstab rows: the native branch records its
    drop-in paths under its own branch entry.
    """
    if authority_root is None or document is None:
        return document
    updated = dict(document)
    fstab = dict(updated.get("fstab") or {})
    if branch != "native":
        merged = dict(fstab.get("original_lines") or {})
        merged.update(dict(originals))
        fstab["original_lines"] = merged
        rows = {row["mount_point"]: row for row in fstab.get("owned_entries") or ()}
        rows.update({row["mount_point"]: dict(row) for row in owned})
        fstab["owned_entries"] = [rows[mount] for mount in sorted(rows)]
        fstab["created_by_mega2"] = bool(created or fstab.get("created_by_mega2"))
        fstab["path"] = str(path or fstab.get("path") or "")
    branches = dict(fstab.get("stage1_branches") or {})
    branches[branch] = {"original_lines": dict(originals)}
    fstab["stage1_branches"] = branches
    fstab["stage1_branch"] = branch
    updated["fstab"] = fstab
    write_pre_freeze_state(authority_root, updated)
    document.clear()
    document.update(updated)
    return document


def _journal_fstab_creation(authority_root, document, creation):
    """Durably record creation intent and the staged inode before publication."""
    if authority_root is None or document is None:
        return document
    updated = dict(document)
    fstab = dict(updated.get("fstab") or {})
    intent = dict(fstab.get("creation_intent") or {})
    intent.update(dict(creation))
    fstab["creation_intent"] = intent
    updated["fstab"] = fstab
    write_pre_freeze_state(authority_root, updated)
    document.clear()
    document.update(updated)
    return document


def _journal_native_dropins(authority_root, document, records, *, published=False):
    """Journal per-unit ownership and the first preimage before publication."""
    if authority_root is None or document is None:
        return document
    updated = dict(document)
    systemd = dict(updated.get("systemd") or {})
    dropins = dict(systemd.get("freeze_dropins") or {})
    for record in records:
        path = str(record["path"])
        prior = dropins.get(path)
        source = record
        if prior and record.get("preimage_sha256") == prior.get("sha256"):
            # A rerun sees the freeze's own drop-in; the first preimage stays.
            source = prior
        dropins[path] = {
            "unit": str(record["unit"]),
            "owned": True,
            "published": bool(published),
            "existed_before": bool(source.get("existed_before")),
            "preimage_sha256": source.get("preimage_sha256"),
            "preimage": source.get("preimage"),
            "sha256": record.get("sha256"),
            "dropin_dir": str(record.get("directory") or Path(path).parent),
            "dropin_dir_created_by_mega2": bool(
                record.get("created_directory") or (prior or {}).get("dropin_dir_created_by_mega2")
            ),
        }
    systemd["freeze_dropins"] = dropins
    updated["systemd"] = systemd
    write_pre_freeze_state(authority_root, updated)
    document.clear()
    document.update(updated)
    return document


def freeze_dropin_records(document):
    """Every drop-in the freeze owns: one per native unit, plus the single legacy record."""
    systemd = (document or {}).get("systemd") or {}
    dropins = systemd.get("freeze_dropins") or {}
    records = []
    for path in sorted(dropins):
        item = dropins[path]
        if item.get("owned") is not True or not item.get("unit") or not item.get("sha256"):
            raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "the drop-in record for %s is incomplete" % path)
        directory = str(item.get("dropin_dir") or Path(path).parent)
        records.append({
            "unit_name": item["unit"], "dropin_path": path, "dropin_dir": directory,
            "frozen_unit_sha256": item["sha256"],
            "dropin_written_by_mega2": item.get("published") is not False,
            "dropin_dir_created_by_mega2": bool(item.get("dropin_dir_created_by_mega2")),
            "systemd_dir": str(Path(directory).parent),
            "existed_before": bool(item.get("existed_before")),
            "preimage": item.get("preimage"), "preimage_sha256": item.get("preimage_sha256"),
        })
    legacy = systemd.get("dropin_path")
    if legacy and str(legacy) not in dropins:
        records.append({
            "unit_name": systemd.get("unit_name"), "dropin_path": str(legacy),
            "dropin_dir": systemd.get("dropin_dir") or str(Path(str(legacy)).parent),
            "frozen_unit_sha256": systemd.get("frozen_unit_sha256"),
            "dropin_written_by_mega2": bool(systemd.get("dropin_written_by_mega2", True)),
            "dropin_dir_created_by_mega2": bool(systemd.get("dropin_dir_created_by_mega2", False)),
            "systemd_dir": systemd.get("systemd_dir") or "/etc/systemd/system",
            "existed_before": False, "preimage": None, "preimage_sha256": None,
        })
    return records


def _dropin_is_preimage(record):
    path = Path(record["dropin_path"])
    return (
        record["existed_before"] and path.is_file() and not path.is_symlink()
        and file_digest(path) == record["preimage_sha256"]
    )


def _republish_dropin_preimage(record, *, host):
    """Put back the operator's own drop-in that the freeze replaced, then reload."""
    path = Path(record["dropin_path"])
    if not _dropin_is_preimage(record):
        payload = str(record["preimage"] or "").encode("utf-8", errors="surrogateescape")
        if hashlib.sha256(payload).hexdigest() != record["preimage_sha256"]:
            raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "the recorded preimage of %s is corrupt" % path)
        if os.path.lexists(str(path)):
            raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s reappeared" % path)
        staged = path.parent / (".%s.%s.tmp" % (path.name, secrets.token_hex(8)))
        fd = os.open(str(staged), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fchmod(handle.fileno(), 0o644)
                full_fsync(handle.fileno())
            os.replace(str(staged), str(path))
        finally:
            if os.path.lexists(str(staged)):
                os.unlink(str(staged))
        safe_fsync_dir(path.parent)
    rc, _out, err = host.run(["systemctl", "daemon-reload"])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl daemon-reload failed: %s" % str(err).strip())


def cleanup_recorded_dropins(authority_root, document, *, host, dir_sync=None, fsync_dir=mf.fsync_dir,
                             pending_sync_code="STORAGE_FENCE_UNPROVABLE"):
    """Remove every freeze drop-in and give back each preimage it replaced."""
    results = []
    for record in freeze_dropin_records(document):
        results.append(_cleanup_recorded_dropin(
            authority_root, document, record, host=host, dir_sync=dir_sync, fsync_dir=fsync_dir,
            pending_sync_code=pending_sync_code,
        ))
        _reload_freeze_document(authority_root, document)
    return results


def _cleanup_recorded_dropin(authority_root, document, record, *, host, dir_sync, fsync_dir, pending_sync_code):
    if _dropin_is_preimage(record):
        _republish_dropin_preimage(record, host=host)
        return {"dropin_path": record["dropin_path"], "unit_name": record["unit_name"],
                "phase": DROPIN_UNFREEZE_PHASES[-1], "removed": True, "preimage_restored": True}
    result = cleanup_freeze_dropin(
        authority_root, document,
        dropin_path=record["dropin_path"], dropin_dir=record["dropin_dir"],
        frozen_unit_sha256=record["frozen_unit_sha256"],
        dropin_written_by_mega2=record["dropin_written_by_mega2"],
        dropin_dir_created_by_mega2=record["dropin_dir_created_by_mega2"],
        systemd_dir=record["systemd_dir"], host=host, dir_sync=dir_sync, fsync_dir=fsync_dir,
        unit_name=record["unit_name"], pending_sync_code=pending_sync_code,
    )
    if record["existed_before"]:
        _republish_dropin_preimage(record, host=host)
        result["preimage_restored"] = True
    return result


def _read_locked_fstab(path, handle):
    if handle and handle.get("existed") and handle.get("fd") is not None:
        fd = handle["fd"]
        os.lseek(fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            chunks.append(block)
        return b"".join(chunks).decode("utf-8", errors="surrogateescape")
    target = Path(str(path))
    if not target.exists():
        return ""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(str(target), flags)
    try:
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            chunks.append(block)
    finally:
        os.close(fd)
    return b"".join(chunks).decode("utf-8", errors="surrogateescape")


def _system_layer_path(layers):
    chosen = probe.persistent_layers_only(layers)
    if len(chosen) > 1:
        return chosen[1]
    return probe.PERSISTENT_SYSTEMD_LAYERS[1]


def _native_unit_present(unit_name, layers):
    for layer in probe.persistent_layers_only(layers):
        presence = probe._unit_presence(Path(layer) / str(unit_name))
        if presence["state"] != "absent":
            return presence
    return {"state": "absent"}


def freeze_dropin_body(options):
    """The `[Mount]` body: every existing option preserved, with `ro`, never `rw`."""
    return "[Mount]\nOptions=%s\n" % _swap_ro_token(options)


def install_freeze_dropin(unit_name, *, layers=None, options="ro", lstat=os.lstat, before_publish=None):
    """Journal the preimage, then publish `99-mega2-freeze.conf` atomically.

    Publication is a same-directory temporary that is fully written, synced,
    replaced and directory-synced, so an I/O error never truncates the live
    drop-in. `before_publish` is called with the ownership and preimage record
    before the first byte is written.
    """
    unit = str(unit_name)
    directory = Path(_system_layer_path(layers)) / ("%s.d" % unit)
    created_dir = False
    try:
        info = lstat(str(directory))
    except FileNotFoundError:
        directory.mkdir(parents=True, exist_ok=True)
        created_dir = True
        info = lstat(str(directory))
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "drop-in directory %s is not a real directory" % directory)
    if created_dir:
        parent = os.open(str(directory.parent), os.O_RDONLY)
        try:
            full_fsync(parent)
        finally:
            os.close(parent)
    path = directory / FREEZE_DROPIN_NAME
    try:
        existing = lstat(str(path))
    except FileNotFoundError:
        existing = None
    if existing is not None and (stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode)):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "freeze drop-in %s is not a regular file" % path)
    preimage = path.read_bytes() if existing is not None else None
    payload = freeze_dropin_body(options).encode("utf-8")
    record = {
        "path": str(path),
        "unit": unit,
        "directory": str(directory),
        "sha256": hashlib.sha256(payload).hexdigest(),
        "options": _swap_ro_token(options),
        "preimage": None if preimage is None else preimage.decode("utf-8", errors="surrogateescape"),
        "preimage_sha256": None if preimage is None else hashlib.sha256(preimage).hexdigest(),
        "existed_before": existing is not None,
        "created_directory": created_dir,
    }
    if before_publish is not None:
        before_publish(dict(record))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    staged = None
    fd = None
    for _attempt in range(16):
        candidate = directory / (".%s.%s.tmp" % (FREEZE_DROPIN_NAME, secrets.token_hex(8)))
        try:
            fd = os.open(str(candidate), flags, 0o600)
        except FileExistsError:
            continue
        staged = candidate
        break
    if staged is None or fd is None:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot stage a unique freeze drop-in temp")
    published = False
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short write on the freeze drop-in temp")
            view = view[written:]
        full_fsync(fd)
        os.fchmod(fd, 0o644)
        os.close(fd)
        fd = None
        os.replace(str(staged), str(path))
        parent = os.open(str(directory), os.O_RDONLY)
        try:
            full_fsync(parent)
        finally:
            os.close(parent)
        published = True
    finally:
        if fd is not None:
            _close_quietly(fd)
        if not published:
            try:
                os.unlink(str(staged))
            except OSError:
                pass
    return record


def _show_unit_fields(host, unit_name):
    rc, out, err = host.run(["systemctl", "show", "-p", "LoadState", "-p", "FragmentPath", unit_name])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl show failed for %s: %s" % (unit_name, err.strip()))
    fields = {}
    for line in str(out or "").splitlines():
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        fields[key.strip()] = value.strip()
    if fields.get("LoadState") != "loaded":
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "unit %s LoadState is %r" % (unit_name, fields.get("LoadState")))
    if not fields.get("FragmentPath"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "unit %s has no FragmentPath" % unit_name)
    return fields


def _entry_unit(entry, unit_name=None):
    if entry.get("unit_name"):
        return str(entry["unit_name"])
    if unit_name and entry.get("_force_unit"):
        return str(unit_name)
    return systemd_mount_unit(entry["mount_point"])


def _native_current_evaluation(entry, unit, layers, extra_roots, reader):
    """The six persistent layers' effective definition of one native unit."""
    try:
        return probe.evaluate_persistent_systemd_mount(
            str(entry["mount_point"]), str(unit),
            fstab_entry={
                "What": fstab_source(entry),
                "Where": entry["mount_point"],
                "Type": entry.get("fs_type", "auto"),
                "Options": entry.get("options", "ro"),
            },
            layers=layers, extra_roots=extra_roots, reader=reader,
        )
    except ValueError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", str(exc)) from exc


def stage1_linux_native(owned_entries, *, host, layers=None, extra_roots=None, reader=None,
                        authority_root=None, document=None):
    """Stage 1 native branch: journal, publish atomically, then reconcile every unit."""
    planned = []
    for entry in owned_entries:
        unit = _entry_unit(entry)
        presence = _native_unit_present(unit, layers)
        if presence["state"] in ("mask", "empty", "unusable"):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "native unit %s is masked or unusable" % unit)
        planned.append((entry, unit))
    delivered = []
    originals = {}
    for entry, unit in planned:
        current = _native_current_evaluation(entry, unit, layers, extra_roots, reader)

        def journal(record, _mount=str(entry["mount_point"])):
            originals[_mount] = record["path"]
            _journal_native_dropins(authority_root, document, [record])
            _journal_fstab_originals(authority_root, document, originals, branch="native")

        installed = install_freeze_dropin(
            unit, layers=layers, options=current["persistent_options"], before_publish=journal,
        )
        _journal_native_dropins(authority_root, document, [installed], published=True)
        delivered.append({"unit": unit, "dropin": installed, "entry": entry})
    rc, _out, err = host.run(["systemctl", "daemon-reload"])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl daemon-reload failed: %s" % err.strip())
    reconciled = []
    for item in delivered:
        entry, unit = item["entry"], item["unit"]
        fields = _show_unit_fields(host, unit)
        evaluation = persistent_mount_ro_proof(
            entry["mount_point"], unit,
            fstab_entry={
                "What": fstab_source(entry),
                "Where": entry["mount_point"],
                "Type": entry.get("fs_type", "auto"),
                "Options": "ro",
            },
            layers=layers, extra_roots=extra_roots, reader=reader,
        )
        if evaluation.get("fragment") and str(fields["FragmentPath"]) != str(evaluation["fragment"]):
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "unit %s fragment %s is not the evaluated %s"
                % (unit, fields["FragmentPath"], evaluation["fragment"]),
            )
        matched = list(evaluation["matched_dropins"])
        if item["dropin"]["path"] not in matched:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "the installed freeze drop-in %s is absent from the persistent evaluation"
                % item["dropin"]["path"],
            )
        reconciled.append(reconcile_systemd_dropins(host, unit, matched, reader=reader))
    return {"branch": "native", "units": [{"unit": item["unit"], "dropin": item["dropin"]} for item in delivered],
            "reconciled": reconciled, "original_lines": originals, "ok": True}


def stage1_linux_fstab(fstab_path, owned_entries, *, host, unit_name=None, layers=None, extra_roots=None,
                       reader=None, lstat=os.lstat, systemd=True, authority_root=None, document=None,
                       lock_handle=None):
    """Stage 1: native drop-in when a persistent unit exists, otherwise locked fstab.

    `unit_name` pins the derived unit of a single owned entry; it is refused
    when the plan carries more than one entry.
    """
    if unit_name and len(owned_entries) > 1:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "unit_name can only pin the unit of a single owned entry",
        )
    native_entries = []
    fstab_entries = []
    for entry in owned_entries:
        unit = str(unit_name) if unit_name else entry.get("unit_name") or systemd_mount_unit(entry["mount_point"])
        if systemd and _native_unit_present(unit, layers)["state"] != "absent":
            native_entries.append(dict(entry, unit_name=unit))
        else:
            fstab_entries.append(dict(entry, unit_name=unit))
    native = None
    if native_entries:
        native = stage1_linux_native(
            native_entries, host=host, layers=layers, extra_roots=extra_roots, reader=reader,
            authority_root=authority_root, document=document,
        )
    if not fstab_entries:
        return native
    path = Path(str(fstab_path))
    owned_lock = False
    handle = lock_handle
    committed = None
    try:
        if path.exists() or path.is_symlink():
            info = lstat(str(path))
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not a regular fstab file" % path)
            if handle is None:
                handle = acquire_darwin_fstab_lock(str(path), lstat=lstat)
                owned_lock = True
            verify_darwin_fstab_lock(handle, path=str(path), lstat=lstat)
        # Snapshot the fstab identity before it is read, so a change between
        # the read and the commit is refused instead of overwritten.
        identity = _fstab_identity(path, lstat=lstat) if path.is_file() else None
        current = _read_locked_fstab(path, handle)
        text, originals = _rewrite_owned_fstab(current, fstab_entries)
        existed_before = path.exists()
        created = not existed_before
        if created:
            # `render_fstab` validates and normalizes the new rows before
            # `os.link` can publish them.
            text = render_fstab(fstab_entries)
        _journal_fstab_originals(
            authority_root, document, originals, branch="fstab",
            path=path, owned=_owned_rows_of(text, fstab_entries), created=created,
        )

        def record_stage(stage):
            _journal_fstab_creation(authority_root, document, {
                "path": str(path),
                "created_by_mega2": created,
                "existed_before": existed_before,
                "staged": stage.get("staged"),
                "staged_dev": stage.get("dev"),
                "staged_ino": stage.get("ino"),
                "operation": stage.get("operation"),
                "sha256": stage.get("sha256"),
                "original_lines": originals,
            })
        committed = commit_fstab_once(
            path, text, existed_before=existed_before, created_by_mega2=created,
            lock_handle=handle, lstat=lstat, on_stage=record_stage,
            expected_identity=identity if existed_before else None,
        )
        operation = committed["operation"]
        validate_committed_darwin_fstab(committed, fstab_entries, lstat=lstat)
        committed = None
        rc, out, err = host.run(["findmnt", "--fstab", "--verify"])
        if rc != 0:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "findmnt --fstab --verify refused: %s" % err.strip())
        reconciled = []
        if systemd:
            rc, _out, err = host.run(["systemctl", "daemon-reload"])
            if rc != 0:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl daemon-reload failed: %s" % err.strip())
            for entry in fstab_entries:
                unit = entry["unit_name"]
                evaluation = persistent_mount_ro_proof(
                    entry["mount_point"], unit,
                    fstab_entry={"What": fstab_source(entry), "Where": entry["mount_point"],
                                 "Type": entry.get("fs_type", "auto"), "Options": "ro"},
                    layers=layers, extra_roots=extra_roots, reader=reader,
                )
                reconciled.append(reconcile_systemd_dropins(host, unit, evaluation["matched_dropins"], reader=reader))
        result = {
            "fstab": str(path),
            "operation": operation,
            "reconciled": reconciled[-1] if len(reconciled) == 1 else reconciled,
            "reconciled_units": reconciled,
            "original_lines": originals,
            "branch": "fstab",
            "native": native,
            "ok": True,
        }
        return result
    finally:
        _close_committed(committed)
        if owned_lock and handle is not None:
            release_darwin_fstab_lock(handle)


def _require_class_a_fstab(document, path, *, lstat=os.lstat):
    """The table Stage 1 rewrites must be the exact file Class A recorded."""
    recorded = (document or {}).get("fstab") or {}
    if "existed" not in recorded:
        return
    observed = probe_fstab_existence(str(path), lstat=lstat)
    drift = []
    if bool(observed.get("existed")) != bool(recorded.get("existed")):
        drift.append("existed")
    elif observed.get("existed"):
        drift = [key for key in ("dev", "ino", "mode", "size") if observed.get(key) != recorded.get(key)]
        if recorded.get("sha256") and file_digest(path) != recorded["sha256"]:
            drift.append("sha256")
    if drift:
        raise MigrateError(
            FSTAB_ENTRY_CONFLICT, "%s changed since Class A: %s" % (path, ",".join(drift)),
        )


def stage1_darwin_fstab(fstab_path, groups, *, host, phase1_complete, lock_handle=None, lstat=os.lstat,
                        authority_root=None, document=None, fullfsync=full_fsync):
    """Darwin Stage 1: every group finished Phase 1, one locked commit, full validation."""
    if not phase1_complete:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Darwin Stage 1 requires every group's Phase 1")
    planned = list(groups or ())
    if not planned:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Darwin Stage 1 has no planned mount group")
    owned = []
    for group in planned:
        entries = group.get("fstab_entries") or group.get("owned") or [group]
        for entry in entries:
            if not entry.get("mount_point"):
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "a Darwin group has no mount point")
            owned.append(entry)
    darwin_vifs_precheck(host)
    path = Path(str(fstab_path))
    owned_lock = False
    handle = lock_handle
    committed = None
    try:
        if handle is None:
            handle = acquire_darwin_fstab_lock(str(path), lstat=lstat)
            owned_lock = True
        if handle.get("existed"):
            verify_darwin_fstab_lock(handle, path=str(path), lstat=lstat)
        _require_class_a_fstab(document, path, lstat=lstat)
        current = _read_locked_fstab(path, handle)
        created = not path.exists()
        if created:
            # `render_fstab` validates and normalizes every owned row before
            # `os.link` can publish a writable table.
            text = render_fstab(owned, created_by_mega2=True)
            originals = {}
        else:
            text, originals = _rewrite_owned_fstab(current, owned)
        _journal_fstab_originals(
            authority_root, document, originals, branch="darwin",
            path=path, owned=_owned_rows_of(text, owned), created=created,
        )
        _journal_fstab_creation(authority_root, document, {
            "path": str(path),
            "created_by_mega2": created,
            "existed_before": not created,
            "original_lines": originals,
            "entries": [
                {"mount_point": str(entry["mount_point"]), "source": fstab_source(entry),
                 "options": _swap_ro_token(entry.get("options", "ro"))}
                for entry in owned
            ],
        })

        def record_stage(stage):
            _journal_fstab_creation(authority_root, document, {
                "staged": stage.get("staged"),
                "staged_dev": stage.get("dev"),
                "staged_ino": stage.get("ino"),
                "operation": stage.get("operation"),
                "sha256": stage.get("sha256"),
                "dev": stage.get("dev"),
                "ino": stage.get("ino"),
                "committed": bool(stage.get("committed")),
            })

        committed = commit_fstab_once(
            path, text, existed_before=path.exists(), created_by_mega2=created,
            lock_handle=handle, lstat=lstat, on_stage=record_stage, fullfsync=fullfsync,
        )
        identity = {"dev": committed["dev"], "ino": committed["ino"], "created_by_mega2": created}
        # Commit progress is durable even when the validation below refuses.
        _journal_fstab_creation(authority_root, document, {
            "dev": committed["dev"], "ino": committed["ino"],
            "committed": True, "operation": committed["operation"],
        })
        validated = validate_committed_darwin_fstab(committed, owned, lstat=lstat)
        committed = None
        return {
            "fstab": str(path),
            "operation": "link" if created else "replace",
            "validated": validated,
            "identity": identity,
            "original_lines": originals,
            "groups": len(planned),
            "ok": True,
        }
    finally:
        _close_committed(committed)
        if owned_lock and handle is not None:
            release_darwin_fstab_lock(handle)


def mount_is_readonly(mp, *, statvfs=os.statvfs, flag=None):
    flag = getattr(os, "ST_RDONLY", 1) if flag is None else flag
    return bool(statvfs(str(mp)).f_flag & flag)


def remount_group_ro(mp, *, system="Linux", host, statvfs=os.statvfs):
    """Stage 2: remount the group `ro` and prove `ST_RDONLY != 0`."""
    if system == "Darwin":
        rc, out, err = host.run(["/sbin/mount", "-u", "-o", "rdonly", str(mp)])
    else:
        rc, out, err = host.run(["mount", "-o", "remount,ro", str(mp)])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "remount ro failed for %s: %s" % (mp, err.strip()))
    if not mount_is_readonly(mp, statvfs=statvfs):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not ST_RDONLY after the remount" % mp)
    return {"mount_point": str(mp), "st_rdonly": True}


def lvm_group_verify(lvm, *, host):
    """Read-only LVM evidence: `lvs lv_attr` and `blockdev --getro`, never `lvchange`."""
    lv = (lvm or {}).get("lv_path")
    if not lv:
        return None
    rc, out, err = host.run(["lvs", "--noheadings", "-o", "lv_attr", lv])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lvs lv_attr failed for %s: %s" % (lv, err.strip()))
    fields = (out or "").split()
    if len(fields) != 1:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lvs lv_attr for %s is ambiguous" % lv)
    attr = fields[0]
    if len(attr) < 2 or attr[1] != "r":
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "logical volume %s is not read-only" % lv)
    rc, out, err = host.run(["blockdev", "--getro", lv])
    if rc != 0 or (out or "").strip() != "1":
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "blockdev --getro %s did not report 1" % lv)
    return {"lv_path": lv, "lv_attr": attr, "getro": 1}


def lvm_group_read_only(lvm, *, host):
    """Stage 2: `lvchange --permission r`, then prove `lv_attr` and `blockdev --getro == 1`."""
    lv = (lvm or {}).get("lv_path")
    if not lv:
        return None
    rc, out, err = host.run(["lvchange", "--permission", "r", lv])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lvchange --permission r failed: %s" % err.strip())
    return lvm_group_verify(lvm, host=host)


def _sync_authority_dir(authority_root, dir_sync):
    if dir_sync is not None:
        dir_sync(str(authority_root))


def record_freezing_failed(authority_root, document, stage, *, dir_sync=None):
    """AC4: persist `freezing_failed` with its failed stage and cleared completion flags."""
    updated = dict(document)
    updated["stage"] = "freezing_failed"
    updated["failed_stage"] = stage
    updated["frozen"] = False
    updated["stage1"] = {"complete": False}
    updated["stage2"] = {"complete": False}
    write_pre_freeze_state(authority_root, updated)
    # An older proof must never outlive a failed freeze of this transaction.
    stale = Path(str(authority_root)) / STORAGE_FENCE_VERIFIED_NAME
    try:
        os.unlink(str(stale))
    except FileNotFoundError:
        pass
    _sync_authority_dir(authority_root, dir_sync)
    document.clear()
    document.update(updated)
    return updated


def _require_phase1_record(document):
    """Stage 1+2 may only start from the persisted Phase 1 record of this transaction."""
    tx_id = str((document or {}).get("tx_id") or "")
    if not tx_id:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 1+2 require a Phase 1 transaction id")
    if str((document or {}).get("stage") or "") != "phase1":
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "Stage 1+2 require the Phase 1 record, not %r" % (document or {}).get("stage"),
        )
    return document


def _stage_evidence_ok(result):
    """Explicit success, including every per-group result a stage reports."""
    if not isinstance(result, dict) or result.get("ok") is not True:
        return False
    if result.get("st_rdonly") is False:
        return False
    for key in ("groups", "mounts", "units", "reconciled_units"):
        values = result.get(key)
        if not isinstance(values, (list, tuple)):
            continue
        for item in values:
            if not isinstance(item, dict):
                continue
            if item.get("ok") is False or item.get("st_rdonly") is False:
                return False
            if "st_rdonly" in item and item.get("st_rdonly") is not True:
                return False
    return True


def require_stage2_coverage(document, result):
    """Stage 2 evidence must name every planned mount as `ST_RDONLY`, and only recorded LVs."""
    planned = {str(mount) for mount in (document or {}).get("mount_groups") or {}}
    if not planned:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 2 has no planned mount group to prove")
    proven = set()
    for key in ("groups", "mounts"):
        for item in result.get(key) or ():
            if isinstance(item, dict) and item.get("st_rdonly") is True:
                proven.add(str(item.get("mount_point") or item.get("mount") or ""))
    if result.get("st_rdonly") is True and result.get("mount_point"):
        proven.add(str(result["mount_point"]))
    missing = sorted(planned - proven)
    if missing:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "Stage 2 did not prove ST_RDONLY for %s" % ",".join(missing),
        )
    evidence = result.get("lvm") or {}
    if not isinstance(evidence, dict):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 2 LVM evidence is not a mapping")
    if evidence.get("lv_path"):
        used = [(evidence.get("mount_point"), evidence)]
    else:
        used = list(evidence.items())
    recorded = {item["lv_path"] for item in lvm_volumes(document)}
    seen = set()
    for mount, item in used:
        if not isinstance(item, dict) or not item.get("lv_path"):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 2 LVM evidence for %s names no volume" % mount)
        lv = str(item["lv_path"])
        if mount not in (None, "") and str(mount) not in planned:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 2 LVM evidence names unplanned mount %s" % mount)
        attr, getro = str(item.get("lv_attr") or ""), item.get("getro")
        if len(attr) < 2 or attr[1] != "r" or type(getro) is not int or getro != 1:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "Stage 2 did not read %s back as read-only (lv_attr=%s getro=%s)" % (lv, attr, getro),
            )
        seen.add(lv)
    stray = sorted(seen - recorded)
    if stray:
        raise MigrateError(
            "FREEZE_RECOVERY_INCOMPLETE", "Stage 2 switched unrecorded logical volumes: %s" % ",".join(stray),
        )
    unproven = sorted(recorded - seen)
    if unproven:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "Stage 2 carries no read-only evidence for %s" % ",".join(unproven),
        )
    for mount, wanted in _stage3_expected(document).items():
        # The mapping Stage 3 will demand is settled here, while a failure is still a Stage 2 failure.
        if isinstance(wanted.get("lvm"), dict) and wanted["lvm"].get("lv_path"):
            _stage3_lvm_evidence({"stage2": {"detail": result}}, mount, wanted["lvm"])


def _freeze_failure_identity(document):
    fstab = (document or {}).get("fstab") or {}
    intent = fstab.get("creation_intent")
    return dict(intent) if isinstance(intent, dict) and intent else None


def deliver_stages(*, authority_root, document, stage1, stage2, dir_sync=None):
    """AC4: Stage 1 then Stage 2; any failure becomes a persisted `freezing_failed`.

    Entry requires the Phase 1 record and durably clears both completion flags,
    so a rerun can never inherit an older `stage2`/`complete` from disk. Every
    failure, including an interrupt, is recorded before it is surfaced.
    """
    try:
        _require_phase1_record(document)
        document["stage1"] = {"complete": False}
        document["stage2"] = {"complete": False}
        document["stage"] = "stage1"
        write_pre_freeze_state(authority_root, document)
        _sync_authority_dir(authority_root, dir_sync)
        first = stage1()
        if not _stage_evidence_ok(first):
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "Stage 1 returned incomplete or negative evidence",
            )
        document["stage1"] = {"complete": True, "detail": first}
        document["stage"] = "stage1"
        write_pre_freeze_state(authority_root, document)
        _sync_authority_dir(authority_root, dir_sync)
    except BaseException as exc:
        error = _as_migrate_error(exc)
        failed = record_freezing_failed(authority_root, document, "stage1:%s" % error.code, dir_sync=dir_sync)
        if not isinstance(exc, Exception):
            raise
        return {"ok": False, "failed_stage": "stage1", "code": error.code, "document": failed,
                "identity": _freeze_failure_identity(failed)}
    try:
        second = stage2()
        if not _stage_evidence_ok(second):
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "Stage 2 returned incomplete or negative evidence",
            )
        require_stage2_coverage(document, second)
        document["stage2"] = {"complete": True, "detail": second}
        document["stage"] = "stage2"
        write_pre_freeze_state(authority_root, document)
        _sync_authority_dir(authority_root, dir_sync)
    except BaseException as exc:
        error = _as_migrate_error(exc)
        failed = record_freezing_failed(authority_root, document, "stage2:%s" % error.code, dir_sync=dir_sync)
        if not isinstance(exc, Exception):
            raise
        return {"ok": False, "failed_stage": "stage2", "code": error.code, "document": failed,
                "identity": _freeze_failure_identity(failed)}
    return {"ok": True, "stage1": first, "stage2": second, "document": document}


def _as_migrate_error(exc):
    if isinstance(exc, MigrateError):
        return exc
    return MigrateError("STORAGE_FENCE_UNPROVABLE", "%s: %s" % (type(exc).__name__, exc))


def _stage3_expected(persisted):
    """The persisted transaction's required mount set and its per-mount identities."""
    expected = {}
    recorded = persisted.get("mount_groups")
    if isinstance(recorded, dict):
        for key, value in recorded.items():
            if isinstance(value, dict):
                expected[str(key)] = dict(value, mount_point=value.get("mount_point") or str(key))
            else:
                expected[str(key)] = {"mount_point": str(key), "binds": value}
    for source in (persisted.get("stage3_groups"), (persisted.get("fstab") or {}).get("groups")):
        if isinstance(source, dict):
            for key, value in source.items():
                if isinstance(value, dict):
                    merged = dict(expected.get(str(key)) or {})
                    merged.update(dict(value))
                    merged["mount_point"] = str(value.get("mount_point") or key)
                    expected[str(key)] = merged
        elif isinstance(source, (list, tuple)):
            for value in source:
                if isinstance(value, dict) and value.get("mount_point"):
                    key = str(value["mount_point"])
                    merged = dict(expected.get(key) or {})
                    merged.update(dict(value))
                    expected[key] = merged
    if not expected:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the persisted freeze record has no planned mount group")
    return expected


def _stage3_groups(document, groups):
    """The required groups, derived from the persisted transaction and exactly matched.

    A caller-supplied group list must be a materialized, non-empty, duplicate
    free sequence that covers exactly the persisted mount set, and any supplied
    `source`, `backend` or `unit_name` must equal the persisted identity.
    """
    expected = _stage3_expected(document)
    if groups is None:
        return [dict(expected[key]) for key in sorted(expected)]
    if isinstance(groups, (str, bytes)) or not isinstance(groups, (list, tuple, set, frozenset)):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "Stage 3 requires a materialized mount group list",
        )
    supplied = list(groups)
    if not supplied:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 requires every planned mount group")
    seen = set()
    resolved = []
    for group in supplied:
        if not isinstance(group, dict):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "a Stage 3 group is not a mapping")
        mount = str(group.get("mount_point") or "")
        if not mount:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "a Stage 3 group has no mount point")
        if mount in seen:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 group %s is supplied twice" % mount)
        seen.add(mount)
        if mount not in expected:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "Stage 3 group %s is not a planned mount group" % mount,
            )
        wanted = expected[mount]
        for field in ("source", "backend", "unit_name"):
            offered = group.get(field)
            recorded = wanted.get(field)
            if offered and recorded and str(offered) != str(recorded):
                raise MigrateError(
                    "STORAGE_FENCE_UNPROVABLE",
                    "Stage 3 %s for %s is %s, the persisted record says %s"
                    % (field, mount, offered, recorded),
                )
        merged = dict(wanted)
        merged.update(group)
        resolved.append((mount, merged))
    if seen != set(expected):
        missing = sorted(set(expected) - seen)
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "Stage 3 must prove every planned mount group, missing: %s" % ",".join(missing),
        )
    by_mount = dict(resolved)
    return [by_mount[key] for key in sorted(expected)]


def _fresh_live_options(host, unit_name):
    if host is None or not unit_name:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 requires a fresh host Options read")
    rc, out, err = host.run(["systemctl", "show", "-p", "Options", unit_name])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl show Options failed: %s" % err.strip())
    text = str(out or "").strip()
    if text.startswith("Options="):
        text = text.split("=", 1)[1]
    return text


def _linux_fstab_row_for(mount, group, *, fstab_path):
    """The real, unique owned fstab row of a Linux mount with no native unit."""
    target = fstab_path or group.get("fstab_path")
    if not target:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "Linux Stage 3 requires the real fstab path when no native unit exists",
        )
    path = Path(str(target))
    if not path.is_file():
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Linux Stage 3 cannot read fstab %s" % path)
    rows = []
    for line in path.read_text(encoding="utf-8", errors="surrogateescape").splitlines():
        fields = _fstab_fields(line)
        if fields and fields[1] == str(mount):
            rows.append(fields)
    if len(rows) != 1:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Linux fstab has no unique owned row for %s" % mount)
    source = fstab_source(group) or group.get("source")
    if source and str(rows[0][0]) != str(source):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "Linux fstab What for %s is %s, the planned source is %s" % (mount, rows[0][0], source),
        )
    return {"What": rows[0][0], "Where": rows[0][1], "Type": rows[0][2], "Options": rows[0][3]}


def _stage3_lvm_evidence(persisted, mount, lvm):
    """The persisted Stage 2 LV evidence for this exact mount and logical volume."""
    lv = str((lvm or {}).get("lv_path") or "")
    if not lv:
        return None
    detail = (persisted.get("stage2") or {}).get("detail") or {}
    evidence = detail.get("lvm")
    if not isinstance(evidence, dict):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "Stage 2 persisted no LVM evidence for %s" % mount,
        )
    record = None
    if isinstance(evidence.get(mount), dict):
        record = evidence[mount]
    elif str(evidence.get("lv_path") or "") == lv and str(evidence.get("mount_point") or mount) == str(mount):
        record = evidence
    if not isinstance(record, dict):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "Stage 2 persisted no LVM evidence for %s" % mount,
        )
    if str(record.get("lv_path") or "") != lv:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "Stage 2 LV evidence is for %s, not %s" % (record.get("lv_path"), lv),
        )
    attr = str(record.get("lv_attr") or "")
    if len(attr) < 2 or attr[1] != "r":
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 2 LV %s is not read-only" % lv)
    if int(record.get("getro") or 0) != 1:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 2 LV %s did not report getro=1" % lv)
    return dict(record)


def run_stage3(*, authority_root, document, unit_name=None, frozen_proof=None, host=None,
               groups=None, system="Linux", layers=None, extra_roots=None, reader=None, statvfs=os.statvfs,
               fstab_path=None, systemd=True, lvm_host=None, frozen_sources=None):
    """AC5/AC6: Stage 3 runs only after a persisted Stage 2 and proves every backend.

    `frozen_sources` carries the `collect_frozen_sources` drivers. Without them
    the mounts are proven but the record cannot authorize a cutover.
    """
    path = freeze_state_path(authority_root)
    if not path.is_file():
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 requires the persisted freeze state")
    persisted = read_pre_freeze_state(authority_root)
    if persisted.get("stage") != "stage2":
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 requires persisted stage2, not %r" % persisted.get("stage"))
    if persisted.get("failed_stage"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 refuses a failed freeze record")
    if not (persisted.get("stage1") or {}).get("complete") or not (persisted.get("stage2") or {}).get("complete"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 requires completed Stage 1 and Stage 2 on disk")
    if not persisted.get("tx_id"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the persisted freeze record has no tx_id")
    if document and document.get("tx_id") and str(persisted.get("tx_id")) != str(document.get("tx_id")):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 freeze transaction does not match")
    if frozen_proof is False:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Stage 3 requires frozen backend evidence")
    planned = _stage3_groups(persisted, groups)
    proofs = []
    for group in planned:
        mount = str(group.get("mount_point") or "")
        if not mount:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "a Stage 3 group has no mount point")
        backend = group.get("backend") or ("darwin" if system == "Darwin" else "linux")
        if backend == "darwin" or system == "Darwin":
            target = fstab_path or group.get("fstab_path") or DARWIN_FSTAB_PATH
            text = Path(str(target)).read_text(encoding="utf-8") if Path(str(target)).is_file() else ""
            source = fstab_source(group) or group.get("source")
            rows = []
            for line in text.splitlines():
                fields = _fstab_fields(line)
                if fields and fields[1] == mount:
                    rows.append(fields)
            if len(rows) != 1 or (source and rows[0][0] != source):
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Darwin fstab is not uniquely ro for %s" % mount)
            options = rows[0][3].split(",")
            if "ro" not in options or "rw" in options:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "Darwin fstab for %s is not ro" % mount)
            if not mount_is_readonly(mount, statvfs=statvfs):
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not ST_RDONLY" % mount)
            proofs.append({"mount_point": mount, "backend": "darwin", "options": rows[0][3]})
            continue
        unit = group.get("unit_name") or unit_name or systemd_mount_unit(mount)
        native = bool(systemd) and _native_unit_present(unit, layers)["state"] != "absent"
        fstab_entry = group.get("fstab_entry") if native else None
        if not native:
            fstab_entry = _linux_fstab_row_for(mount, group, fstab_path=fstab_path)
        evaluation = persistent_mount_ro_proof(
            mount, unit, fstab_entry=fstab_entry,
            layers=layers, extra_roots=extra_roots, reader=reader,
        )
        if systemd:
            live = _fresh_live_options(host, unit)
            live_tokens = [part.strip() for part in live.split(",") if part.strip()]
            if "ro" not in live_tokens or "rw" in live_tokens:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the live systemd Options are not ro: %r" % live)
        else:
            live = str(fstab_entry["Options"])
            live_tokens = [part.strip() for part in live.split(",") if part.strip()]
            if "ro" not in live_tokens or "rw" in live_tokens:
                raise MigrateError(
                    "STORAGE_FENCE_UNPROVABLE", "the persistent fstab options are not ro: %r" % live,
                )
        if not mount_is_readonly(mount, statvfs=statvfs):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not ST_RDONLY" % mount)
        lvm_record = _stage3_lvm_evidence(persisted, mount, group.get("lvm"))
        if lvm_record and lvm_host is not None:
            # Re-read only, never mutate: `lvs` and `blockdev`, not `lvchange`.
            lvm_group_verify({"lv_path": lvm_record["lv_path"]}, host=lvm_host)
        proof = {
            "mount_point": mount,
            "backend": "linux",
            "unit": unit,
            "persistent_options": evaluation["persistent_options"],
            "live_options": live,
            "matched_dropins": list(evaluation["matched_dropins"]),
        }
        if lvm_record:
            proof["lvm"] = lvm_record
        proofs.append(proof)
    proof = {
        "schema": STORAGE_FENCE_SCHEMA,
        "tx_id": persisted.get("tx_id"),
        "groups": proofs,
        "stage2": persisted.get("stage2"),
        "frozen": True,
        "storage_fence_verified": True,
        "issued_at": br.utc_now(),
    }
    if frozen_sources is not None:
        proof["frozen_sources"] = collect_frozen_sources(persisted, **dict(frozen_sources))
    out = Path(str(authority_root)) / STORAGE_FENCE_VERIFIED_NAME
    br.write_private_file(out, json.dumps(proof, indent=2, sort_keys=True) + "\n", mode=0o600)
    return {"path": str(out), "storage_fence_verified": True, "groups": proofs}


def read_storage_fence_verified(authority_root, *, tx_id=None):
    path = Path(str(authority_root)) / STORAGE_FENCE_VERIFIED_NAME
    if not path.is_file():
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "no %s proof under the authority root" % STORAGE_FENCE_VERIFIED_NAME)
    proof = json.loads(path.read_text(encoding="utf-8"))
    if proof.get("storage_fence_verified") is not True:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the storage fence proof is not verified")
    if tx_id is not None and str(proof.get("tx_id") or "") != str(tx_id):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "the storage fence proof is for %r, not %r" % (proof.get("tx_id"), tx_id),
        )
    return proof



FSTAB_ENTRY_CONFLICT = "FSTAB_ENTRY_CONFLICT"


APPLE_HEADER_MARKER = "Warning - this file should only be modified with vifs(8)"


APPLE_HEADER_LINES = frozenset(APPLE_VIFS_HEADER) | frozenset((
    "#",
    "# Warning - this file should only be modified with vifs(8)",
    "#",
))


CLASS_B_CHALLENGE_STATES = frozenset(("freezing_failed", "cutover-frozen"))


CLASS_B_BARRIER_CODES = frozenset(("MANIFEST_DIR_SYNC_REQUIRED", "RESIDUAL_FENCE_STATE"))


def _blocked(message):
    raise MigrateError("AUTHORITY_STATE_BLOCKED", message)


def _load_unfreeze_manifest(manifest_path):
    """A missing, corrupt or invalid manifest is a refusal, never an empty grant."""
    raw_path = Path(str(manifest_path))
    if raw_path.is_file() and not raw_path.is_symlink():
        try:
            raw = json.loads(raw_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            raw = None
        if isinstance(raw, dict) and "active_grant" not in raw:
            # Unknown grant state blocks before the strict loader calls it corrupt.
            _blocked("manifest grant state is unknown")
    try:
        manifest = mf.load_manifest(manifest_path)
    except Exception as exc:
        code = getattr(exc, "code", None) or "MANIFEST_CORRUPT"
        raise MigrateError(code, "manifest cannot be loaded: %s" % exc) from exc
    if not isinstance(manifest, dict):
        raise MigrateError("MANIFEST_CORRUPT", "manifest is missing or unreadable")
    if "active_grant" not in manifest:
        _blocked("manifest grant state is unknown")
    return manifest


def _grant_is_null(manifest):
    return manifest.get("active_grant") is None


def _authority_root_matches(manifest, authority_root):
    if authority_root is None:
        return True
    recorded = manifest.get("authority_root")
    if not recorded:
        return False
    return Path(str(recorded)).expanduser().resolve() == Path(str(authority_root)).expanduser().resolve()


def _resolve_authority_root(manifest, authority_root, manifest_path):
    """One consistent root: the caller's, else the manifest's, else its directory."""
    if authority_root is not None:
        return str(authority_root)
    recorded = (manifest or {}).get("authority_root")
    if recorded:
        return str(recorded)
    return str(Path(str(manifest_path)).parent)


def _freeze_intent(manifest):
    intent = (manifest or {}).get("freeze_intent")
    return intent if isinstance(intent, dict) else {}


def _record_matches_deployment(state, manifest, authority_root):
    """The freeze record must belong to this deployment and this transaction."""
    if state.get("project") != manifest.get("project"):
        return False
    if not _authority_root_matches(manifest, authority_root):
        return False
    for key in ("deployment_id", "generation"):
        if key in state and manifest.get(key) not in (None, ""):
            if state.get(key) != manifest.get(key):
                return False
    intent = _freeze_intent(manifest)
    state_tx = str(state.get("tx_id") or "")
    manifest_tx = str(manifest.get("tx_id") or "")
    intent_tx = str(intent.get("tx_id") or "")
    if manifest_tx and intent_tx and manifest_tx != intent_tx:
        return False
    recorded_tx = {value for value in (manifest_tx, intent_tx) if value}
    if state_tx and recorded_tx and state_tx not in recorded_tx:
        return False
    sequences = []
    for source in (state.get("freeze_seq"), manifest.get("freeze_seq"), intent.get("freeze_seq")):
        if source is not None:
            sequences.append(int(source))
    if len(set(sequences)) > 1:
        return False
    if state.get("authority_root") and authority_root is not None:
        if Path(str(state["authority_root"])).expanduser().resolve() != Path(str(authority_root)).expanduser().resolve():
            return False
    return True


def _class_b_record(authority_root, manifest):
    """The Class B `freezing_failed` record that may reopen this deployment, else `None`."""
    if authority_root is None:
        _blocked("an unknown authority root cannot admit a Class B recovery")
    if not freeze_state_path(authority_root).is_file():
        return None
    state = read_pre_freeze_state(authority_root)
    if state.get("stage") != "freezing_failed":
        return None
    if not _record_matches_deployment(state, manifest, authority_root):
        _blocked("the failed freeze record belongs to another deployment")
    if str(manifest.get("challenge_state") or "") not in CLASS_B_CHALLENGE_STATES:
        _blocked("a stale freeze record cannot reopen this deployment")
    return state


def unfreeze_authority(manifest_path, authority_root=None, supplied_revoke_commit=None, docker=None):
    """The `migrate_unfreeze` gate: a granted or unknown freeze stays locked.

    The independent write barriers (`MANIFEST_DIR_SYNC_REQUIRED` and
    `RESIDUAL_FENCE_STATE`) run before any success. A Class B
    `freezing_failed` record is admitted only as a narrow state exception to
    the generic gate's challenge-state refusal.
    """
    manifest = _load_unfreeze_manifest(manifest_path)
    root = _resolve_authority_root(manifest, authority_root, manifest_path)
    if not _grant_is_null(manifest):
        _blocked("an active or unknown grant keeps the freeze locked")
    if not _authority_root_matches(manifest, root):
        _blocked("manifest authority_root does not match this deployment")
    info = mf.inspect_local_write_authority(
        manifest_path,
        MIGRATE_UNFREEZE_OP,
        read_only=True,
        authority_root=root,
        supplied_revoke_commit=supplied_revoke_commit,
        docker=docker,
    )
    error = info.get("error") or {}
    code = error.get("code") or "WRITE_AUTHORITY_REFUSED"
    if not info.get("allowed") and code in CLASS_B_BARRIER_CODES:
        raise MigrateError(code, error.get("message") or "write authority refused %s" % MIGRATE_UNFREEZE_OP)
    # The Class B record, when present, must belong to this deployment and
    # transaction before it may be used for anything.
    record = _class_b_record(root, manifest)
    if info.get("allowed"):
        return info
    if record is not None:
        return {"allowed": True, "state": "freezing_failed", "manifest": manifest, "record": record}
    if manifest.get("challenge_state") == "freezing_failed" and _grant_is_null(manifest):
        return {"allowed": True, "state": "freezing_failed", "manifest": manifest}
    raise MigrateError(
        code, error.get("message") or "write authority refused %s" % MIGRATE_UNFREEZE_OP,
    )


def _exact_tokens(out, label, count):
    lines = [line for line in str(out or "").splitlines() if line.strip()]
    if len(lines) != 1:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "%s must return exactly one record, got %d" % (label, len(lines)),
        )
    fields = lines[0].split()
    if len(fields) != count:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "%s must return exactly %d tokens, got %d" % (label, count, len(fields)),
        )
    return fields


def lvm_volumes(document):
    """Every logical volume the freeze recorded, each with its `lv_uuid`."""
    state = (document or {}).get("lvm") or {}
    volumes = list(state.get("volumes") or ()) or ([state] if state else [])
    for item in volumes:
        if not isinstance(item, dict) or not item.get("lv_path") or not item.get("lv_uuid"):
            raise MigrateError("FREEZE_STATE_SCHEMA", "LVM restoration data is incomplete")
    return [dict(item) for item in volumes]


def record_freeze_volumes(lvm, *, host):
    """Record path and `lv_uuid` of every volume Stage 2 will switch, before it does."""
    supplied = lvm if isinstance(lvm, (list, tuple)) else ([lvm] if lvm else [])
    volumes = []
    for item in supplied:
        path = str((item or {}).get("lv_path") or "")
        if not path or path in {entry["lv_path"] for entry in volumes}:
            raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "a freeze logical volume is unnamed or repeated")
        observed = lvm_state_read(path, host=host)
        if item.get("lv_uuid") and str(item["lv_uuid"]) != observed["lv_uuid"]:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lv_uuid of %s is not the planned volume" % path)
        if not observed["writable"]:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "logical volume %s was already read-only" % path)
        volumes.append({"lv_path": path, "lv_uuid": observed["lv_uuid"]})
    return volumes[0] if len(volumes) == 1 else ({"volumes": volumes} if volumes else {})


def lvm_state_read(lv, *, host):
    """Read `lvs` and `blockdev` together and refuse a split or ambiguous state."""
    rc, out, err = host.run(["lvs", "--noheadings", "-o", "lv_uuid,lv_attr", lv])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot read lvs state for %s: %s" % (lv, err.strip()))
    uuid, attr = _exact_tokens(out, "lvs", 2)
    rc, out, err = host.run(["blockdev", "--getro", lv])
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "blockdev --getro failed for %s: %s" % (lv, err.strip()))
    getro = _exact_tokens(out, "blockdev --getro", 1)[0]
    if getro not in ("0", "1"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "blockdev --getro returned %r for %s" % (getro, lv))
    if len(attr) < 2 or attr[1] not in ("r", "w"):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lvs reports an unknown attribute %r for %s" % (attr, lv))
    lvs_writable = attr[1] == "w"
    blockdev_readonly = getro == "1"
    if lvs_writable == blockdev_readonly:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "lvs and blockdev disagree on the state of %s (attr=%s getro=%s)" % (lv, attr, getro),
        )
    return {"lv_uuid": uuid, "lv_attr": attr, "getro": int(getro), "writable": lvs_writable}


def unfreeze_lvm_group_rw(lvm_state, *, host):
    """AC2-AC5: verify `lv_uuid`, switch writable if needed, then prove it.

    Re-running on a volume that is already writable is a no-op, not a failure.
    """
    lv = (lvm_state or {}).get("lv_path")
    if not lv:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "no logical volume recorded in the freeze state")
    before = lvm_state_read(lv, host=host)
    if before["lv_uuid"] != str(lvm_state.get("lv_uuid")):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "lv_uuid of %s is %s, the freeze state recorded %s" % (lv, before["lv_uuid"], lvm_state.get("lv_uuid")),
        )
    if not before["writable"]:
        rc, out, err = host.run(["lvchange", "--permission", "rw", lv])
        if rc != 0:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lvchange --permission rw failed: %s" % err.strip())
    after = lvm_state_read(lv, host=host)
    if after["lv_uuid"] != before["lv_uuid"]:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "lv_uuid changed across the unfreeze")
    if not after["writable"] or after["getro"] != 0 or after["lv_attr"][1] != "w":
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "logical volume %s is not writable after the unfreeze" % lv,
        )
    return {"lv_path": lv, "lv_uuid": before["lv_uuid"], "lv_attr": after["lv_attr"], "getro": 0, "writable": True}


def _normalized_mount(path):
    text = str(path or "")
    if len(text) > 1 and text.endswith("/"):
        return text.rstrip("/") or "/"
    return text


def _lookup_original(originals, *mounts):
    if not originals:
        return None
    found = []
    wanted = {_normalized_mount(mount) for mount in mounts if mount is not None}
    for key, value in originals.items():
        if key in mounts or _normalized_mount(key) in wanted:
            if value not in found:
                found.append(value)
    if len(found) > 1:
        raise MigrateError(FSTAB_ENTRY_CONFLICT, "original fstab lines collide for %s" % ",".join(sorted(wanted)))
    return found[0] if found else None


def _expected_frozen_fields(entry, original, fstab_entry_source):
    """The single row Stage 1 wrote for one owned entry, from the journal."""
    if original:
        fields = str(original).split()
        if len(fields) < 4:
            raise MigrateError(
                FSTAB_ENTRY_CONFLICT,
                "the recorded original line for %s is not an fstab row: %r"
                % (entry.get("mount_point"), original),
            )
        return [fields[0], fields[1], fields[2], _swap_ro_token(fields[3])] + fields[4:]
    fs_type = entry.get("fs_type")
    if fs_type is None or str(fs_type) in ("", "auto"):
        return None
    options = entry.get("options")
    options = "ro" if options is None else options
    return [fstab_source(entry), str(entry["mount_point"]), str(fs_type), _swap_ro_token(options)]


def _owned_line_matches(fields, entry, original):
    """A candidate row must equal the complete row Stage 1 wrote; edits refuse."""
    if len(fields) < 4 or len(fields) > 6:
        return False
    if original:
        return fields == _expected_frozen_fields(entry, original, fields[0])
    if fields[0] != fstab_source(entry):
        return False
    if _normalized_mount(fields[1]) != _normalized_mount(entry["mount_point"]):
        return False
    fs_type = entry.get("fs_type")
    if fs_type is not None and str(fs_type) not in ("", "auto") and fields[2] != str(fs_type):
        return False
    options = entry.get("options")
    options = "ro" if options is None else options
    return fields[3] in {str(options), _swap_ro_token(options)}


def fstab_lines_for_restore(current_lines, owned_entries, *, original_lines=None):
    """Split the current fstab into kept lines and the entries I wrote.

    A candidate must equal the complete row Stage 1 wrote. A line that already
    equals the recorded original is treated as restored. Every owned mount is
    recorded before either branch, so a mixed original-plus-frozen duplicate is
    refused instead of published twice. Mount keys compare both the literal and
    the trailing-slash-normalized form.
    """
    kept = []
    removed = []
    owned = {}
    for entry in owned_entries:
        key = (fstab_source(entry), _normalized_mount(entry["mount_point"]))
        if key in owned:
            raise MigrateError(FSTAB_ENTRY_CONFLICT, "duplicate owned restore entry for %s" % entry["mount_point"])
        owned[key] = entry
    owned_mounts = {_normalized_mount(entry["mount_point"]) for entry in owned_entries}
    originals = original_lines or {}
    seen = set()
    seen_mounts = set()
    restored_mounts = set()
    for line in current_lines:
        body, ending = _line_body_and_ending(line if isinstance(line, str) else str(line))
        stripped = body.strip()
        if not stripped or stripped.startswith("#"):
            kept.append(body + ending)
            continue
        fields = stripped.split()
        if len(fields) < 4 or len(fields) > 6:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab line is not 4-6 columns: %r" % stripped)
        key = (fields[0], _normalized_mount(fields[1]))
        mount_key = _normalized_mount(fields[1])
        entry = owned.get(key)
        if entry is not None:
            if key in seen or mount_key in seen_mounts:
                raise MigrateError(FSTAB_ENTRY_CONFLICT, "duplicate owned fstab entry: %r" % stripped)
            seen.add(key)
            seen_mounts.add(mount_key)
        original = _lookup_original(originals, fields[1], entry["mount_point"] if entry else None)
        if original is not None and stripped == str(original).strip():
            if entry is not None:
                restored_mounts.add(mount_key)
            kept.append(body + ending)
            continue
        if entry is not None:
            if not _owned_line_matches(fields, entry, original):
                raise MigrateError(
                    FSTAB_ENTRY_CONFLICT,
                    "owned fstab entry was edited outside the freeze: %r" % stripped,
                )
            restored_mounts.add(mount_key)
            removed.append(stripped)
            if original is not None:
                kept.append(str(original).rstrip("\r\n") + ending)
            continue
        if mount_key in owned_mounts:
            raise MigrateError(
                FSTAB_ENTRY_CONFLICT,
                "an external fstab entry conflicts with mount point %s: %r" % (fields[1], stripped),
            )
        kept.append(body + ending)
    unrestored = sorted(
        str(entry["mount_point"]) for entry in owned_entries
        if _normalized_mount(entry["mount_point"]) not in restored_mounts
    )
    return kept, removed, unrestored


def _only_apple_header(lines):
    for line in lines:
        body, _ending = _line_body_and_ending(line)
        if not body.strip():
            continue
        if body not in APPLE_HEADER_LINES:
            return False
    return True


def restore_fstab_host(path, owned_entries, *, created_by_mega2=False, lstat=os.lstat, original_lines=None,
                       host=None):
    """AC6/AC7: restore the host fstab under the Darwin lock, keeping foreign bytes."""
    if host is not None:
        darwin_vifs_precheck(host)
    path = Path(str(path))
    recorded_originals = dict(original_lines or {})
    try:
        info = lstat(str(path))
    except FileNotFoundError:
        # A table Mega2 itself created may already be gone, or was never linked.
        if recorded_originals or (owned_entries and not created_by_mega2):
            raise MigrateError(
                FSTAB_ENTRY_CONFLICT,
                "the host fstab %s is missing while %d owned entries still owe a restore"
                % (path, len(owned_entries or ())),
            )
        return {"path": str(path), "removed": False, "kept": 0, "vifs_header_kept": False,
                "removed_entries": [], "unrestored_mounts": []}
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not a regular fstab file" % path)
    handle = acquire_darwin_fstab_lock(str(path), lstat=lstat)
    staged_fd = None
    staged = None
    published = False
    try:
        if handle.get("fd") is not None:
            os.lseek(handle["fd"], 0, os.SEEK_SET)
            chunks = []
            while True:
                block = os.read(handle["fd"], 65536)
                if not block:
                    break
                chunks.append(block)
            raw = b"".join(chunks)
        else:
            raw = path.read_bytes()
        text = raw.decode("utf-8", errors="surrogateescape")
        current = _split_keepends(text)
        kept, removed, unrestored = fstab_lines_for_restore(
            current, owned_entries, original_lines=original_lines,
        )
        if unrestored:
            present = set()
            for line in current:
                fields = str(line).split()
                if len(fields) > 1 and not fields[0].startswith("#"):
                    present.add(_normalized_mount(fields[1]))
            unrestored = [
                mount for mount in unrestored
                if _lookup_original(recorded_originals, mount, mount) is not None
                or _normalized_mount(mount) in present
            ]
        if unrestored:
            raise MigrateError(
                FSTAB_ENTRY_CONFLICT,
                "the frozen fstab entry is missing for %s" % ",".join(unrestored),
            )
        header_kept = any(APPLE_HEADER_MARKER in line for line in kept)
        if created_by_mega2 and removed and _only_apple_header(kept):
            verify_darwin_fstab_lock(handle, path=str(path), lstat=lstat)
            path.unlink()
            parent = os.open(str(path.parent), os.O_RDONLY)
            try:
                full_fsync(parent)
            finally:
                os.close(parent)
            return {"path": str(path), "removed": True, "kept": 0, "vifs_header_kept": False,
                    "removed_entries": removed, "unrestored_mounts": []}
        new_text = "".join(kept)
        if text.endswith("\n") and new_text and not new_text.endswith("\n"):
            new_text += "\n"
        if new_text == text:
            return {"path": str(path), "removed": False, "kept": len(kept), "vifs_header_kept": header_kept,
                    "removed_entries": removed, "unrestored_mounts": []}
        if removed or original_lines:
            verify_darwin_fstab_lock(handle, path=str(path), lstat=lstat)
            mode = stat.S_IMODE(info.st_mode) or 0o644
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            for _attempt in range(16):
                candidate = path.parent / (".%s.%s.tmp" % (path.name, secrets.token_hex(8)))
                try:
                    staged_fd = os.open(str(candidate), flags, 0o600)
                except FileExistsError:
                    continue
                staged = candidate
                break
            if staged is None or staged_fd is None:
                raise MigrateError("STORAGE_FENCE_UNPROVABLE", "cannot stage a unique fstab temp for %s" % path)
            payload = new_text.encode("utf-8", errors="surrogateescape")
            view = memoryview(payload)
            while view:
                written = os.write(staged_fd, view)
                view = view[written:]
            full_fsync(staged_fd)
            fcntl.flock(staged_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.fchmod(staged_fd, mode)
            verify_darwin_fstab_lock(handle, path=str(path), lstat=lstat)
            os.replace(str(staged), str(path))
            published = True
            staged = None
            parent = os.open(str(path.parent), os.O_RDONLY)
            try:
                full_fsync(parent)
            finally:
                os.close(parent)
        return {"path": str(path), "removed": False, "kept": len(kept), "vifs_header_kept": header_kept,
                "removed_entries": removed, "unrestored_mounts": []}
    except BaseException:
        if staged is not None and not published:
            try:
                os.unlink(str(staged))
            except OSError:
                pass
        raise
    finally:
        if staged_fd is not None:
            _close_quietly(staged_fd)
        release_darwin_fstab_lock(handle)



FREEZE_DROPIN_BODY = "[Mount]\nOptions=ro\n"


DROPIN_UNFREEZE_PHASES = ("frozen", "unlinking", "unlinked", "dir_synced", "reloaded")


_SHA256_HEX = frozenset("0123456789abcdef")


def _require_dropin_phase(phase):
    if phase not in DROPIN_UNFREEZE_PHASES:
        raise MigrateError("UNIT_DROPIN_CONFLICT", "unknown dropin_unfreeze_phase %r" % phase)
    return phase


def _valid_dropin_sha(value):
    text = str(value or "")
    return len(text) == 64 and all(char in _SHA256_HEX for char in text)


def _dropin_unit_key(unit_name, dropin_path):
    return "%s\n%s" % (unit_name or "", dropin_path)


def _legacy_dropin_identity(systemd, unit_name, dropin_path):
    """True only when the top-level journal names this exact unit and path."""
    legacy_path = (systemd or {}).get("dropin_path")
    if not legacy_path or str(legacy_path) != str(dropin_path):
        return False
    legacy_unit = (systemd or {}).get("unit_name")
    if unit_name and legacy_unit and str(legacy_unit) != str(unit_name):
        return False
    return True


def _reconcile_freeze_durability(authority_root, *, dir_sync=None):
    """Finish a pending freeze-journal directory sync before any phase is trusted."""
    path = freeze_state_path(authority_root)
    if not path.is_file():
        return False
    try:
        return bool(mf.complete_pending_sync(path, dir_sync=dir_sync))
    except mf.ManifestSyncError as exc:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "freeze journal directory sync is still pending: %s" % exc,
        ) from exc


def _reload_freeze_document(authority_root, document, *, dir_sync=None):
    """Reconcile pending durability, then reload the durable freeze state."""
    path = freeze_state_path(authority_root)
    if not path.is_file():
        return document
    _reconcile_freeze_durability(authority_root, dir_sync=dir_sync)
    disk = json.loads(path.read_text(encoding="utf-8"))
    document.clear()
    document.update(disk)
    return document


def _dropin_record(document, *, unit_name, dropin_path, dropin_dir, frozen_unit_sha256):
    """Journal one drop-in by stable unit and path identity."""
    systemd = document.setdefault("systemd", {})
    units = systemd.setdefault("dropin_units", {})
    key = _dropin_unit_key(unit_name, dropin_path)
    record = units.get(key)
    legacy = _legacy_dropin_identity(systemd, unit_name, dropin_path)
    if record is None:
        if legacy:
            record = {
                "dropin_unfreeze_phase": systemd.get("dropin_unfreeze_phase") or "frozen",
                "dropin_dir_fsynced": systemd.get("dropin_dir_fsynced"),
                "systemd_dir_fsynced": systemd.get("systemd_dir_fsynced"),
            }
            if systemd.get("frozen_unit_sha256"):
                record["frozen_unit_sha256"] = systemd.get("frozen_unit_sha256")
        else:
            record = {"dropin_unfreeze_phase": "frozen"}
        units[key] = record
    recorded_path = record.get("dropin_path")
    if recorded_path and str(recorded_path) != str(dropin_path):
        raise MigrateError("UNIT_DROPIN_CONFLICT", "drop-in journal path %s does not match %s" % (recorded_path, dropin_path))
    recorded_unit = record.get("unit_name")
    if recorded_unit and unit_name and str(recorded_unit) != str(unit_name):
        raise MigrateError("UNIT_DROPIN_CONFLICT", "drop-in journal unit %s does not match %s" % (recorded_unit, unit_name))
    recorded_sha = record.get("frozen_unit_sha256")
    if not recorded_sha and legacy and systemd.get("frozen_unit_sha256"):
        recorded_sha = systemd.get("frozen_unit_sha256")
    if recorded_sha and frozen_unit_sha256 and str(recorded_sha) != str(frozen_unit_sha256):
        raise MigrateError("UNIT_DROPIN_CONFLICT", "drop-in journal SHA does not match the recorded freeze SHA")
    record["unit_name"] = unit_name or recorded_unit or ""
    record["dropin_path"] = str(dropin_path)
    record["dropin_dir"] = str(dropin_dir)
    if recorded_sha:
        record["frozen_unit_sha256"] = str(recorded_sha)
    elif frozen_unit_sha256:
        record["frozen_unit_sha256"] = str(frozen_unit_sha256)
    _require_dropin_phase(record.get("dropin_unfreeze_phase") or "frozen")
    return record


def _publish_dropin_record(document, record):
    systemd = document.setdefault("systemd", {})
    if not _legacy_dropin_identity(systemd, record.get("unit_name"), record.get("dropin_path")):
        if systemd.get("dropin_path") and str(systemd.get("dropin_path")) != str(record.get("dropin_path")):
            return
        if not systemd.get("dropin_path"):
            systemd["dropin_path"] = record.get("dropin_path")
            if record.get("unit_name"):
                systemd["unit_name"] = record.get("unit_name")
    systemd["dropin_unfreeze_phase"] = record.get("dropin_unfreeze_phase")
    if "dropin_dir_fsynced" in record:
        systemd["dropin_dir_fsynced"] = record.get("dropin_dir_fsynced")
    if "systemd_dir_fsynced" in record:
        systemd["systemd_dir_fsynced"] = record.get("systemd_dir_fsynced")
    if record.get("frozen_unit_sha256") and _legacy_dropin_identity(
        systemd, record.get("unit_name"), record.get("dropin_path")
    ):
        systemd["frozen_unit_sha256"] = record.get("frozen_unit_sha256")
    if "dropin_dir_created_by_mega2" in record and _legacy_dropin_identity(
        systemd, record.get("unit_name"), record.get("dropin_path")
    ):
        systemd["dropin_dir_created_by_mega2"] = record.get("dropin_dir_created_by_mega2")


def _sync_freeze_state_durable(authority_root, document, *, dir_sync=None):
    """Atomically persist `pre_freeze_state.json` with the pending-marker protocol.

    The freeze journal is not a deployment manifest, so it is not validated as
    one. The marker beside the file stays when the parent directory sync fails,
    so `_reconcile_freeze_durability` (`mf.complete_pending_sync`) can finish it.
    """
    validate_pre_freeze_state(document)
    path = freeze_state_path(authority_root)
    if not path.parent.is_dir():
        raise MigrateError("FREEZE_STATE_MISSING", "authority root %s does not exist" % path.parent)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    marker = mf.postdeploy_sync_marker(path)
    handle, staged = tempfile.mkstemp(dir=str(path.parent), prefix=".pre_freeze_state.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, 0o600)
        with open(marker, "w", encoding="utf-8") as intent:
            intent.write("pending\n")
            intent.flush()
            os.fsync(intent.fileno())
        os.chmod(marker, 0o600)
        os.replace(staged, str(path))
        try:
            (dir_sync or mf.fsync_dir)(path.parent)
        except OSError as exc:
            raise mf.ManifestSyncError(
                "MANIFEST_SYNC_PENDING", "freeze journal directory sync failed; reconcile before retrying",
            ) from exc
        marker.unlink()
        return path
    finally:
        if os.path.exists(staged):
            os.unlink(staged)


def advance_dropin_phase(authority_root, document, phase, *, dir_sync=None, record=None):
    """AC1: persist the next `dropin_unfreeze_phase` before the transition acts."""
    _require_dropin_phase(phase)
    _reconcile_freeze_durability(authority_root, dir_sync=dir_sync)
    systemd = document.setdefault("systemd", {})
    current = (record or {}).get("dropin_unfreeze_phase") or systemd.get("dropin_unfreeze_phase") or "frozen"
    _require_dropin_phase(current)
    if DROPIN_UNFREEZE_PHASES.index(phase) < DROPIN_UNFREEZE_PHASES.index(current):
        raise MigrateError("UNIT_DROPIN_CONFLICT", "dropin_unfreeze_phase cannot move back to %s" % phase)
    candidate = copy.deepcopy(document)
    if record is not None:
        key = _dropin_unit_key(record.get("unit_name"), record.get("dropin_path"))
        candidate_record = candidate.setdefault("systemd", {}).setdefault("dropin_units", {}).setdefault(key, {})
        candidate_record.update(record)
        candidate_record["dropin_unfreeze_phase"] = phase
        _publish_dropin_record(candidate, candidate_record)
    else:
        candidate.setdefault("systemd", {})["dropin_unfreeze_phase"] = phase
    try:
        _sync_freeze_state_durable(authority_root, candidate, dir_sync=dir_sync)
    except mf.ManifestSyncError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    document.clear()
    document.update(candidate)
    if record is not None:
        key = _dropin_unit_key(record.get("unit_name"), record.get("dropin_path"))
        record.clear()
        record.update(document["systemd"]["dropin_units"][key])
    return phase


def safe_fsync_dir(directory, *, fsync_dir=mf.fsync_dir):
    """An unconditional directory `fsync`; a failure refuses the unfreeze."""
    try:
        fsync_dir(directory)
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "directory fsync failed for %s: %s" % (directory, exc)) from exc
    return str(directory)


def file_digest(path):
    digest = hashlib.sha256()
    fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
    try:
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            digest.update(block)
    finally:
        os.close(fd)
    return digest.hexdigest()


def check_dropin_sha(dropin_path, expected_sha):
    """AC3: `99-mega2-freeze.conf` must still hash to `frozen_unit_sha256`."""
    target = Path(str(dropin_path))
    if target.is_symlink():
        raise MigrateError("UNIT_DROPIN_CONFLICT", "%s is a symlink" % target)
    actual = file_digest(target)
    if not _valid_frozen_unit_sha256(expected_sha):
        raise MigrateError(
            "UNIT_DROPIN_CONFLICT",
            "%s is present without a recorded frozen_unit_sha256" % target.name,
        )
    if actual != str(expected_sha):
        raise MigrateError(
            "UNIT_DROPIN_CONFLICT", "%s changed since the freeze (sha %s)" % (target.name, actual),
        )
    return actual


def _parse_dropin_paths(show_output):
    text = str(show_output or "")
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or not lines[0].startswith("DropInPaths="):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "DropInPaths output is ambiguous")
    try:
        return probe.parse_dropin_paths(lines[0])
    except ValueError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "DropInPaths output is ambiguous: %s" % exc) from exc


def _cleanup_freeze_dropin_steps(authority_root, document, *, dropin_path, dropin_dir, frozen_unit_sha256=None,
                          dropin_written_by_mega2=True, dropin_dir_created_by_mega2=False,
                          systemd_dir="/etc/systemd/system", host=None, dir_sync=None, fsync_dir=mf.fsync_dir,
                          unit_name=None):
    """AC2-AC8: drive the five persisted states of the cold-start drop-in removal."""
    _reload_freeze_document(authority_root, document, dir_sync=dir_sync)
    dropin = Path(str(dropin_path))
    parent = dropin.parent
    directory = Path(str(dropin_dir))
    if directory.resolve() != parent.resolve():
        raise MigrateError(
            "UNIT_DROPIN_CONFLICT",
            "drop-in directory %s is not the parent of %s" % (directory, dropin),
        )
    upper = parent.parent
    if Path(str(systemd_dir)).resolve() != upper.resolve():
        raise MigrateError(
            "UNIT_DROPIN_CONFLICT",
            "systemd directory %s is not the parent of %s" % (systemd_dir, parent),
        )
    systemd = document.get("systemd") or {}
    unit = unit_name or systemd.get("unit_name") or ""
    record = _dropin_record(
        document, unit_name=unit, dropin_path=str(dropin), dropin_dir=str(parent),
        frozen_unit_sha256=frozen_unit_sha256,
    )
    if "dropin_dir_created_by_mega2" not in record:
        if (
            _legacy_dropin_identity(systemd, unit, str(dropin))
            and "dropin_dir_created_by_mega2" in systemd
        ):
            record["dropin_dir_created_by_mega2"] = bool(systemd.get("dropin_dir_created_by_mega2"))
        else:
            record["dropin_dir_created_by_mega2"] = bool(dropin_dir_created_by_mega2)
    expected_sha = record.get("frozen_unit_sha256")
    phase = record.get("dropin_unfreeze_phase") or "frozen"
    _require_dropin_phase(phase)
    observed = None
    if phase == "frozen":
        if not dropin.exists():
            if dropin_written_by_mega2:
                raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s disappeared" % dropin)
            advance_dropin_phase(authority_root, document, "unlinked", dir_sync=dir_sync, record=record)
            phase = "unlinked"
        else:
            check_dropin_sha(dropin_path, expected_sha)
            advance_dropin_phase(authority_root, document, "unlinking", dir_sync=dir_sync, record=record)
            phase = "unlinking"
    if phase == "unlinking":
        _reconcile_freeze_durability(authority_root, dir_sync=dir_sync)
        if dropin.exists():
            check_dropin_sha(dropin_path, expected_sha or record.get("frozen_unit_sha256"))
            os.unlink(str(dropin))
        if not parent.is_dir():
            # Nothing in this phase removes the directory, so the unlink cannot be proven durable.
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the drop-in directory %s is missing before its sync" % parent)
        safe_fsync_dir(parent, fsync_dir=fsync_dir)
        record["dropin_dir_fsynced"] = True
        advance_dropin_phase(authority_root, document, "unlinked", dir_sync=dir_sync, record=record)
        phase = "unlinked"
    if phase == "unlinked":
        if dropin.exists():
            raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s reappeared" % dropin)
        created = bool(record.get("dropin_dir_created_by_mega2"))
        if created and parent.is_dir() and not any(parent.iterdir()):
            os.rmdir(str(parent))
        safe_fsync_dir(str(upper), fsync_dir=fsync_dir)
        record["systemd_dir_fsynced"] = True
        advance_dropin_phase(authority_root, document, "dir_synced", dir_sync=dir_sync, record=record)
        phase = "dir_synced"
    if phase == "dir_synced":
        if dropin.exists():
            raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s reappeared" % dropin)
        if host is None:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "drop-in reload needs a host driver")
        rc, out, err = host.run(["systemctl", "daemon-reload"])
        if rc != 0:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "systemctl daemon-reload failed: %s" % err.strip())
        paths = _observe_dropin_paths(host, unit)
        if str(dropin_path) in paths:
            raise MigrateError("UNIT_DROPIN_CONFLICT", "DropInPaths still lists %s" % dropin_path)
        observed = list(paths)
        record["dropin_paths_on_host"] = list(observed)
        advance_dropin_phase(authority_root, document, "reloaded", dir_sync=dir_sync, record=record)
        phase = "reloaded"
    residue = None
    if phase == "reloaded":
        if dropin.exists():
            raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s reappeared" % dropin)
        if observed is None:
            observed = _observe_dropin_paths(host, unit)
            if str(dropin_path) in observed:
                raise MigrateError("UNIT_DROPIN_CONFLICT", "DropInPaths still lists %s" % dropin_path)
        residue = assert_dropin_residue_clear(
            document, str(dropin), str(parent),
            dropin_paths_on_host=observed,
            dropin_dir_created_by_mega2=record.get("dropin_dir_created_by_mega2"),
            unit_name=unit,
        )
    return {"dropin_path": str(dropin_path), "dropin_dir": str(parent), "phase": phase,
            "removed": not dropin.exists(), "dir_removed": not parent.exists(), "unit_name": unit,
            "residue": residue}


def cleanup_freeze_dropin(authority_root, document, *, dropin_path, dropin_dir, frozen_unit_sha256=None,
                          dropin_written_by_mega2=True, dropin_dir_created_by_mega2=False,
                          systemd_dir="/etc/systemd/system", host=None, dir_sync=None, fsync_dir=mf.fsync_dir,
                          unit_name=None, pending_sync_code="STORAGE_FENCE_UNPROVABLE"):
    """AC2-AC8: drive the five persisted states of the cold-start drop-in removal.

    A freeze-journal phase whose directory sync is still pending fails closed
    with its marker kept. The plain unfreeze reports the storage fence as
    unprovable (DL-92); the revoke-receipt flow, which reconciles markers on
    retry, passes `pending_sync_code="MANIFEST_SYNC_PENDING"` (DL-147).
    """
    try:
        return _cleanup_freeze_dropin_steps(
            authority_root, document, dropin_path=dropin_path, dropin_dir=dropin_dir,
            frozen_unit_sha256=frozen_unit_sha256, dropin_written_by_mega2=dropin_written_by_mega2,
            dropin_dir_created_by_mega2=dropin_dir_created_by_mega2, systemd_dir=systemd_dir, host=host,
            dir_sync=dir_sync, fsync_dir=fsync_dir, unit_name=unit_name,
        )
    except MigrateError as exc:
        if exc.code == "MANIFEST_SYNC_PENDING" and pending_sync_code != exc.code:
            raise MigrateError(pending_sync_code, exc.message) from exc
        raise




def remount_group_rw(mp, *, system="Linux", host, statvfs=os.statvfs):
    """AC4/AC5: remount the group `rw` and prove kernel `ST_RDONLY` is zero."""
    if system == "Darwin":
        argv = ["/sbin/mount", "-u", "-o", "rw", str(mp)]
    else:
        argv = ["mount", "-o", "remount,rw", str(mp)]
    rc, out, err = host.run(argv)
    if rc != 0:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "remount rw failed for %s: %s" % (mp, err.strip()))
    if mount_is_readonly(mp, statvfs=statvfs):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is still ST_RDONLY after the remount" % mp)
    return {"mount_point": str(mp), "st_rdonly": False, "argv": argv}


def _lstat_mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def restore_posix_modes(root, modes, *, chmod=os.chmod):
    """AC6: restore the recorded POSIX write bits of one frozen group.

    A symlink is never chmod'ed: `chmod` follows it and would write the link's
    recorded mode onto its target. A recorded path that has vanished is refused.
    """
    root = Path(str(root))
    planned = []
    for rel, mode in sorted((modes or {}).items()):
        path = root if rel == "." else root / rel
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "recorded POSIX path is missing: %s" % path,
            ) from exc
        if stat.S_ISLNK(info.st_mode):
            continue
        planned.append((path, int(mode)))
    applied = 0
    for path, mode in planned:
        chmod(str(path), mode)
        if _lstat_mode(path) != mode:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE",
                "POSIX mode of %s is %o, expected %o" % (path, _lstat_mode(path), mode),
            )
        applied += 1
    return {"root": str(root), "applied": applied}


def require_recorded_owner_markers(entry, live, *, context="restored"):
    """The bind at `live` keeps exactly the markers the freeze recorded for it.

    `owner_markers` are the files inside the tree and travel with the rename.
    `sibling_markers` are the canonical files beside the bind; the rename never
    moves them, so they must still be in the parent directory.
    """
    expected = entry.get("owner_markers")
    if expected is not None and sorted(expected) != owner_marker_names(live):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "%s tree %s does not keep the recorded .mega2-owner-* markers" % (context, live),
        )
    parent = Path(str(live)).parent
    lost = [name for name in entry.get("sibling_markers") or () if not os.path.lexists(str(parent / name))]
    if lost:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "%s tree %s lost the .mega2-owner-* markers beside it: %s" % (context, live, ",".join(sorted(lost))),
        )
    return owner_marker_names(live)


def _rename_completed(entry):
    frozen = Path(str(entry["frozen"]))
    src = Path(str(entry["src"]))
    return (not frozen.exists() and not frozen.is_symlink()) and (src.exists() or src.is_symlink())


def _rename_already_restored(entry):
    if not _rename_completed(entry):
        return False
    require_recorded_owner_markers(entry, entry["src"])
    return True


def reconcile_planned_renames(document):
    """The complete rename set of a freeze, derived from its durable plan and the disk.

    Phase 1 persists `planned_renames` before the first rename and one record
    per completed rename. A crash between a rename and its record leaves a
    frozen tree nothing names, so every planned pair is classified on disk
    before the first unfreeze mutation. A pair with neither path is a loss
    this command must not finish over.
    """
    recorded = [dict(item) for item in (document or {}).get("renamed") or ()]
    by_frozen = {str(item["frozen"]): item for item in recorded}
    complete = []
    for item in (document or {}).get("planned_renames") or ():
        src, frozen = str(item["src"]), str(item["frozen"])
        known = by_frozen.pop(frozen, None)
        frozen_there, src_there = os.path.lexists(frozen), os.path.lexists(src)
        if not frozen_there and not src_there:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "planned bind %s is missing from both %s and %s" % (src, src, frozen),
            )
        if frozen_there and src_there:
            raise MigrateError("UNFREEZE_RENAME_COLLISION", "the restore target already exists: %s" % src)
        live = frozen if frozen_there else src
        if item.get("ino") is not None and os.lstat(live).st_ino != item["ino"]:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is not the tree this freeze planned" % live)
        if known is not None:
            complete.append(known)
        elif frozen_there:
            entry = {"mount": item.get("mount"), "src": src, "frozen": frozen}
            for field in ("owner_markers", "sibling_markers"):
                if field in item:
                    entry[field] = list(item[field])
            complete.append(entry)
    return complete + [item for item in recorded if str(item["frozen"]) in by_frozen]


def _live_posix_root(root, renamed):
    root = str(root)
    for entry in renamed or ():
        frozen = str(entry.get("frozen") or "")
        src = str(entry.get("src") or "")
        if root == frozen and _rename_completed(entry):
            return src
        if root == src and (Path(src).exists() or Path(src).is_symlink()):
            return src
    return root


def restore_frozen_renames(renamed, *, fsync_dir=mf.fsync_dir):
    """AC7/AC8: reverse rename, resume completed entries, and keep owner markers."""
    entries = list(renamed)
    for entry in entries:
        frozen = Path(str(entry["frozen"]))
        src = Path(str(entry["src"]))
        if _rename_already_restored(entry):
            continue
        if not frozen.exists():
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "the frozen path is missing: %s" % frozen)
        if os.path.lexists(src):
            raise MigrateError("UNFREEZE_RENAME_COLLISION", "the restore target already exists: %s" % src)
        require_recorded_owner_markers(entry, frozen, context="frozen")
    restored = []
    for entry in reversed(entries):
        frozen = str(entry["frozen"])
        src = str(entry["src"])
        if _rename_already_restored(entry):
            safe_fsync_dir(Path(src).parent, fsync_dir=fsync_dir)
            markers = owner_marker_names(src)
            restored.append({"src": src, "frozen": frozen, "owner_markers": markers, "resumed": True})
            continue
        if os.path.lexists(src):
            raise MigrateError("UNFREEZE_RENAME_COLLISION", "the restore target already exists: %s" % src)
        os.rename(frozen, src)
        safe_fsync_dir(Path(src).parent, fsync_dir=fsync_dir)
        markers = require_recorded_owner_markers(entry, src)
        restored.append({"src": src, "frozen": frozen, "owner_markers": markers, "resumed": False})
    return {"restored": restored, "reverse": True}


def restore_unfrozen_mount_group(authority_root, document, group, *, host, system="Linux",
                                 statvfs=os.statvfs, dir_sync=None, fsync_dir=mf.fsync_dir):
    """Run drop-in cleanup, proven remount, POSIX restore and reverse rename for one group."""
    steps = {}
    dropin_path = group.get("dropin_path")
    if dropin_path:
        steps["dropin"] = cleanup_freeze_dropin(
            authority_root,
            document,
            dropin_path=dropin_path,
            dropin_dir=group.get("dropin_dir") or str(Path(str(dropin_path)).parent),
            frozen_unit_sha256=group.get("frozen_unit_sha256"),
            dropin_written_by_mega2=group.get("dropin_written_by_mega2", True),
            dropin_dir_created_by_mega2=group.get("dropin_dir_created_by_mega2", False),
            systemd_dir=group.get("systemd_dir", "/etc/systemd/system"),
            host=host,
            dir_sync=dir_sync,
            fsync_dir=fsync_dir,
            unit_name=group.get("unit_name"),
        )
        if steps["dropin"]["phase"] != "reloaded":
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "drop-in cleanup did not reach reloaded")
        if Path(str(dropin_path)).exists():
            raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s is still present" % dropin_path)
    steps["remount"] = remount_group_rw(group["mount_point"], system=system, host=host, statvfs=statvfs)
    if steps["remount"]["st_rdonly"]:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "%s is still read-only" % group["mount_point"])
    renamed = group.get("renamed") or []
    modes = group.get("modes") or {}
    steps["posix"] = []
    for root, recorded in modes.items():
        steps["posix"].append(restore_posix_modes(_live_posix_root(root, renamed), recorded))
    steps["rename"] = restore_frozen_renames(renamed, fsync_dir=fsync_dir)
    return steps



def _observe_dropin_paths(host, unit):
    if host is None:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "DropInPaths evidence is missing")
    rc, out, err = host.run(["systemctl", "show", "-p", "DropInPaths", unit])
    if rc != 0:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "systemctl show DropInPaths failed for %s: %s" % (unit, (err or out or "").strip()),
        )
    return _parse_dropin_paths(out)


def _dropin_residue_record(document, dropin_path, unit_name=None):
    systemd = document.get("systemd") or {}
    units = systemd.get("dropin_units") or {}
    if unit_name:
        record = units.get(_dropin_unit_key(unit_name, dropin_path))
        if record:
            return record
    for record in units.values():
        if str(record.get("dropin_path") or "") == str(dropin_path):
            return record
    return systemd


def dropin_residue(document, dropin_path, dropin_dir, *, dropin_paths_on_host,
                   dropin_dir_created_by_mega2=None, unit_name=None):
    """The four residue counters after the drop-in removal."""
    if dropin_paths_on_host is None:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "DropInPaths evidence is missing")
    record = _dropin_residue_record(document, dropin_path, unit_name)
    created = dropin_dir_created_by_mega2
    if created is None:
        if "dropin_dir_created_by_mega2" in record:
            created = bool(record.get("dropin_dir_created_by_mega2"))
        else:
            systemd = document.get("systemd") or {}
            if (
                _legacy_dropin_identity(systemd, unit_name or record.get("unit_name"), dropin_path)
                and "dropin_dir_created_by_mega2" in systemd
            ):
                created = bool(systemd.get("dropin_dir_created_by_mega2"))
            else:
                created = False
    directory = Path(str(dropin_dir))
    empty = False
    if created and directory.is_dir():
        empty = not any(directory.iterdir())
    paths = list(dropin_paths_on_host)
    phase = record.get("dropin_unfreeze_phase") or (document.get("systemd") or {}).get("dropin_unfreeze_phase")
    return {
        "empty_dir": int(empty),
        "unfsynced": int(record.get("systemd_dir_fsynced") is not True),
        "unreloaded": int(phase != "reloaded"),
        "dropin_paths_left": int(str(dropin_path) in paths),
    }


def dropin_residue_total(residue):
    return sum(int(value) for value in residue.values())


def assert_dropin_residue_clear(document, dropin_path, dropin_dir, *, dropin_paths_on_host,
                                dropin_dir_created_by_mega2=None, unit_name=None):
    """Zero leftovers: no empty self-created dir, upper directory fsynced, daemon-reloaded, path gone."""
    residue = dropin_residue(
        document, dropin_path, dropin_dir,
        dropin_paths_on_host=dropin_paths_on_host,
        dropin_dir_created_by_mega2=dropin_dir_created_by_mega2,
        unit_name=unit_name,
    )
    if dropin_residue_total(residue):
        raise MigrateError("UNIT_DROPIN_CONFLICT", "drop-in residue remains: %s" % residue)
    return residue



def assert_non_superuser_createrole(pg, export_role):
    """AC2: the grantor premise is a non-superuser holding `CREATEROLE`."""
    row = external_role_attributes(pg, export_role)
    if row.get("rolsuper"):
        raise MigrateError(
            "EXTERNAL_PG_SUPERUSER_FORBIDDEN",
            "role %s is a superuser; the migrate grant path requires a non-superuser" % export_role,
        )
    if not row.get("rolcreaterole"):
        raise MigrateError(
            "EXTERNAL_PG_NO_CREATEROLE",
            "role %s lacks CREATEROLE for the managed databases" % export_role,
        )
    signal = pg.query(
        "SELECT pg_has_role(%s, 'pg_signal_backend', 'MEMBER') AS ok",
        (export_role,),
    )
    if not signal or not signal[0].get("ok"):
        raise MigrateError(
            "EXTERNAL_PG_NO_SIGNAL_BACKEND",
            "role %s lacks pg_signal_backend membership" % export_role,
        )
    return {"role": export_role, "rolsuper": False, "rolcreaterole": True, "signal_backend": True}


OWNER_MARKER_PREFIXES = (".mega2-owner-", ".mega2-frozen-")


SESSION_LEFT_SQL = (
    "SELECT pid FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)


DATACL_READBACK_SQL = "SELECT datname, datacl FROM pg_database WHERE datname = %s"


UNRELATED_IDENTITY_SQL = "SELECT datname FROM pg_database WHERE datname = %s"


def sql_quote(name):
    """Quote one validated PostgreSQL identifier."""
    return '"%s"' % sql_identifier(name)


def _validate_pg_restore_scope(state, *, maintenance_db=None, unrelated_db=None):
    order = list(state.get("apply_order") or ())
    maintenance = maintenance_db or state.get("maintenance_db")
    if not order:
        raise MigrateError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "external_pg_lock_state has no apply_order")
    if maintenance and maintenance in order:
        raise MigrateError(
            "EXTERNAL_PG_MAINTENANCE_SCOPE",
            "the maintenance database %s must not be a managed database" % maintenance,
        )
    if unrelated_db and unrelated_db in order:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_TOUCHED",
            "unrelated database %s must not be in apply_order" % unrelated_db,
        )
    databases = state.get("databases") or {}
    for db in order:
        sql_identifier(db)
        entry = databases.get(db)
        if not isinstance(entry, dict) or "orig_managed_db_acl" not in entry or "orig_managed_db_settings" not in entry:
            raise MigrateError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "database %s lacks a complete ACL preimage" % db)
    if maintenance:
        sql_identifier(maintenance)
    if unrelated_db:
        sql_identifier(unrelated_db)
    return order, maintenance


def prepare_external_pg_restore(pg, state, managed_roles, *, maintenance_db=None):
    """AC1: hold the single-mechanism `REVOKE CONNECT` and prove zero writers first."""
    order, maintenance = _validate_pg_restore_scope(state, maintenance_db=maintenance_db)
    roles = [sql_identifier(role) for role in managed_roles]
    if not roles:
        raise MigrateError("EXTERNAL_PG_PREIMAGE_INCOMPLETE", "managed roles are required before REVOKE CONNECT")
    statements = []
    for db in order:
        sql = "REVOKE CONNECT ON DATABASE %s FROM PUBLIC, %s" % (
            sql_quote(db), ", ".join(sql_quote(role) for role in roles),
        )
        pg.execute(sql, ())
        statements.append(sql)
    for db in order:
        rows = pg.query(LOCKED_CONNECT_SQL, (db, roles))
        seen = {row.get("role") for row in rows}
        if seen != set(roles) or any(row.get("ok") for row in rows):
            raise MigrateError(
                "EXTERNAL_PG_CONNECT_STILL_OPEN",
                "managed CONNECT on %s is not fully closed" % db,
            )
    try:
        drain = br.drain_external_pg_sessions(pg, order, roles, maintenance_db=maintenance)
    except br.BackupError as exc:
        raise MigrateError("EXTERNAL_PG_DRAIN_FAILED", "managed session drain failed: %s" % exc) from exc
    terminated = list(drain.get("terminated") or ())
    if any(item is False or item is None for item in terminated):
        raise MigrateError("EXTERNAL_PG_DRAIN_FAILED", "pg_terminate_backend did not confirm every managed session")
    left = pg.query(SESSION_LEFT_SQL, (list(order), list(roles)))
    if left:
        raise MigrateError("EXTERNAL_PG_SESSIONS_REMAIN", "managed sessions remain after the scoped drain")
    prepared = assert_no_managed_prepared_xacts(pg, order, phase="migrate-unfreeze")
    state["lock_phase"] = "revoked"
    state["statements"] = statements
    return {"lock_statements": statements, "drain": drain, "prepared_xacts": prepared}


def _connect_grants(datacl, owner=None):
    """Direct CONNECT holders and whether each holds the grant option."""
    return {name: grants["c"] for name, grants in datacl_grants(datacl, owner).items() if "c" in grants}


def restore_external_pg_state(pg, state, *, maintenance_db=None, unrelated_db=None):
    """AC2-AC4: return the direct ACL preimage in reverse `apply_order`."""
    order, maintenance = _validate_pg_restore_scope(
        state, maintenance_db=maintenance_db, unrelated_db=unrelated_db,
    )
    databases = state.get("databases") or {}
    statements = []
    restored = []
    for db in reversed(order):
        entry = databases[db]
        preimage = entry.get("orig_managed_db_acl")
        frozen = pg.query(DATACL_READBACK_SQL, (db,))
        current = frozen[0].get("datacl") if frozen else None
        if frozen and preimage is None and current is None:
            restored.append(db)
            continue
        # A NULL preimage does not name the owner; the ACL the freeze materialised does.
        grants = _connect_grants(preimage, datacl_owner(current))
        managed = set(entry.get("role_connect") or ())
        if preimage is None:
            # The freeze never took anything from an owner that is not a managed role.
            grants = {name: option for name, option in grants.items() if not name or name in managed}
        for role in [""] + sorted(managed | {name for name in grants if name}):
            target = sql_quote(role) if role else "PUBLIC"
            if role in grants:
                statement = "GRANT CONNECT ON DATABASE %s TO %s" % (sql_quote(db), target)
                if grants[role]:
                    statement += " WITH GRANT OPTION"
            else:
                statement = "REVOKE CONNECT ON DATABASE %s FROM %s" % (sql_quote(db), target)
            pg.execute(statement, ())
            statements.append(statement)
        rows = pg.query(DATACL_READBACK_SQL, (db,))
        if not rows:
            raise MigrateError("EXTERNAL_PG_PREIMAGE_MISMATCH", "database %s ACL read-back is missing" % db)
        actual = rows[0].get("datacl")
        mismatch = datacl_restore_mismatch(preimage, actual)
        if mismatch:
            raise MigrateError("EXTERNAL_PG_PREIMAGE_MISMATCH", "database %s: %s" % (db, mismatch))
        restored.append(db)
    for statement in statements:
        if maintenance and br.statements_touch_database([statement], maintenance):
            raise MigrateError("EXTERNAL_PG_MAINTENANCE_SCOPE", "the PG restore touched the maintenance database")
        if unrelated_db and br.statements_touch_database([statement], unrelated_db):
            raise MigrateError(
                "EXTERNAL_PG_UNRELATED_TOUCHED", "a migrate statement names unrelated database %s" % unrelated_db,
            )
    return {
        "restored": restored,
        "order": restored,
        "statements": statements,
        "maintenance_untouched": maintenance,
    }


def plan_external_pg_recovery(pg, document, managed_roles, *, maintenance_db=None, unrelated_db=None,
                              unrelated_pg=None):
    """Validate the whole PostgreSQL scope before the first unfreeze effect.

    Returns `None` for a validated local-only freeze, otherwise a callable that
    proves unrelated database `B` still accepts independent reads and writes.
    """
    state = document.get("external_pg_lock_state") or {}
    if state.get("no_external_pg") is True:
        if state.get("apply_order") or state.get("databases"):
            raise MigrateError("FREEZE_STATE_PG_LOCK", "no_external_pg state still names managed databases")
        return None
    _validate_pg_restore_scope(state, maintenance_db=maintenance_db, unrelated_db=unrelated_db)
    managed_role_names(managed_roles)
    if pg is None:
        raise MigrateError("EXTERNAL_PG_UNREACHABLE", "the frozen external PostgreSQL has no session")
    if not unrelated_db or unrelated_pg is None:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING", "unrelated database B and its own connection are required",
        )
    instance = _instance_identity(pg)

    def probe():
        return probe_unrelated_database_b(unrelated_pg, unrelated_db, instance=instance)

    probe()
    return probe


def parse_freeze_rollback_compose(text):
    """Parse service image, pull policy and preserved runtime lines."""
    services = {}
    current = None
    for line in str(text).splitlines():
        if line.startswith("  ") and not line.startswith("    ") and line.rstrip().endswith(":"):
            current = line.strip()[:-1]
            services[current] = {"image": None, "pull_policy": None, "body": []}
        elif current is not None and line.startswith("    "):
            services[current]["body"].append(line)
            stripped = line.strip()
            if stripped.startswith("image:"):
                services[current]["image"] = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("pull_policy:"):
                services[current]["pull_policy"] = stripped.split(":", 1)[1].strip()
    return services


def _frozen_project(document):
    return str((document or {}).get("project") or "mega2")


def _expected_rollback_tag(document, tx_id, name, snapshot):
    recorded = snapshot.get("rollback_tag") or ""
    mapped = (document.get("rollback_tags") or {}).get(name) or recorded
    canonical = freeze_rollback_tag(tx_id, name, _frozen_project(document))
    if not recorded or recorded != canonical or mapped != canonical:
        raise MigrateError(
            "ROLLBACK_COMPOSE_DRIFT",
            "service %s rollback tag is not the frozen transaction tag" % name,
        )
    if ":latest" in recorded or recorded == name or ":" not in recorded:
        raise MigrateError("SHARED_LATEST_MUTATION", "service %s rollback tag would rewrite a shared tag" % name)
    return canonical


def validate_freeze_rollback_compose(document, tx_id, text):
    """Bind the rollback compose to every existed service and its frozen tag."""
    parsed = parse_freeze_rollback_compose(text)
    services = document.get("services") or {}
    existed = {name for name, snapshot in services.items() if snapshot.get("existed")}
    if set(parsed) != existed:
        raise MigrateError(
            "ROLLBACK_COMPOSE_DRIFT",
            "rollback compose services %s do not match existed services %s"
            % (sorted(parsed), sorted(existed)),
        )
    pinned = {}
    for name in sorted(existed):
        snapshot = services[name]
        entry = parsed[name]
        tag = _expected_rollback_tag(document, tx_id, name, snapshot)
        image = entry.get("image") or ""
        if image != tag:
            raise MigrateError(
                "SHARED_LATEST_MUTATION" if (":latest" in image or image == name or ":" not in image) else "ROLLBACK_COMPOSE_DRIFT",
                "rollback compose pin %s for %s is not %s" % (image, name, tag),
            )
        if entry.get("pull_policy") != "never":
            raise MigrateError("ROLLBACK_COMPOSE_DRIFT", "service %s rollback compose lacks pull_policy never" % name)
        if not snapshot.get("image_id"):
            raise MigrateError("ROLLBACK_IMAGE_MISSING", "service %s has no recorded image_id" % name)
        pinned[name] = tag
    return pinned


def _inspect_container(docker, ref):
    rc, out, err = docker.run(["inspect", ref])
    if rc != 0:
        return None
    payload = json.loads(out)
    raw = payload[0] if isinstance(payload, list) else payload
    return raw


def resolve_rebuilt_container(docker, project, name, snapshot):
    """Resolve the rebuilt container by project name or the recorded cid."""
    for ref in ("%s-%s-1" % (project, name), snapshot.get("cid")):
        if not ref:
            continue
        raw = _inspect_container(docker, ref)
        if raw is not None:
            return ref, raw
    raise MigrateError("ROLLBACK_IMAGE_DRIFT", "rebuilt container for %s is not bound to project %s" % (name, project))


def verify_frozen_compose(document, rendered_compose):
    """The deployment compose a rebuild layers its rollback pins over, or `None` with no service.

    The rollback file only pins images. Mounts, ports, environment and
    networks come from the compose the frozen containers were created from.
    """
    existed = {
        name: snapshot for name, snapshot in ((document or {}).get("services") or {}).items() if snapshot.get("existed")
    }
    if not existed:
        return None
    verify_rendered_compose(rendered_compose, existed)
    return str(rendered_compose)


def rebuild_frozen_services(docker, authority_root, document, tx_id, *, project="mega2", rendered_compose=None):
    """AC5-AC8: rebuild every existed service from the recorded compose plus the rollback pins."""
    rendered = verify_frozen_compose(document, rendered_compose)
    path = br.rollback_compose_path(authority_root, tx_id)
    if not path.is_file():
        raise MigrateError("ROLLBACK_COMPOSE_MISSING", "missing fixed rollback file %s" % path.name)
    text = path.read_text(encoding="utf-8")
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    pinned = validate_freeze_rollback_compose(document, tx_id, text)
    services = document.get("services") or {}
    for name in sorted(pinned):
        recorded = services[name].get("image_id")
        rc, out, err = docker.run(["image", "inspect", recorded])
        if rc != 0:
            raise MigrateError(
                "ROLLBACK_IMAGE_MISSING",
                "local image_id %s for %s is gone; pull %s by digest"
                % (recorded, name, ",".join(services[name].get("repo_digests") or []) or "repo@sha256:<digest>"),
            )
    rebuilt = []
    resolved = {}
    for name in sorted(pinned):
        current = path.read_text(encoding="utf-8")
        if hashlib.sha256(current.encode("utf-8")).hexdigest() != digest:
            raise MigrateError("ROLLBACK_COMPOSE_DRIFT", "rollback compose changed after validation")
        verify_frozen_compose(document, rendered)
        snapshot = services[name]
        recorded = snapshot.get("image_id")
        tag = pinned[name]
        rc, out, err = docker.run(["image", "inspect", tag])
        if rc != 0:
            rc, out, err = docker.run(["tag", recorded, tag])
            if rc != 0:
                raise MigrateError("ROLLBACK_TAG_FAILED", "cannot re-tag %s as %s: %s" % (recorded, tag, err.strip()))
        rc, out, err = docker.run(["image", "inspect", tag])
        if rc != 0:
            raise MigrateError("ROLLBACK_TAG_FAILED", "rollback tag %s is missing after retag" % tag)
        argv = ["compose", "-p", project, "-f", rendered, "-f", str(path), "up", "--no-start", "--no-deps", name]
        rc, out, err = docker.run(argv)
        if rc != 0:
            raise MigrateError("ROLLBACK_REBUILD_FAILED", "compose rebuild failed for %s: %s" % (name, err.strip()))
        ref, raw = resolve_rebuilt_container(docker, project, name, snapshot)
        image_id = (raw.get("Image") or "")
        if image_id != recorded:
            raise MigrateError(
                "ROLLBACK_IMAGE_DRIFT",
                "%s runs %s but the freeze recorded %s" % (name, image_id, recorded),
            )
        resolved[name] = ref
        rebuilt.append(name)
    return {
        "rebuilt": rebuilt,
        "compose": path.name,
        "containers": resolved,
        "shared_latest_touched": False,
    }


def restart_frozen_services(docker, document, containers=None):
    """Start only `was_running` services, using the rebuilt container identity."""
    started = []
    left_stopped = []
    containers = containers or {}
    for name in sorted(document.get("services") or {}):
        snapshot = document["services"][name]
        if not snapshot.get("existed"):
            continue
        ref = containers.get(name) or snapshot.get("cid") or name
        policy = snapshot.get("restart_policy") or "no"
        rc, out, err = docker.run(["update", "--restart=%s" % policy, ref])
        if rc != 0:
            raise MigrateError("UNFREEZE_RESTART_FAILED", "restart policy restore failed for %s: %s" % (name, err.strip()))
        if snapshot.get("was_running"):
            rc, out, err = docker.run(["start", ref])
            if rc != 0:
                raise MigrateError("UNFREEZE_RESTART_FAILED", "docker start failed for %s: %s" % (name, err.strip()))
            started.append(name)
        else:
            left_stopped.append(name)
    return {"started": started, "left_stopped": left_stopped}


def restore_frozen_services(docker, authority_root, document, tx_id, *, project="mega2", rendered_compose=None):
    """Rebuild from the rollback compose, restore restart policies, start only `was_running`."""
    rebuilt = rebuild_frozen_services(
        docker, authority_root, document, tx_id, project=project, rendered_compose=rendered_compose,
    )
    restarted = restart_frozen_services(docker, document, rebuilt["containers"])
    return {
        "rebuilt": rebuilt["rebuilt"],
        "compose": rebuilt["compose"],
        "containers": rebuilt["containers"],
        "restart_policies": {
            name: (document.get("services") or {}).get(name, {}).get("restart_policy")
            for name in rebuilt["rebuilt"]
        },
        "started": restarted["started"],
        "left_stopped": restarted["left_stopped"],
        "shared_latest_touched": False,
    }



def persist_sealed_modes(authority_root, modes):
    """Record the pre-seal POSIX modes on the freeze state for the unfreeze restore."""
    document = read_pre_freeze_state(authority_root)
    document["sealed_modes"] = dict(modes or {})
    document["sealed"] = True
    write_pre_freeze_state(authority_root, document)
    return document


UNFREEZE_LOCK_NAME = "unfreeze.lock"


UNFREEZE_PROGRESS_KEY = "unfreeze_progress"


def pinned_image_ids(document):
    """The recorded `image_id` of every existing service, never a `:latest` tag."""
    image_ids = {}
    for name, snapshot in sorted((document.get("services") or {}).items()):
        if not snapshot.get("existed"):
            continue
        image_id = snapshot.get("image_id")
        if not image_id or ":latest" in str(image_id):
            raise MigrateError("SHARED_LATEST_MUTATION", "service %s has no pinned image id" % name)
        image_ids[name] = image_id
    return image_ids


def refresh_pinned_after_unfreeze(docker, authority_root, document, *, project="mega2"):
    """Refresh only `mega2-active/<project>/<service>:current` and the pinned override."""
    image_ids = pinned_image_ids(document)
    try:
        active = br.reset_active_current_tags(docker, project, image_ids)
        override = br.write_pinned_images_override(authority_root, image_ids, project=project)
    except br.BackupError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    return {"active_tags": active["tags"], "override": override, "shared_latest_touched": False}


def _tree_write_sealed(path):
    root = Path(str(path))
    if not root.exists() and not root.is_symlink():
        return False
    try:
        mode = stat.S_IMODE(os.lstat(root).st_mode)
    except OSError:
        return False
    return (mode & 0o222) == 0


def require_sealed_modes(document):
    """A sealed renamed group must carry the POSIX modes recorded before the seal."""
    modes = document.get("sealed_modes") or {}
    for entry in document.get("renamed") or ():
        frozen = str(entry["frozen"])
        src = str(entry["src"])
        live = frozen if Path(frozen).exists() or Path(frozen).is_symlink() else src
        sealed = bool(document.get("sealed")) or _tree_write_sealed(live)
        if sealed and frozen not in modes and src not in modes:
            raise MigrateError(
                "SEALED_MODES_MISSING",
                "sealed group %s has no recorded POSIX modes" % live,
            )
    return modes


def restore_sealed_posix(document):
    """Restore recorded modes on the live path, including a bind already renamed back."""
    modes = require_sealed_modes(document)
    restored = []
    for entry in document.get("renamed") or ():
        frozen = str(entry["frozen"])
        src = str(entry["src"])
        key = frozen if frozen in modes else src if src in modes else None
        if key is None:
            continue
        live = frozen if Path(frozen).exists() or Path(frozen).is_symlink() else src
        restored.append(restore_posix_modes(live, modes[key]))
    return restored


def owned_rollback_tags(document, tx_id):
    """The complete owned rollback-tag set, derived from every existed service."""
    owned = {}
    mapped = document.get("rollback_tags") or {}
    for name, snapshot in sorted((document.get("services") or {}).items()):
        if not snapshot.get("existed"):
            continue
        canonical = freeze_rollback_tag(tx_id, name, _frozen_project(document))
        recorded = snapshot.get("rollback_tag") or ""
        if recorded != canonical:
            raise MigrateError(
                "ROLLBACK_COMPOSE_DRIFT",
                "service %s rollback tag is not the frozen transaction tag" % name,
            )
        if name in mapped and mapped.get(name) != canonical:
            raise MigrateError(
                "ROLLBACK_TAG_MISMATCH",
                "rollback tag map for %s does not match the frozen service" % name,
            )
        if ":latest" in canonical or canonical.endswith(":latest"):
            raise MigrateError("SHARED_LATEST_MUTATION", "rollback tag %s would touch a shared tag" % canonical)
        owned[name] = canonical
    for name, tag in mapped.items():
        if name not in owned:
            raise MigrateError("ROLLBACK_TAG_MISMATCH", "rollback tag map names unknown service %s" % name)
        if tag != owned[name] or ":latest" in str(tag):
            raise MigrateError(
                "SHARED_LATEST_MUTATION" if ":latest" in str(tag) else "ROLLBACK_TAG_MISMATCH",
                "rollback tag %s is not owned by this freeze" % tag,
            )
    return owned


def _image_tag_absent(docker, tag):
    """True only when inspect proves the tag is absent. Other failures refuse."""
    rc, out, err = docker.run(["image", "inspect", tag])
    if rc == 0:
        return False
    text = ("%s %s" % (out or "", err or "")).lower()
    if "no such image" in text:
        return True
    raise MigrateError(
        "ROLLBACK_TAG_CLEANUP_FAILED",
        "cannot prove rollback tag %s is absent: %s" % (tag, (err or out or "").strip()),
    )


def _unlink_freeze_residue(path, authority_root):
    """Unlink one residue file and prove the parent directory with `fsync`."""
    path = Path(path)
    if path.is_symlink() or path.is_file():
        path.unlink()
        safe_fsync_dir(authority_root)
        return True
    if path.exists():
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "freeze residue is not a regular file: %s" % path)
    return False


def cleanup_freeze_residue(docker, authority_root, document, tx_id):
    """Drop owned rollback tags, the rollback compose, the fence proof and the freeze state."""
    removed = {"rollback_tags": [], "rollback_compose": False, "pre_freeze_state": False,
               "storage_fence_verified": False}
    tags = owned_rollback_tags(document, tx_id)
    try:
        for name, tag in sorted(tags.items()):
            if _image_tag_absent(docker, tag):
                removed["rollback_tags"].append(tag)
                continue
            rc, out, err = docker.run(["image", "rm", tag])
            if rc != 0:
                raise MigrateError("ROLLBACK_TAG_CLEANUP_FAILED", "cannot drop rollback tag %s: %s" % (tag, err.strip()))
            if not _image_tag_absent(docker, tag):
                raise MigrateError("ROLLBACK_TAG_CLEANUP_FAILED", "rollback tag %s is still present" % tag)
            removed["rollback_tags"].append(tag)
        compose = br.rollback_compose_path(authority_root, tx_id)
        if compose.is_symlink():
            raise MigrateError("UNFREEZE_RESIDUE", "rollback compose path must not be a symlink")
        if _unlink_freeze_residue(compose, authority_root):
            removed["rollback_compose"] = True
        proof = Path(str(authority_root)) / STORAGE_FENCE_VERIFIED_NAME
        if proof.is_symlink():
            raise MigrateError("UNFREEZE_RESIDUE", "storage fence proof must not be a symlink")
        if _unlink_freeze_residue(proof, authority_root):
            removed["storage_fence_verified"] = True
        state = freeze_state_path(authority_root)
        if state.is_symlink():
            raise MigrateError("UNFREEZE_RESIDUE", "%s must not be a symlink" % FREEZE_STATE_NAME)
        if _unlink_freeze_residue(state, authority_root):
            removed["pre_freeze_state"] = True
    except BaseException:
        try:
            safe_fsync_dir(authority_root)
        except Exception:
            pass
        raise
    return removed


def count_freeze_residue(docker, authority_root, tx_id, rollback_tags=()):
    """Residue counters after a completed unfreeze. Unknown inspect failures count as residue."""
    residue = {
        "pre_freeze_state": int(freeze_state_path(authority_root).exists()),
        "rollback_compose": int(br.rollback_compose_path(authority_root, tx_id).exists()),
        "rollback_tag": 0,
        "storage_fence_verified": int((Path(str(authority_root)) / STORAGE_FENCE_VERIFIED_NAME).exists()),
    }
    for tag in rollback_tags:
        rc, out, err = docker.run(["image", "inspect", tag])
        if rc == 0:
            residue["rollback_tag"] += 1
        elif "no such image" not in ("%s %s" % (out or "", err or "")).lower():
            residue["rollback_tag"] += 1
    return residue


def freeze_residue_total(residue):
    return sum(int(value) for value in residue.values())


def class_b_compensation(manifest, document):
    """Class B is the persisted failure, never a caller flag."""
    if (manifest or {}).get("challenge_state") == "freezing_failed":
        return True
    if (document or {}).get("stage") == "freezing_failed":
        return True
    return False


def _persist_unfreeze_progress(authority_root, document, progress):
    _reload_freeze_document(authority_root, document)
    document[UNFREEZE_PROGRESS_KEY] = dict(progress)
    write_pre_freeze_state(authority_root, document)
    return document[UNFREEZE_PROGRESS_KEY]


def _bind_unfreeze_preimage(manifest, document, *, tx_id, project):
    if str(document.get("tx_id")) != str(tx_id):
        raise MigrateError("AUTHORITY_CONFLICT", "freeze state tx_id does not match the unfreeze transaction")
    if str(document.get("project") or "") != str(project):
        raise MigrateError("AUTHORITY_CONFLICT", "freeze state project does not match the unfreeze project")
    if manifest.get("project") not in (None, "", project):
        raise MigrateError("AUTHORITY_CONFLICT", "manifest project does not match the unfreeze project")
    intent = manifest.get("freeze_intent") or {}
    if intent.get("tx_id") not in (None, "", tx_id):
        raise MigrateError("AUTHORITY_CONFLICT", "freeze intent tx_id does not match the unfreeze transaction")
    if manifest.get("freeze_seq") not in (None, "") and document.get("freeze_seq") not in (None, ""):
        if int(manifest.get("freeze_seq")) != int(document.get("freeze_seq")):
            raise MigrateError("AUTHORITY_CONFLICT", "freeze_seq does not match the manifest")
    return {
        "tx_id": str(tx_id),
        "project": str(project),
        "freeze_seq": document.get("freeze_seq"),
        "generation": mf.current_generation(manifest),
    }


class unfreeze_lock:
    """Serialize the whole unfreeze, including post-commit cleanup."""

    def __init__(self, authority_root):
        self.path = Path(str(authority_root)) / UNFREEZE_LOCK_NAME
        self.fd = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None
        return False


def _finish_committed_cleanup(docker, authority_root, document, tx_id, progress):
    owned = owned_rollback_tags(document, tx_id)
    removed = cleanup_freeze_residue(docker, authority_root, document, tx_id)
    residue = count_freeze_residue(
        docker, authority_root, tx_id, rollback_tags=list(owned.values()),
    )
    if freeze_residue_total(residue):
        raise MigrateError("FREEZE_RESIDUE_REMAINS", "unfreeze residue remains: %s" % residue)
    return {
        "ok": True,
        "tx_id": tx_id,
        "resumed": True,
        "steps": {
            "generation": progress.get("generation"),
            "bumped": bool(progress.get("bumped")),
            "residue": removed,
        },
        "shared_latest_touched": False,
    }


def require_fstab_recovery_record(fstab_state):
    """A Stage 1 fstab write without its owned rows cannot be undone safely."""
    branches = set((fstab_state or {}).get("stage1_branches") or ()) - {"native"}
    if (branches or (fstab_state or {}).get("creation_intent")) and not (fstab_state or {}).get("owned_entries"):
        raise MigrateError(
            "FREEZE_RECOVERY_INCOMPLETE", "Stage 1 changed the host fstab but recorded no owned entry",
        )


def _restore_fstab_once(authority_root, document, *, dir_sync=None, host=None):
    """Restore the owned fstab rows once; a resumed unfreeze skips a recorded restore.

    The restore passes the freeze-time `original_lines`, so a row that already
    equals its original counts as restored, and the completion is persisted in
    `pre_freeze_state.json` before later steps can fail and be retried.
    """
    fstab_state = document.get("fstab") or {}
    if not fstab_state.get("path"):
        return None
    if fstab_state.get("restored") is True:
        return {"path": str(fstab_state["path"]), "removed": False, "resumed": True,
                "removed_entries": [], "unrestored_mounts": []}
    require_fstab_recovery_record(fstab_state)
    result = restore_fstab_host(
        fstab_state["path"], fstab_state.get("owned_entries") or [],
        created_by_mega2=bool(fstab_state.get("created_by_mega2")),
        original_lines=fstab_state.get("original_lines") or None,
        host=host,
    )
    if authority_root is not None and freeze_state_path(authority_root).is_file():
        candidate = copy.deepcopy(document)
        candidate.setdefault("fstab", {})["restored"] = True
        try:
            _sync_freeze_state_durable(authority_root, candidate, dir_sync=dir_sync)
        except mf.ManifestSyncError as exc:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab restore record is not durable: %s" % exc) from exc
        document.clear()
        document.update(candidate)
    return result


def resign_unfrozen_artifact(manifest_path, document):
    """Carry the committed generation into the data volume the freeze had signed."""
    recorded = document.get("authority_artifact")
    if not recorded:
        return None
    current = mf.load_manifest(manifest_path)
    try:
        return br.resign_authority_artifact(
            Path(str(recorded)).parent, current, generation=mf.current_generation(current),
            manifest_bytes=Path(manifest_path).read_bytes(),
        )
    except (br.BackupError, OSError) as exc:
        raise MigrateError("AUTHORITY_CONFLICT", "the data volume authority artifact was not re-signed: %s" % exc) from exc


def run_unfreeze(
    *,
    manifest_path,
    authority_root,
    docker,
    pg,
    tx_id,
    managed_roles,
    host,
    system="Linux",
    managed_dbs=(),
    maintenance_db=None,
    unrelated_db=None,
    unrelated_pg=None,
    project="mega2",
    bump_generation=None,
    dir_sync=None,
    reader=None,
    statvfs=os.statvfs,
    fsync_dir=mf.fsync_dir,
    rendered_compose=None,
):
    """The whole non-revoke unfreeze: project-locked, serialized and resumable after a committed generation."""
    held = _hold_unfreeze_project_lock(manifest_path, authority_root, docker, project)
    try:
        with unfreeze_lock(authority_root):
            if mf.pending_sync(manifest_path):
                mf.activate_generation(manifest_path, dir_sync=dir_sync)
            manifest_document = mf.load_manifest(manifest_path)
            state_path = freeze_state_path(authority_root)
            document = read_pre_freeze_state(authority_root) if state_path.is_file() else None
            progress = (document or {}).get(UNFREEZE_PROGRESS_KEY) or {}
            if document is not None and progress.get("phase") in ("committing", "committed"):
                _bind_unfreeze_preimage(manifest_document, document, tx_id=tx_id, project=project)
                if (manifest_document.get("challenge_state") or "clean") == "clean":
                    if progress.get("phase") == "committing":
                        progress = dict(progress)
                        progress["phase"] = "committed"
                        progress["generation"] = mf.current_generation(manifest_document)
                        _persist_unfreeze_progress(authority_root, document, progress)
                    resign_unfrozen_artifact(manifest_path, document)
                    return _finish_committed_cleanup(docker, authority_root, document, tx_id, progress)
            if document is None:
                raise MigrateError("FREEZE_STATE_MISSING", "no %s under the authority root" % FREEZE_STATE_NAME)
            authority = unfreeze_authority(manifest_path, authority_root, docker=docker)
            document_now = mf.load_manifest(manifest_path) or {}
            if document_now.get("active_grant") not in (None, "", {}) or document_now.get("challenge_state") == "migrated-out":
                raise MigrateError("AUTHORITY_STATE_BLOCKED", "active_grant forbids migrate_unfreeze")
            manifest_document = mf.load_manifest(manifest_path)
            _reload_freeze_document(authority_root, document)
            bound = _bind_unfreeze_preimage(manifest_document, document, tx_id=tx_id, project=project)
            compensate = class_b_compensation(manifest_document, document)
            bump = not compensate
            if bump_generation is not None and bool(bump_generation) != bump:
                raise MigrateError(
                    "UNFREEZE_GENERATION_OVERRIDE",
                    "generation bump is derived from the persisted freeze state",
                )
            maintenance = maintenance_db or (document.get("external_pg_lock_state") or {}).get("maintenance_db")
            probe_unrelated = plan_external_pg_recovery(
                pg, document, managed_roles, maintenance_db=maintenance,
                unrelated_db=unrelated_db, unrelated_pg=unrelated_pg,
            )
            require_fstab_recovery_record(document.get("fstab"))
            freeze_dropin_records(document)
            lvm_volumes(document)
            verify_frozen_compose(document, rendered_compose)
            renamed = reconcile_planned_renames(document)
            if renamed != list(document.get("renamed") or ()):
                document["renamed"] = renamed
                write_pre_freeze_state(authority_root, document)
            steps = {}
            volumes = [unfreeze_lvm_group_rw(item, host=host) for item in lvm_volumes(document)]
            if volumes:
                steps["lvm"] = volumes[0] if len(volumes) == 1 else volumes
            dropins = cleanup_recorded_dropins(
                authority_root, document, host=host, dir_sync=dir_sync, fsync_dir=fsync_dir,
            )
            if dropins:
                steps["dropin"] = dropins[0] if len(dropins) == 1 else dropins
                _reload_freeze_document(authority_root, document)
            if (document.get("fstab") or {}).get("path"):
                steps["fstab"] = _restore_fstab_once(
                    authority_root, document, dir_sync=dir_sync, host=host if system == "Darwin" else None,
                )
            mounts = sorted((document.get("mount_groups") or {}).keys())
            steps["remount"] = [
                remount_group_rw(mount, system=system, host=host, statvfs=statvfs) for mount in mounts
            ]
            steps["posix"] = restore_sealed_posix(document)
            steps["rename"] = restore_frozen_renames(document.get("renamed") or [], fsync_dir=fsync_dir)
            lock_state = document.get("external_pg_lock_state") or {}
            if probe_unrelated is None:
                steps["pg"] = {"skipped": "no_external_pg"}
            else:
                steps["pg_barrier"] = prepare_external_pg_restore(
                    pg, lock_state, managed_roles, maintenance_db=maintenance,
                )
                probe_unrelated()
                steps["pg"] = restore_external_pg_state(
                    pg, lock_state, maintenance_db=maintenance, unrelated_db=unrelated_db,
                )
                steps["pg"]["unrelated"] = dict(probe_unrelated(), live=True, unrelated_db=str(unrelated_db))
            steps["services"] = restore_frozen_services(
                docker, authority_root, document, tx_id, project=project, rendered_compose=rendered_compose,
            )
            steps["pin"] = refresh_pinned_after_unfreeze(docker, authority_root, document, project=project)
            current = mf.load_manifest(manifest_path)
            if mf.current_generation(current) != bound["generation"]:
                raise MigrateError("AUTHORITY_CONFLICT", "manifest generation changed during unfreeze")
            if (current.get("challenge_state") or "") not in ("cutover-frozen", "freezing_failed"):
                raise MigrateError("AUTHORITY_STATE_BLOCKED", "challenge_state changed during unfreeze")
            progress = {
                "phase": "committing",
                "tx_id": str(tx_id),
                "project": str(project),
                "freeze_seq": document.get("freeze_seq"),
                "generation_before": bound["generation"],
                "bump": bump,
                "bumped": False,
            }
            _persist_unfreeze_progress(authority_root, document, progress)
            committed = mf.commit_unfreeze_generation(
                manifest_path, current, dir_sync=dir_sync, bump=bump,
            )
            progress["phase"] = "committed"
            progress["generation"] = committed["generation"]
            progress["bumped"] = bool(committed.get("bumped"))
            _persist_unfreeze_progress(authority_root, document, progress)
            steps["generation"] = committed["generation"]
            steps["bumped"] = committed["bumped"]
            steps["authority_artifact"] = resign_unfrozen_artifact(manifest_path, document)
            owned = owned_rollback_tags(document, tx_id)
            steps["residue"] = cleanup_freeze_residue(docker, authority_root, document, tx_id)
            residue = count_freeze_residue(docker, authority_root, tx_id, rollback_tags=list(owned.values()))
            if freeze_residue_total(residue):
                raise MigrateError("FREEZE_RESIDUE_REMAINS", "unfreeze residue remains: %s" % residue)
            return {
                "ok": True,
                "tx_id": tx_id,
                "authority": {"op": authority["op"], "allowed": True},
                "steps": steps,
                "shared_latest_touched": False,
            }
    finally:
        for handle in reversed(held):
            upd.release_dual_lock(handle)


def _command_error(exc):
    code = getattr(exc, "code", None) or "UNFREEZE_FAILED"
    message = getattr(exc, "message", None) or str(exc)
    return MigrateError(code, message)


def unfreeze_command(options, *, drivers=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        if not drivers:
            drivers = production_unfreeze_drivers()
        result = run_unfreeze(**drivers)
    except (MigrateError, br.BackupError, mf.AuthorityError, mf.ManifestSyncError) as exc:
        translated = exc if isinstance(exc, MigrateError) else _command_error(exc)
        print(json.dumps(translated.as_dict()), file=err)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0



FROZEN_STATS_FIELDS = ("tup_inserted", "tup_updated", "tup_deleted")


STATS_WINDOW_SECONDS = 1


FROZEN_STATS_CLEAR_SQL = "SELECT pg_stat_clear_snapshot()"


FROZEN_STATS_SQL = (
    "SELECT datname, tup_inserted, tup_updated, tup_deleted, stats_reset "
    "FROM pg_stat_database WHERE datname = ANY(%s)"
)


FROZEN_PREPARED_XACTS_SQL = "SELECT gid, database FROM pg_prepared_xacts WHERE database = ANY(%s)"


VIEWS_DATABASE_SQL = "SELECT datname FROM pg_database WHERE datname = %s"


INSTANCE_IDENTITY_SQL = (
    "SELECT COALESCE(inet_server_addr()::text, 'local') AS server_addr, "
    "COALESCE(inet_server_port(), 0) AS server_port, "
    "pg_postmaster_start_time() AS started_at"
)


BACKEND_PID_SQL = "SELECT pg_backend_pid() AS pid"


READONLY_PROBE_INSERT_SQL = "INSERT INTO pg_catalog.pg_database (datname) VALUES ('mega2_export_probe')"


READONLY_PROBE_TEMP_SQL = "CREATE TEMP TABLE mega2_export_probe (id integer)"


READONLY_PROBE_BEGIN_SQL = "BEGIN TRANSACTION READ ONLY"


READONLY_PROBE_END_SQL = "ROLLBACK"


READONLY_SQLSTATE = "25006"


REVOKE_CONNECT_SQLSTATE = "42501"


MANAGED_ROLE_ATTRIBUTE_SQL = (
    "SELECT r.rolname, d.datname, r.rolsuper, "
    "has_database_privilege(r.rolname, d.datname, 'CONNECT') AS can_connect "
    "FROM pg_roles r CROSS JOIN pg_database d "
    "WHERE r.rolname = ANY(%s) AND d.datname = ANY(%s)"
)


UNRELATED_DB_EXISTS_SQL = "SELECT datname FROM pg_database WHERE datname = %s"


UNRELATED_CURRENT_SQL = "SELECT current_database() AS db"


UNRELATED_LIVE_READ_SQL = "SELECT 1 AS live"


UNRELATED_LIVE_DDL_SQL = "CREATE TEMP TABLE pg_temp.mega2_freeze_live (token text)"


UNRELATED_LIVE_WRITE_SQL = "INSERT INTO pg_temp.mega2_freeze_live (token) VALUES (%s)"


UNRELATED_LIVE_SELECT_SQL = "SELECT token FROM pg_temp.mega2_freeze_live"


UNRELATED_LIVE_DROP_SQL = "DROP TABLE IF EXISTS pg_temp.mega2_freeze_live"


UNRELATED_LIVE_TOKEN = "mega2-freeze-live-sentinel"


def _sqlstate(exc):
    """Connection and statement failures must expose `sqlstate` or `pgcode`."""
    for attr in ("sqlstate", "pgcode"):
        value = getattr(exc, attr, None)
        if value:
            return str(value)
    return ""


def _require_rows(rows, code, message):
    if rows is None:
        raise MigrateError(code, message)
    return list(rows)


def _clock_fn(clock):
    return time.monotonic if clock is None else clock


def _sleep_fn(sleep):
    return time.sleep if sleep is None else sleep


def resolve_managed_probe_databases(pg, managed_dbs):
    """Bind the probe set to the caller list and to `views` when that database exists."""
    databases = []
    for raw in managed_dbs or ():
        name = str(raw)
        sql_identifier(name)
        if name not in databases:
            databases.append(name)
    if not databases:
        raise MigrateError("EXTERNAL_PG_MANAGED_DBS_MISSING", "no managed database was supplied")
    if "views" not in databases:
        rows = pg.query(VIEWS_DATABASE_SQL, ("views",))
        if rows:
            raise MigrateError(
                "EXTERNAL_PG_STATS_MISSING",
                "managed database views is present on the instance and must be included",
            )
    return databases


def read_instance_identity(endpoint):
    """Return the server identity tuple from a query endpoint or an open session."""
    rows = _require_rows(
        endpoint.query(INSTANCE_IDENTITY_SQL, ()),
        "EXTERNAL_PG_INSTANCE_UNPROVEN",
        "instance identity query returned no result",
    )
    if not rows or not isinstance(rows[0], dict):
        raise MigrateError("EXTERNAL_PG_INSTANCE_UNPROVEN", "instance identity row is missing")
    row = rows[0]
    identity = (
        str(row.get("server_addr") or ""),
        str(row.get("server_port") if row.get("server_port") is not None else ""),
        str(row.get("started_at") or ""),
    )
    if not all(identity):
        raise MigrateError("EXTERNAL_PG_INSTANCE_UNPROVEN", "instance identity fields are incomplete")
    return identity


def read_backend_pid(session):
    rows = _require_rows(
        session.query(BACKEND_PID_SQL, ()),
        "EXTERNAL_PG_UNRELATED_DB_READ_FAILED",
        "backend pid query returned no result",
    )
    if not rows or rows[0].get("pid") is None:
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_READ_FAILED", "backend pid is missing")
    return int(rows[0].get("pid"))


def assert_no_frozen_prepared_xacts(pg, managed_dbs, *, phase="migrate-export-frozen"):
    """AC6: every managed database, including `views`, reports zero prepared rows."""
    databases = [str(db) for db in managed_dbs]
    if not databases:
        raise MigrateError("EXTERNAL_PG_MANAGED_DBS_MISSING", "no managed database was supplied")
    rows = _require_rows(
        pg.query(FROZEN_PREPARED_XACTS_SQL, (databases,)),
        "EXTERNAL_PG_PREPARED_XACTS_UNPROVEN",
        "pg_prepared_xacts returned no result during %s" % phase,
    )
    if rows:
        offenders = sorted({str(row.get("database") or "?") for row in rows if isinstance(row, dict)})
        raise MigrateError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "pg_prepared_xacts is not empty for %s (%d row(s)) during %s"
            % (",".join(offenders) or ",".join(databases), len(rows), phase),
        )
    return {"phase": phase, "databases": databases, "prepared_xacts": 0}


def sample_frozen_counters(pg, managed_dbs):
    """Snapshot `tup_*` and `stats_reset` after clearing any cached statistics."""
    databases = [str(db) for db in managed_dbs]
    pg.query(FROZEN_STATS_CLEAR_SQL, ())
    rows = _require_rows(
        pg.query(FROZEN_STATS_SQL, (databases,)),
        "EXTERNAL_PG_STATS_MISSING",
        "pg_stat_database returned no result",
    )
    snapshot = {}
    for row in rows:
        name = str(row.get("datname"))
        counters = {}
        for field in FROZEN_STATS_FIELDS:
            raw = row.get(field)
            if raw is None:
                raise MigrateError(
                    "EXTERNAL_PG_STATS_MISSING",
                    "pg_stat_database.%s is null for %s" % (field, name),
                )
            counters[field] = int(raw)
        if "stats_reset" not in row:
            raise MigrateError(
                "EXTERNAL_PG_STATS_MISSING",
                "pg_stat_database.stats_reset is missing for %s" % name,
            )
        counters["stats_reset"] = row.get("stats_reset")
        snapshot[name] = counters
    missing = [db for db in databases if db not in snapshot]
    if missing:
        raise MigrateError(
            "EXTERNAL_PG_STATS_MISSING", "no pg_stat_database row for %s" % ",".join(missing)
        )
    return snapshot


def assert_frozen_counter_quiescence(before, after, managed_dbs, *, phase="migrate-export-frozen"):
    """AC1/AC2: every managed database, including `views`, shows no counter movement."""
    expected = [str(db) for db in managed_dbs]
    if set(before or {}) != set(expected) or set(after or {}) != set(expected):
        raise MigrateError(
            "EXTERNAL_PG_STATS_MISSING",
            "t0/t1 snapshots must name exactly %s" % ",".join(expected),
        )
    delta_total = 0
    reset_changed = 0
    per_database = {}
    for database in expected:
        first = before[database]
        current = after[database]
        database_delta = 0
        for field in FROZEN_STATS_FIELDS:
            if field not in first or field not in current:
                raise MigrateError("EXTERNAL_PG_STATS_MISSING", "missing %s for %s" % (field, database))
            database_delta += abs(int(current[field]) - int(first[field]))
        per_database[database] = database_delta
        delta_total += database_delta
        if "stats_reset" not in first or "stats_reset" not in current:
            raise MigrateError("EXTERNAL_PG_STATS_MISSING", "missing stats_reset for %s" % database)
        if current.get("stats_reset") != first.get("stats_reset"):
            reset_changed += 1
    if delta_total != 0 or reset_changed:
        raise MigrateError(
            "EXTERNAL_PG_FREEZE_ACTIVITY",
            "the frozen managed databases still changed: tup_delta=%d stats_reset_changed=%d (%s)"
            % (delta_total, reset_changed, phase),
        )
    return {
        "phase": phase,
        "databases": list(expected),
        "tup_delta": delta_total,
        "stats_reset_changed": reset_changed,
        "per_database": per_database,
    }


def await_stats_window(clock, sleep, started):
    """Wait until the observation clock is at least one second past `started`."""
    now = clock()
    remaining = STATS_WINDOW_SECONDS - (now - started)
    if remaining > 0:
        sleep(remaining)
        now = clock()
    if (now - started) < STATS_WINDOW_SECONDS:
        raise MigrateError(
            "EXTERNAL_PG_STATS_WINDOW_UNPROVEN",
            "the t0 to t1 statistics window did not advance by at least one second",
        )
    return now


def probe_readonly_transaction_channel(pg, managed_dbs, *, connect=None):
    """AC4: a read-only transaction must reject both INSERT and CREATE TEMP TABLE.

    This probe shows that the session transaction is read-only. It is not, by
    itself, proof that `REVOKE CONNECT` froze the database. Each session is
    closed before the next database is opened.
    """
    databases = [str(db) for db in managed_dbs]
    if not databases:
        raise MigrateError("EXTERNAL_PG_MANAGED_DBS_MISSING", "no managed database was supplied")
    if connect is None:
        connect = getattr(pg, "connect_database", None)
    if connect is None:
        raise MigrateError(
            "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN",
            "a per-database connection factory is required",
        )
    outcome = {"databases": databases, "insert_success": 0, "create_temp_success": 0, "refused": 0}
    statements = (("insert_success", READONLY_PROBE_INSERT_SQL), ("create_temp_success", READONLY_PROBE_TEMP_SQL))
    for database in databases:
        sql_identifier(database)
        session = connect(database)
        try:
            current = session.query("SELECT current_database() AS db", ())
            if not current or current[0].get("db") != database:
                raise MigrateError(
                    "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN",
                    "read-only session for %s is not on that database" % database,
                )
            executor = session.execute
            for key, statement in statements:
                try:
                    executor(READONLY_PROBE_BEGIN_SQL, ())
                except Exception as exc:
                    raise MigrateError(
                        "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN",
                        "read-only transaction did not start for %s: %s" % (database, type(exc).__name__),
                    ) from exc
                try:
                    executor(statement, ())
                except Exception as exc:
                    if _sqlstate(exc) != READONLY_SQLSTATE:
                        try:
                            executor(READONLY_PROBE_END_SQL, ())
                        except Exception:
                            pass
                        raise MigrateError(
                            "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN",
                            "read-only probe on %s failed without SQLSTATE %s: %s"
                            % (database, READONLY_SQLSTATE, type(exc).__name__),
                        ) from exc
                    outcome["refused"] += 1
                else:
                    outcome[key] += 1
                try:
                    executor(READONLY_PROBE_END_SQL, ())
                except Exception as exc:
                    raise MigrateError(
                        "EXTERNAL_PG_READONLY_CHANNEL_UNPROVEN",
                        "read-only probe rollback failed for %s: %s" % (database, type(exc).__name__),
                    ) from exc
        finally:
            _close_quietly(session)
    if outcome["insert_success"] != 0 or outcome["create_temp_success"] != 0:
        raise MigrateError(
            "EXTERNAL_PG_READONLY_CHANNEL_WRITABLE",
            "the read-only transaction channel accepted a write: insert=%d create_temp=%d"
            % (outcome["insert_success"], outcome["create_temp_success"]),
        )
    return outcome


def probe_business_dsn_revoke_refusal(connect, dsn_role, managed_dbs, *, managed_roles=None, database=None):
    """AC3: only a connection-stage SQLSTATE 42501 proves `REVOKE CONNECT`.

    `dsn_role` must be one of `managed_roles` when that list is supplied.
    `connect(role, database)` must open a new connection as that role and raise
    before returning a session. The exception must expose `sqlstate` or `pgcode`.
    A handle that is returned, or a permission error raised after login, is not
    proof of `REVOKE CONNECT`.
    """
    if connect is None or not dsn_role:
        raise MigrateError(
            "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN",
            "business DSN connector and role are required",
        )
    role = str(dsn_role)
    if managed_roles is not None and role not in managed_role_names(managed_roles):
        raise MigrateError(
            "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN",
            "business DSN role %s is not a managed business login" % role,
        )
    databases = [str(database)] if database else [str(db) for db in managed_dbs]
    if not databases:
        raise MigrateError("EXTERNAL_PG_MANAGED_DBS_MISSING", "no managed database was supplied")
    refused = {}
    for name in databases:
        handle = None
        try:
            handle = connect(role, name)
        except Exception as exc:
            if getattr(exc, "after_login", False) or _sqlstate(exc) != REVOKE_CONNECT_SQLSTATE:
                raise MigrateError(
                    "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN",
                    "connection error for %s on %s is not a connection-stage SQLSTATE %s (%s)"
                    % (role, name, REVOKE_CONNECT_SQLSTATE, type(exc).__name__),
                ) from exc
            refused[name] = {"refused": True, "sqlstate": REVOKE_CONNECT_SQLSTATE, "role": role}
            continue
        _close_quietly(handle)
        raise MigrateError(
            "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN",
            "business DSN role %s still connects to %s after REVOKE CONNECT" % (role, name),
        )
    return refused


def probe_unrelated_database_rw(connect, unrelated_db, managed_dbs, *, expected_identity=None):
    """AC5: one fresh session on `B` performs a real `pg_temp` read and write.

    Temporary objects are schema-qualified. Cleanup drops only a temp table this
    call created, and the session is closed in `finally`. A permanent table of
    the same name is never dropped.
    """
    if connect is None or unrelated_db is None or str(unrelated_db).strip() == "":
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_MISSING", "unrelated database B was not configured")
    marker = str(unrelated_db)
    sql_identifier(marker)
    if marker in {str(db) for db in managed_dbs}:
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_MISSING", "database %s is managed, not unrelated" % marker)
    session = connect()
    created = False
    try:
        current = session.query(UNRELATED_CURRENT_SQL, ())
        if not current or current[0].get("db") != marker:
            raise MigrateError(
                "EXTERNAL_PG_UNRELATED_DB_READ_FAILED",
                "session is not connected to unrelated database %s" % marker,
            )
        identity = read_instance_identity(session)
        if expected_identity is not None and identity != tuple(expected_identity):
            raise MigrateError(
                "EXTERNAL_PG_UNRELATED_DB_INSTANCE_MISMATCH",
                "unrelated database %s is not on the managed instance" % marker,
            )
        pid = read_backend_pid(session)
        exists = session.query(UNRELATED_DB_EXISTS_SQL, (marker,))
        if not exists:
            raise MigrateError("EXTERNAL_PG_UNRELATED_DB_MISSING", "unrelated database %s is not visible" % marker)
        live = session.query(UNRELATED_LIVE_READ_SQL, ())
        if not live:
            raise MigrateError("EXTERNAL_PG_UNRELATED_DB_READ_FAILED", "unrelated database %s did not answer" % marker)
        try:
            session.execute(UNRELATED_LIVE_DDL_SQL, ())
        except Exception as exc:
            raise MigrateError(
                "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED",
                "unrelated database %s could not create its temp table: %s" % (marker, type(exc).__name__),
            ) from exc
        created = True
        session.execute(UNRELATED_LIVE_WRITE_SQL, (UNRELATED_LIVE_TOKEN,))
        rows = session.query(UNRELATED_LIVE_SELECT_SQL, ())
        tokens = [str(row.get("token")) for row in rows or () if isinstance(row, dict)]
        if UNRELATED_LIVE_TOKEN not in tokens:
            raise MigrateError(
                "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED",
                "unrelated database %s lost its temp write" % marker,
            )
        return {
            "database": marker,
            "read": True,
            "write": True,
            "rows": len(tokens),
            "identity": identity,
            "pid": pid,
            "session_id": id(session),
        }
    finally:
        if created:
            try:
                session.execute(UNRELATED_LIVE_DROP_SQL, ())
            except Exception:
                pass
        _close_quietly(session)


def probe_managed_role_attributes(pg, managed_dbs, managed_roles):
    """AC8: every role/database pair is present; `rolsuper` and `CONNECT` are false."""
    databases = [str(db) for db in managed_dbs]
    roles = managed_role_names(managed_roles)
    rows = _require_rows(
        pg.query(MANAGED_ROLE_ATTRIBUTE_SQL, (roles, databases)),
        "EXTERNAL_PG_ROLE_ATTRIBUTES",
        "managed role attribute query returned no result",
    )
    seen = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("datname") in (None, ""):
            raise MigrateError(
                "EXTERNAL_PG_ROLE_ATTRIBUTES",
                "role attribute rows must select d.datname",
            )
        key = (str(row.get("rolname")), str(row.get("datname")))
        if row.get("rolsuper") is None or row.get("can_connect") is None:
            raise MigrateError(
                "EXTERNAL_PG_ROLE_ATTRIBUTES",
                "role attribute flags are missing for %s@%s" % key,
            )
        seen[key] = row
    missing = [
        "%s@%s" % (role, database)
        for role in roles
        for database in databases
        if (role, database) not in seen
    ]
    if missing:
        raise MigrateError(
            "EXTERNAL_PG_ROLE_ATTRIBUTES",
            "managed role attribute rows are missing: %s" % ",".join(missing),
        )
    supers = [str(row.get("rolname")) for row in seen.values() if row.get("rolsuper")]
    connects = [
        "%s@%s" % (row.get("rolname"), row.get("datname"))
        for row in seen.values()
        if row.get("can_connect")
    ]
    if supers or connects:
        raise MigrateError(
            "EXTERNAL_PG_ROLE_ATTRIBUTES",
            "managed roles still hold privileges: rolsuper=%s connect=%s"
            % (",".join(supers) or "0", ",".join(connects) or "0"),
        )
    return {
        "databases": databases,
        "roles": roles,
        "rows": len(seen),
        "superuser_true": len(supers),
        "connect_true": len(connects),
    }


def external_pg_freeze_probes(
    *,
    pg,
    managed_dbs,
    managed_roles,
    unrelated_db,
    unrelated_connect,
    business_connect,
    business_dsn_role,
    counters_before=None,
    counters_before_at=None,
    clock=None,
    sleep=None,
    phase="migrate-export-frozen",
):
    """Run every independent PG probe. A missing driver is not a successful freeze.

    Driver contract:
    - `pg.query` / `pg.execute` talk to the managed instance. Statistics reads
      must observe a fresh snapshot; this helper calls `pg_stat_clear_snapshot()`
      before each sample. Two samples inside one cached transaction are not
      acceptable.
    - `pg.connect_database(name)` returns a fresh session with `query`,
      `execute` and `close`. The session is used for the read-only channel and
      is closed afterwards.
    - `business_connect(role, database)` opens a new connection as `role` and
      raises before returning a session when `CONNECT` is revoked. The
      exception exposes `sqlstate` or `pgcode`. `role` must be a managed
      business login.
    - `unrelated_connect()` returns a fresh session on database `B` of the same
      instance. The session exposes `query`, `execute` and `close`. A reused
      session, a foreign instance, or a failed second connection is refused.
    - `clock()` returns seconds. `sleep(seconds)` advances that clock. When the
      caller supplies `counters_before`, it may also supply `counters_before_at`
      as the t0 timestamp of that sample.
    """
    clock = _clock_fn(clock)
    sleep = _sleep_fn(sleep)
    databases = resolve_managed_probe_databases(pg, managed_dbs)
    roles = managed_role_names(managed_roles)
    if business_connect is None or not business_dsn_role:
        raise MigrateError(
            "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN",
            "business DSN connector and role are required",
        )
    if str(business_dsn_role) not in roles:
        raise MigrateError(
            "EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN",
            "business DSN role %s is not a managed business login" % business_dsn_role,
        )
    if unrelated_connect is None:
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_MISSING", "unrelated database connector is required")
    if counters_before is not None and set(counters_before) != set(databases):
        raise MigrateError(
            "EXTERNAL_PG_STATS_MISSING",
            "counters_before must name every managed database",
        )
    prepared = assert_no_frozen_prepared_xacts(pg, databases, phase=phase)
    managed_identity = read_instance_identity(pg)
    if counters_before is not None:
        before = dict(counters_before)
        started = clock() if counters_before_at is None else counters_before_at
    else:
        before = sample_frozen_counters(pg, databases)
        started = clock()
    role_report = probe_managed_role_attributes(pg, databases, roles)
    channel = probe_readonly_transaction_channel(pg, databases)
    refused = probe_business_dsn_revoke_refusal(
        business_connect, business_dsn_role, databases, managed_roles=roles,
    )
    unrelated = probe_unrelated_database_rw(
        unrelated_connect, unrelated_db, databases, expected_identity=managed_identity,
    )
    await_stats_window(clock, sleep, started)
    sampled_at = clock()
    if (sampled_at - started) < STATS_WINDOW_SECONDS:
        raise MigrateError(
            "EXTERNAL_PG_STATS_WINDOW_UNPROVEN",
            "the t1 statistics sample was taken before the one-second window elapsed",
        )
    after = sample_frozen_counters(pg, databases)
    quiescence = assert_frozen_counter_quiescence(before, after, databases, phase=phase)
    try:
        unrelated_again = probe_unrelated_database_rw(
            unrelated_connect, unrelated_db, databases, expected_identity=managed_identity,
        )
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_READ_FAILED",
            "the second connection to unrelated database %s failed: %s" % (unrelated_db, type(exc).__name__),
        ) from exc
    if unrelated_again["session_id"] == unrelated["session_id"] or unrelated_again["pid"] == unrelated["pid"]:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_REUSED_SESSION",
            "unrelated database %s reused a session across the statistics window" % unrelated_db,
        )
    tail = assert_no_frozen_prepared_xacts(pg, databases, phase=phase + "-tail")
    return {
        "stage": phase,
        "prepared_xacts": prepared,
        "prepared_xacts_tail": tail,
        "counters_before": before,
        "counters": after,
        "instance": list(managed_identity),
        "quiescence": quiescence,
        "roles": role_report,
        "readonly_channel": channel,
        "business_dsn_refusal": refused,
        "unrelated_database": unrelated,
        "unrelated_database_tail": unrelated_again,
        "stats_window": {"started": started, "sampled_at": sampled_at},
    }



PREPARED_XACTS_SQL = "SELECT gid, database FROM pg_prepared_xacts WHERE database = ANY(%s)"


STORAGE_SENTINEL_KEY = "mega2:freeze:sentinel"


STORAGE_SENTINEL_VALUE = "W"


STORAGE_PROBE_WRITE_VALUE = "P"


SALTED_MAGIC = b"Salted__"


SALTED_HEADER_BYTES = 16


SALTED_SALT_BYTES = 8


SALTED_PROBE_SALT = bytes(range(1, 9))


SALTED_PROBE_PLAINTEXT = b"0123456789abcdef"


SALTED_PROBE_BODY_BYTES = 32


SALTED_PROBE_PASSPHRASE = b"mega2-salted-probe-passphrase"


SALTED_PROBE_TIMEOUT_SEC = 10


_TRANSPORT_ERRNOS = frozenset(
    getattr(errno, name)
    for name in (
        "ETIMEDOUT", "ECONNRESET", "ECONNREFUSED", "ECONNABORTED", "EPIPE",
        "EMFILE", "ENFILE", "EAGAIN", "EWOULDBLOCK", "EHOSTUNREACH",
        "ENETUNREACH", "ENETDOWN", "EINTR",
    )
    if hasattr(errno, name)
)


_FS_REFUSAL_ERRNOS = frozenset(
    (
        getattr(os, "EROFS", 30),
        getattr(os, "EACCES", 13),
        getattr(os, "EPERM", 1),
    )
)


def _sentinel_text(raw):
    """Normalize one sentinel read: bytes decode, never ``repr()`` them."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return bytes(raw).decode("utf-8", "surrogateescape")
    return str(raw)


def _normalize_snapshot_value(value):
    """Lossless, type-preserving normalization of one captured store value.

    ``default=str`` used to collapse ``b"x"`` and the literal text ``"b'x'"``.
    Bytes are decoded instead, so a binary sentinel W compares equal to the
    textual sentinel W while ``True`` and ``1`` stay distinct.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", "surrogateescape")
    if isinstance(value, str):
        return value
    if value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, (list, tuple)):
        return [_normalize_snapshot_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _normalize_snapshot_value(item) for key, item in value.items()}
    raise MigrateError(
        "STORAGE_PROBE_UNSUPPORTED",
        "the store driver returned an unsupported %s value" % type(value).__name__,
    )


def _snapshot_canonical(value):
    """A JSON-safe canonical form that never collapses distinct value types."""
    if isinstance(value, bool):
        return {"type": "bool", "value": value}
    if isinstance(value, str):
        return {"type": "str", "value": value}
    if value is None:
        return {"type": "none"}
    if isinstance(value, int):
        return {"type": "int", "value": value}
    if isinstance(value, float):
        return {"type": "float", "value": repr(value)}
    if isinstance(value, list):
        return {"type": "list", "value": [_snapshot_canonical(item) for item in value]}
    if isinstance(value, dict):
        return {"type": "dict", "value": {str(key): _snapshot_canonical(item) for key, item in value.items()}}
    raise MigrateError(
        "STORAGE_PROBE_UNSUPPORTED",
        "the store snapshot contains an unsupported %s value" % type(value).__name__,
    )


def storage_snapshot(store):
    """An independent key -> value snapshot of one frozen store driver."""
    capture = getattr(store, "snapshot", None)
    if not callable(capture):
        raise MigrateError("STORAGE_PROBE_UNSUPPORTED", "the store driver exposes no snapshot()")
    captured = dict(capture())
    return {str(key): _normalize_snapshot_value(value) for key, value in captured.items()}


def _snapshot_digest(snapshot):
    """A type-preserving digest: ``True`` and ``1`` never hash alike."""
    payload = json.dumps(
        {str(key): _snapshot_canonical(value) for key, value in snapshot.items()},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _driver_code(exc):
    for attr in ("code", "error_code", "redis_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, bytes):
            value = value.decode("ascii", "replace")
        if isinstance(value, str) and value:
            return value
    return None


def _is_transport_failure(exc):
    """Timeouts, connection loss and descriptor exhaustion are never refusals."""
    if isinstance(exc, (TimeoutError, ConnectionError, BrokenPipeError)):
        return True
    if isinstance(exc, OSError):
        err = getattr(exc, "errno", None)
        if err in _TRANSPORT_ERRNOS:
            return True
    name = type(exc).__name__.lower()
    return "timeout" in name


def _refusal_message_token(exc, token):
    """Match a refusal token only as the whole first word of the message."""
    parts = str(exc).split()
    return bool(parts) and parts[0] == token


def _kv_write_refused(exc):
    """Redis freeze refusal: a typed READONLY driver code, never a transport error."""
    if _is_transport_failure(exc):
        return False
    code = _driver_code(exc)
    if code is not None:
        # A conflicting typed code must not fall back to message matching.
        return code == "READONLY"
    return _refusal_message_token(exc, "READONLY")


def _object_write_refused(exc):
    """RustFS freeze refusal: a typed AccessDenied driver code."""
    if _is_transport_failure(exc):
        return False
    code = _driver_code(exc)
    if code is not None:
        return code == "AccessDenied"
    return _refusal_message_token(exc, "AccessDenied")


def _fs_write_refused(exc):
    """Filesystem freeze refusal: OS errno EROFS/EACCES/EPERM only."""
    if _is_transport_failure(exc):
        return False
    if not isinstance(exc, OSError):
        return False
    err = getattr(exc, "errno", None)
    if err is None:
        return False
    return err in _FS_REFUSAL_ERRNOS


def _require_sentinel_w(raw, label):
    text = _sentinel_text(raw)
    if text != STORAGE_SENTINEL_VALUE:
        raise MigrateError(
            "STORAGE_SENTINEL_MISSING",
            "%s sentinel is %r, expected %s" % (label, text, STORAGE_SENTINEL_VALUE),
        )
    return text


def _require_exact_salt(salt, label="salt"):
    if not isinstance(salt, (bytes, bytearray, memoryview)):
        raise MigrateError(
            "SALTED_PROBE_SALT",
            "%s must be a %d-byte buffer, not %s" % (label, SALTED_SALT_BYTES, type(salt).__name__),
        )
    salt_bytes = bytes(salt)
    if len(salt_bytes) != SALTED_SALT_BYTES:
        raise MigrateError(
            "SALTED_PROBE_SALT",
            "%s must be exactly %d bytes" % (label, SALTED_SALT_BYTES),
        )
    return salt_bytes


def probe_kv_store_sentinel(store, *, key=STORAGE_SENTINEL_KEY, value=STORAGE_PROBE_WRITE_VALUE):
    """Cross-storage silence probe for the Redis key-value store."""
    before = storage_snapshot(store)
    before_digest = _snapshot_digest(before)
    if key not in before:
        raise MigrateError("STORAGE_SENTINEL_MISSING", "the sentinel key %s was not captured" % key)
    _require_sentinel_w(before.get(key), "redis")
    probe_value = STORAGE_PROBE_WRITE_VALUE if str(value) == STORAGE_SENTINEL_VALUE else value
    write_refused = False
    try:
        store.put(key, probe_value)
    except Exception as exc:  # a frozen store must refuse the write
        if not _kv_write_refused(exc):
            raise MigrateError(
                "STORAGE_SILENCE_UNPROVEN",
                "the redis write probe failed without a refusal: %s" % type(exc).__name__,
            ) from exc
        write_refused = True
        reason = type(exc).__name__
    else:
        reason = ""
    if not write_refused:
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the frozen redis store accepted a write")
    after = storage_snapshot(store)
    after_digest = _snapshot_digest(after)
    if after != before or after_digest != before_digest:
        raise MigrateError(
            "STORAGE_SILENCE_VIOLATED", "the redis snapshot changed while frozen",
        )
    if _sentinel_text(store.get(key)) != _sentinel_text(before.get(key)):
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the redis sentinel W changed while frozen")
    _require_sentinel_w(store.get(key), "redis")
    return {
        "store": "redis",
        "sentinel": STORAGE_SENTINEL_VALUE,
        "write_refused": True,
        "reason": reason,
        "unchanged": True,
        "digest": before_digest,
        "keys": len(before),
    }


def probe_object_store_sentinel(store, *, key=STORAGE_SENTINEL_KEY, value=STORAGE_PROBE_WRITE_VALUE):
    """Cross-storage silence probe for the RustFS object store."""
    before = storage_snapshot(store)
    before_digest = _snapshot_digest(before)
    if key not in before:
        raise MigrateError("STORAGE_SENTINEL_MISSING", "the sentinel object %s was not captured" % key)
    _require_sentinel_w(before.get(key), "rustfs")
    probe_value = STORAGE_PROBE_WRITE_VALUE if str(value) == STORAGE_SENTINEL_VALUE else value
    write_refused = False
    try:
        store.put_object(key, probe_value)
    except Exception as exc:  # a frozen object store must refuse the write
        if not _object_write_refused(exc):
            raise MigrateError(
                "STORAGE_SILENCE_UNPROVEN",
                "the RustFS write probe failed without a refusal: %s" % type(exc).__name__,
            ) from exc
        write_refused = True
        reason = type(exc).__name__
    else:
        reason = ""
    if not write_refused:
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the frozen object store accepted a write")
    after = storage_snapshot(store)
    after_digest = _snapshot_digest(after)
    if after != before or after_digest != before_digest:
        raise MigrateError(
            "STORAGE_SILENCE_VIOLATED", "the RustFS snapshot changed while frozen",
        )
    if _sentinel_text(store.get_object(key)) != _sentinel_text(before.get(key)):
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the RustFS sentinel W changed while frozen")
    _require_sentinel_w(store.get_object(key), "rustfs")
    return {
        "store": "rustfs",
        "sentinel": STORAGE_SENTINEL_VALUE,
        "write_refused": True,
        "reason": reason,
        "unchanged": True,
        "digest": before_digest,
        "objects": len(before),
    }


def _path_is_readonly(path, *, statvfs):
    flag = getattr(os, "ST_RDONLY", 1)
    return bool(statvfs(str(path)).f_flag & flag)


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def _open_dir_nofollow(path):
    """Open a directory without following a final symlink and return its fd."""
    return os.open(str(path), os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)


def _dir_identity(fd):
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode):
        raise MigrateError("STORAGE_SILENCE_UNPROVEN", "a pinned probe directory is not a directory")
    return (info.st_dev, info.st_ino)


def _read_regular_nofollow(path):
    """Open one regular file relative to a pinned parent directory.

    The parent directory is opened with ``O_NOFOLLOW`` and its identity is
    compared against its own ``lstat`` before the sentinel is opened by name,
    so a swapped parent binding cannot be certified.
    """
    raw = Path(str(path))
    try:
        listed = os.lstat(str(raw))
    except FileNotFoundError as exc:
        raise MigrateError("STORAGE_SENTINEL_MISSING", "the freeze sentinel does not exist") from exc
    except OSError as exc:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "the freeze sentinel could not be inspected: %s" % type(exc).__name__,
        ) from exc
    if stat.S_ISLNK(listed.st_mode):
        raise MigrateError("STORAGE_SENTINEL_MISSING", "the freeze sentinel is a symlink")
    if not stat.S_ISREG(listed.st_mode):
        raise MigrateError("STORAGE_SENTINEL_MISSING", "the freeze sentinel is not a regular file")
    try:
        parent_listed = os.lstat(str(raw.parent))
    except OSError as exc:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "the freeze sentinel directory could not be inspected: %s" % type(exc).__name__,
        ) from exc
    if stat.S_ISLNK(parent_listed.st_mode) or not stat.S_ISDIR(parent_listed.st_mode):
        raise MigrateError("STORAGE_SILENCE_UNPROVEN", "the freeze sentinel parent is not a real directory")
    parent_fd = None
    fd = None
    try:
        try:
            parent_fd = _open_dir_nofollow(raw.parent)
        except OSError as exc:
            raise MigrateError(
                "STORAGE_SILENCE_UNPROVEN",
                "the freeze sentinel directory could not be opened: %s" % type(exc).__name__,
            ) from exc
        if _dir_identity(parent_fd) != (parent_listed.st_dev, parent_listed.st_ino):
            raise MigrateError(
                "STORAGE_SILENCE_UNPROVEN",
                "the freeze sentinel directory identity changed while it was opened",
            )
        try:
            fd = os.open(raw.name, os.O_RDONLY | _O_NOFOLLOW, dir_fd=parent_fd)
        except OSError as exc:
            raise MigrateError(
                "STORAGE_SENTINEL_MISSING",
                "the freeze sentinel could not be opened: %s" % type(exc).__name__,
            ) from exc
        pinned = os.fstat(fd)
        if not stat.S_ISREG(pinned.st_mode):
            raise MigrateError("STORAGE_SENTINEL_MISSING", "the freeze sentinel is not a regular file")
        if (pinned.st_dev, pinned.st_ino) != (listed.st_dev, listed.st_ino):
            raise MigrateError(
                "STORAGE_SILENCE_UNPROVEN",
                "the freeze sentinel identity changed while it was opened",
            )
        chunks = []
        while True:
            piece = os.read(fd, 4096)
            if not piece:
                break
            chunks.append(piece)
        data = b"".join(chunks)
    finally:
        if fd is not None:
            os.close(fd)
        if parent_fd is not None:
            os.close(parent_fd)
    return data, (pinned.st_dev, pinned.st_ino, pinned.st_mode)


def _pin_mount_root(mount_path):
    """``lstat`` plus a no-follow open of a mount root, returning ``(dev, ino)``."""
    try:
        mount_stat = os.lstat(str(mount_path))
    except OSError as exc:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "mount group %s could not be inspected: %s" % (mount_path, type(exc).__name__),
        ) from exc
    if stat.S_ISLNK(mount_stat.st_mode) or not stat.S_ISDIR(mount_stat.st_mode):
        raise MigrateError("STORAGE_SILENCE_UNPROVEN", "mount group %s is not a directory" % mount_path)
    try:
        fd = _open_dir_nofollow(mount_path)
    except OSError as exc:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "mount group %s could not be opened: %s" % (mount_path, type(exc).__name__),
        ) from exc
    try:
        identity = _dir_identity(fd)
    finally:
        os.close(fd)
    if identity != (mount_stat.st_dev, mount_stat.st_ino):
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN", "mount group %s identity changed while it was opened" % mount_path,
        )
    return identity


def _require_sentinel_containment(mount_path, raw):
    resolved = raw.resolve()
    mount_resolved = mount_path.resolve()
    if resolved != mount_resolved and mount_resolved not in resolved.parents:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "sentinel %s is not inside mount group %s" % (resolved, mount_resolved),
        )


def _anchor_freeze_sentinel(mount, sentinel_path, *, statvfs=os.statvfs):
    """Bind the sentinel to a regular file on the same read-only filesystem."""
    mount_path = Path(str(mount))
    mount_identity = _pin_mount_root(mount_path)
    raw = Path(str(sentinel_path))
    data, identity = _read_regular_nofollow(raw)
    _require_sentinel_containment(mount_path, raw)
    if identity[0] != mount_identity[0]:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "sentinel %s is not on the same filesystem as mount group %s" % (raw, mount),
        )
    if not _path_is_readonly(mount_path, statvfs=statvfs):
        raise MigrateError(
            "STORAGE_SILENCE_VIOLATED", "mount group %s is not ST_RDONLY while frozen" % mount,
        )
    if not _path_is_readonly(raw, statvfs=statvfs):
        raise MigrateError(
            "STORAGE_SILENCE_VIOLATED",
            "sentinel %s is not on an ST_RDONLY filesystem" % raw,
        )
    return raw, data, identity, mount_identity


def _revalidate_st_rdonly_sentinel(mount, sentinel, identity, before, *, statvfs, mount_identity):
    # The mount root must still be the very same directory, not a swapped binding.
    if _pin_mount_root(Path(str(mount))) != mount_identity:
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the ST_RDONLY mount group binding changed")
    _require_sentinel_containment(Path(str(mount)), Path(str(sentinel)))
    after, after_identity = _read_regular_nofollow(sentinel)
    if after_identity != identity:
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the ST_RDONLY sentinel identity changed")
    if not _path_is_readonly(mount, statvfs=statvfs) or not _path_is_readonly(sentinel, statvfs=statvfs):
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the ST_RDONLY flags changed during the probe")
    if after != before or hashlib.sha256(after).hexdigest() != hashlib.sha256(before).hexdigest():
        raise MigrateError("STORAGE_SILENCE_VIOLATED", "the ST_RDONLY sentinel W changed")
    _require_sentinel_w(after, "st_rdonly")
    return after


def probe_st_rdonly_group_sentinel(mount, sentinel_path, *, open_fn=os.open, statvfs=os.statvfs):
    """Cross-storage silence probe for an `ST_RDONLY` bind group."""
    sentinel, before, identity, mount_identity = _anchor_freeze_sentinel(mount, sentinel_path, statvfs=statvfs)
    _require_sentinel_w(before, "st_rdonly")
    before_digest = hashlib.sha256(before).hexdigest()
    write_refused = False
    reason = ""
    handle = None
    try:
        handle = open_fn(str(sentinel), os.O_WRONLY | os.O_APPEND | _O_NOFOLLOW)
    except OSError as exc:
        if not _fs_write_refused(exc):
            raise MigrateError(
                "STORAGE_SILENCE_UNPROVEN",
                "the ST_RDONLY write probe failed without a refusal: %s" % type(exc).__name__,
            ) from exc
        write_refused = True
        reason = type(exc).__name__
    except Exception as exc:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN",
            "the ST_RDONLY write probe failed without a refusal: %s" % type(exc).__name__,
        ) from exc
    if handle is not None:
        try:
            os.close(handle)
        except OSError:
            pass
        raise MigrateError(
            "STORAGE_SILENCE_VIOLATED", "the ST_RDONLY group accepted a write to %s" % sentinel,
        )
    if not write_refused:
        raise MigrateError(
            "STORAGE_SILENCE_UNPROVEN", "the ST_RDONLY write probe neither refused nor opened",
        )
    after = _revalidate_st_rdonly_sentinel(
        mount, sentinel, identity, before, statvfs=statvfs, mount_identity=mount_identity,
    )
    return {
        "store": "st_rdonly",
        "mount_point": str(mount),
        "sentinel": after.decode("utf-8", "replace"),
        "write_refused": write_refused,
        "reason": reason,
        "unchanged": True,
        "digest": before_digest,
        "st_dev": identity[0],
        "st_ino": identity[1],
    }


def _mount_group_paths(group):
    mount = group["mount_point"]
    sentinel = group.get("sentinel_path") or str(Path(str(mount)) / ".mega2-frozen-sentinel")
    return mount, sentinel


def _capture_mount_baseline(group, *, statvfs):
    mount, sentinel = _mount_group_paths(group)
    path, data, identity, mount_identity = _anchor_freeze_sentinel(mount, sentinel, statvfs=statvfs)
    _require_sentinel_w(data, "st_rdonly")
    return {
        "mount": str(mount),
        "sentinel": str(path),
        "bytes": data,
        "identity": identity,
        "mount_identity": mount_identity,
        "digest": hashlib.sha256(data).hexdigest(),
    }


def _recheck_cross_storage_baselines(*, redis, rustfs, redis_before, rustfs_before,
                                     mount_baselines, statvfs):
    if redis is not None:
        now = storage_snapshot(redis)
        # Compare the type-preserving digest as well as the mapping: a later
        # store that flips ``1`` to ``True`` must still be detected.
        if now != redis_before or _snapshot_digest(now) != _snapshot_digest(redis_before):
            raise MigrateError("STORAGE_SILENCE_VIOLATED", "redis changed during a later storage probe")
        _require_sentinel_w(now.get(STORAGE_SENTINEL_KEY), "redis")
        if _sentinel_text(redis.get(STORAGE_SENTINEL_KEY)) != STORAGE_SENTINEL_VALUE:
            raise MigrateError("STORAGE_SILENCE_VIOLATED", "the redis sentinel W changed while frozen")
    if rustfs is not None:
        now = storage_snapshot(rustfs)
        if now != rustfs_before or _snapshot_digest(now) != _snapshot_digest(rustfs_before):
            raise MigrateError("STORAGE_SILENCE_VIOLATED", "rustfs changed during a later storage probe")
        _require_sentinel_w(now.get(STORAGE_SENTINEL_KEY), "rustfs")
        if _sentinel_text(rustfs.get_object(STORAGE_SENTINEL_KEY)) != STORAGE_SENTINEL_VALUE:
            raise MigrateError("STORAGE_SILENCE_VIOLATED", "the RustFS sentinel W changed while frozen")
    for baseline in mount_baselines:
        _revalidate_st_rdonly_sentinel(
            baseline["mount"], baseline["sentinel"], baseline["identity"], baseline["bytes"],
            statvfs=statvfs, mount_identity=baseline["mount_identity"],
        )


def cross_storage_silence_probes(*, redis=None, rustfs=None, mount_groups=None, open_fn=os.open,
                                 statvfs=os.statvfs):
    """Run every configured cross-storage silence sentinel probe."""
    redis_before = storage_snapshot(redis) if redis is not None else None
    rustfs_before = storage_snapshot(rustfs) if rustfs is not None else None
    groups = list(mount_groups or ())
    mount_baselines = [_capture_mount_baseline(group, statvfs=statvfs) for group in groups]
    report = {}

    def _recheck():
        _recheck_cross_storage_baselines(
            redis=redis, rustfs=rustfs, redis_before=redis_before, rustfs_before=rustfs_before,
            mount_baselines=mount_baselines, statvfs=statvfs,
        )

    if redis is not None:
        report["redis"] = probe_kv_store_sentinel(redis)
        _recheck()
    if rustfs is not None:
        report["rustfs"] = probe_object_store_sentinel(rustfs)
        _recheck()
    probed_groups = []
    for group in groups:
        mount, sentinel = _mount_group_paths(group)
        probed_groups.append(
            probe_st_rdonly_group_sentinel(mount, sentinel, open_fn=open_fn, statvfs=statvfs)
        )
        _recheck()
    if probed_groups:
        report["st_rdonly"] = probed_groups
    if not report:
        raise MigrateError("STORAGE_PROBE_UNSUPPORTED", "no storage driver was configured for the freeze probes")
    _recheck()
    return report


def salted_probe_argv(salt_hex, pass_fd=None):
    """The fixed in-memory `openssl enc -S` probe command (no version parsing).

    The probe passphrase travels on a pipe, never on argv.
    """
    source = "stdin" if pass_fd is None else "fd:%d" % int(pass_fd)
    return [
        "openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "1", "-md", "sha256",
        "-pass", source, "-S", str(salt_hex),
    ]


def run_salted_probe_openssl(salt):
    """Encrypt the fixed 16-byte probe vector with `-S` and return the raw stdout bytes."""
    salt_bytes = _require_exact_salt(salt, "the probe salt")
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, SALTED_PROBE_PASSPHRASE + b"\n")
        os.close(write_fd)
        write_fd = None
        proc = subprocess.run(
            salted_probe_argv(salt_bytes.hex(), pass_fd=read_fd),
            input=SALTED_PROBE_PLAINTEXT,
            capture_output=True,
            pass_fds=(read_fd,),
            timeout=SALTED_PROBE_TIMEOUT_SEC,
        )
    except FileNotFoundError as exc:
        raise MigrateError("SALTED_PROBE_FAILED", "openssl is not available on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise MigrateError("SALTED_PROBE_FAILED", "the openssl probe timed out") from exc
    except OSError as exc:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl probe failed: %s" % type(exc).__name__,
        ) from exc
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
    if proc.returncode != 0:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl probe failed: %s" % (proc.stderr or b"").decode("utf-8", "replace").strip(),
        )
    if not proc.stdout:
        raise MigrateError("SALTED_PROBE_FAILED", "the openssl probe returned no ciphertext")
    return proc.stdout


def salted_probe_decrypt_argv(salt_hex, *, has_header, pass_fd=None):
    """The matching decryption command for the framing the probe measured.

    A `Salted__` header carries its own salt, so `-S` is only passed back when
    the local binary emitted bare ciphertext.
    """
    source = "stdin" if pass_fd is None else "fd:%d" % int(pass_fd)
    argv = [
        "openssl", "enc", "-d", "-aes-256-cbc", "-pbkdf2", "-iter", "1", "-md", "sha256",
        "-pass", source,
    ]
    if not has_header:
        argv.extend(["-S", str(salt_hex)])
    return argv


def run_salted_probe_decrypt_openssl(ciphertext, *, salt, has_header):
    """Decrypt the restored probe ciphertext and return the raw plaintext bytes."""
    salt_bytes = _require_exact_salt(salt, "the probe salt")
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, SALTED_PROBE_PASSPHRASE + b"\n")
        os.close(write_fd)
        write_fd = None
        proc = subprocess.run(
            salted_probe_decrypt_argv(salt_bytes.hex(), has_header=has_header, pass_fd=read_fd),
            input=bytes(ciphertext),
            capture_output=True,
            pass_fds=(read_fd,),
            timeout=SALTED_PROBE_TIMEOUT_SEC,
        )
    except FileNotFoundError as exc:
        raise MigrateError("SALTED_PROBE_FAILED", "openssl is not available on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise MigrateError("SALTED_PROBE_FAILED", "the openssl decryption probe timed out") from exc
    except OSError as exc:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl decryption probe failed: %s" % type(exc).__name__,
        ) from exc
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
    if proc.returncode != 0:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl decryption probe failed: %s"
            % (proc.stderr or b"").decode("utf-8", "replace").strip(),
        )
    return proc.stdout


def salted_header_probe(*, encrypt=None, decrypt=None, salt=SALTED_PROBE_SALT):
    """Detect the real `Salted__<8B salt>` header emitted by the local `openssl`.

    OpenSSL 1.1.1 and LibreSSL 3.3.6 prepend a 16-byte `Salted__<8B>` header
    when `-S` is given while OpenSSL 3/4 emit bare ciphertext. The probe looks
    at the first 16 bytes of a controlled 16-byte encryption instead of parsing
    any version string. A complete AES-256-CBC response is a 32-byte body, with
    or without that verified header.
    """
    salt_bytes = _require_exact_salt(salt, "the probe salt")
    runner = encrypt or run_salted_probe_openssl
    try:
        ciphertext = bytes(runner(salt_bytes))
    except MigrateError:
        raise
    except FileNotFoundError as exc:
        raise MigrateError("SALTED_PROBE_FAILED", "openssl is not available on PATH") from exc
    except Exception as exc:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl probe failed: %s" % type(exc).__name__,
        ) from exc
    if not ciphertext:
        raise MigrateError("SALTED_PROBE_FAILED", "the openssl probe returned no ciphertext")
    has_header = len(ciphertext) >= SALTED_HEADER_BYTES and ciphertext[:8] == SALTED_MAGIC
    header = ciphertext[:SALTED_HEADER_BYTES] if has_header else b""
    if has_header and header[8:16] != salt_bytes:
        raise MigrateError(
            "SALTED_PROBE_HEADER_MISMATCH",
            "the Salted__ header salt %s does not match the -S salt %s"
            % (header[8:16].hex(), salt_bytes.hex()),
        )
    body = ciphertext[SALTED_HEADER_BYTES:] if has_header else ciphertext
    if len(body) != SALTED_PROBE_BODY_BYTES:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl probe body is %d bytes, expected %d" % (len(body), SALTED_PROBE_BODY_BYTES),
        )
    # Exercise the decryption direction too: a binary whose encryption works
    # but whose decryption rejects this framing must not certify the probe.
    decrypt_runner = decrypt or run_salted_probe_decrypt_openssl
    restored = restore_salted_header({"has_salted_header": has_header}, body, salt_bytes)
    try:
        plaintext = bytes(decrypt_runner(restored, salt=salt_bytes, has_header=has_header))
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl decryption probe failed: %s" % type(exc).__name__,
        ) from exc
    if plaintext != SALTED_PROBE_PLAINTEXT:
        raise MigrateError(
            "SALTED_PROBE_FAILED",
            "the openssl decryption probe did not recover the fixed probe plaintext",
        )
    return {
        "has_salted_header": has_header,
        "header": header.hex(),
        "salt": salt_bytes.hex(),
        "ciphertext_bytes": len(body),
        "total_bytes": len(ciphertext),
        "probe_plaintext_bytes": len(SALTED_PROBE_PLAINTEXT),
    }


def strip_salted_header(probe, ciphertext, salt=None):
    """Drop a Salted__ header when the probe saw one, checking the payload salt."""
    data = bytes(ciphertext)
    if probe.get("has_salted_header"):
        if len(data) <= SALTED_HEADER_BYTES or data[:8] != SALTED_MAGIC:
            raise MigrateError("SALTED_HEADER_MISSING", "the expected Salted__ header is missing")
        if salt is None:
            raise MigrateError("SALTED_PROBE_SALT", "the payload salt is required to strip a Salted__ header")
        expected = _require_exact_salt(salt, "the payload salt")
        if data[8:16] != expected:
            raise MigrateError(
                "SALTED_PROBE_HEADER_MISMATCH",
                "the Salted__ header salt does not match the payload salt",
            )
        return data[SALTED_HEADER_BYTES:]
    return data


def restore_salted_header(probe, raw_ciphertext, salt):
    """Rebuild the header the local `openssl` binary expects on decryption."""
    raw = bytes(raw_ciphertext)
    # Validate the salt buffer on both branches, and never accept an int.
    salt_bytes = _require_exact_salt(salt, "the payload salt")
    if probe.get("has_salted_header"):
        return SALTED_MAGIC + salt_bytes + raw
    return raw



KDF_ITERS = 600000


MASTER_SALT_BYTES = 16


ENC_SALT_BYTES = 8


KEY_BYTES = 32


MASTER_KEY_BYTES = 64


PAYLOAD_MAC_DOMAIN = b"mega2-payload-v1\x00"


BUNDLE_VERSION = 1


HEADER_EXCLUDED_KEYS = ("final_snapshot_sha256", "mac_hex")


GRANT_KEY_NAME = "cutover-grant-signing.key"


GRANT_KEY_MODE = 0o600


GRANT_KEY_SEED_BYTES = 32


AUTHORITY_DIR_MODE = 0o700


def derive_master_keys(passphrase, master_salt, *, iters=KDF_ITERS):
    """AC3: the pinned 600,000-iteration PBKDF2-HMAC-SHA256 split.

    `K_enc` (32 bytes) and `K_mac` (32 bytes) come from one 64-byte derivation
    over the 16-byte `master_salt`; a different iteration count is refused.
    """
    if len(bytes(master_salt)) != MASTER_SALT_BYTES:
        raise MigrateError("MASTER_SALT_LENGTH", "master_salt must be 16 bytes")
    if int(iters) != KDF_ITERS:
        raise MigrateError("KDF_ITERS_PINNED", "the master KDF is pinned at %d iterations" % KDF_ITERS)
    material = hashlib.pbkdf2_hmac(
        "sha256", bytes(passphrase), bytes(master_salt), int(iters), MASTER_KEY_BYTES,
    )
    return material[:KEY_BYTES], material[KEY_BYTES:]


def passphrase_line(k_enc):
    """AC4: the only bytes written to the openssl `-pass fd:` pipe.

    Exactly the 64 lowercase hex ASCII characters of `K_enc` plus one trailing
    newline; `K_mac` never reaches that pipe.
    """
    if len(bytes(k_enc)) != KEY_BYTES:
        raise MigrateError("K_ENC_LENGTH", "K_enc must be 32 bytes")
    line = bytes(k_enc).hex().encode("ascii") + b"\n"
    if len(line) != 2 * KEY_BYTES + 1 or line.count(b"\n") != 1 or not line.endswith(b"\n"):
        raise MigrateError("K_ENC_LINE", "the passphrase line must be 64 hex characters plus one newline")
    return line


def openssl_cipher_argv(mode, enc_salt, pass_fd):
    """The openssl argv: `-pass fd:<r_fd>` only, never a passphrase or key."""
    if mode not in ("encrypt", "decrypt"):
        raise MigrateError("OPENSSL_MODE", "unknown cipher mode %r" % mode)
    if len(bytes(enc_salt)) != ENC_SALT_BYTES:
        raise MigrateError("ENC_SALT_LENGTH", "enc_salt must be 8 bytes")
    argv = ["openssl", "enc"]
    if mode == "decrypt":
        argv.append("-d")
    argv.extend([
        "-aes-256-cbc", "-pbkdf2", "-iter", "1", "-md", "sha256",
        "-S", bytes(enc_salt).hex(),
        "-pass", "fd:%d" % int(pass_fd),
    ])
    return argv


def openssl_cipher_stream(mode, data, k_enc, enc_salt, *, run=None):
    """AC4: encrypt/decrypt through `os.pipe()` `pass_fds`, never through argv."""
    line = passphrase_line(k_enc)
    if run is not None:
        return bytes(run(openssl_cipher_argv(mode, enc_salt, 3), bytes(data), line))
    read_fd, write_fd = os.pipe()
    write_handle = write_fd
    try:
        os.write(write_handle, line)
        os.close(write_handle)
        write_handle = None
        argv = openssl_cipher_argv(mode, enc_salt, read_fd)
        proc = subprocess.run(
            argv, input=bytes(data), capture_output=True, pass_fds=(read_fd,),
        )
    finally:
        if write_handle is not None:
            os.close(write_handle)
        os.close(read_fd)
    if proc.returncode != 0:
        raise MigrateError(
            "OPENSSL_CIPHER_FAILED",
            "openssl enc failed: %s" % (proc.stderr or b"").decode("utf-8", "replace").strip(),
        )
    return proc.stdout


def u32be(value):
    """The 4-byte big-endian length prefix of the snapshot digest framing."""
    length = int(value)
    if length < 0 or length > 0xFFFFFFFF:
        raise MigrateError("FRAMING_LENGTH", "u32be cannot encode %d" % length)
    return length.to_bytes(4, "big")


def canonical_header_bytes(header):
    """AC5: the canonical JSON header, excluding `final_snapshot_sha256`/`mac_hex`."""
    trimmed = {
        str(key): value
        for key, value in dict(header or {}).items()
        if key not in HEADER_EXCLUDED_KEYS
    }
    return json.dumps(
        trimmed, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")


def _sha256_parts_hex(parts):
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    return digest.hexdigest()


def _hmac_parts_hex(key, parts):
    mac = hmac.new(bytes(key), digestmod=hashlib.sha256)
    for part in parts:
        mac.update(part)
    return mac.hexdigest()


def final_snapshot_sha256(canonical_header, master_salt, enc_salt, raw_ciphertext):
    """AC5: `SHA-256(u32be(len(hdr)) || hdr || master_salt || enc_salt || raw_ciphertext)`."""
    header = bytes(canonical_header)
    return _sha256_parts_hex((
        u32be(len(header)),
        header,
        bytes(master_salt),
        bytes(enc_salt),
        bytes(raw_ciphertext),
    ))


def payload_mac(k_mac, plaintext):
    """AC6: `HMAC-SHA256(K_mac, b"mega2-payload-v1\\x00" || plaintext_tar_stream)`."""
    return _hmac_parts_hex(k_mac, (PAYLOAD_MAC_DOMAIN, bytes(plaintext)))


def outer_mac_hex(k_mac, canonical_header, master_salt, enc_salt, raw_ciphertext, snapshot_sha):
    """AC6: the outer `HMAC-SHA256` over the framed header and ciphertext."""
    header = bytes(canonical_header)
    return _hmac_parts_hex(k_mac, (
        u32be(len(header)),
        header,
        bytes(master_salt),
        bytes(enc_salt),
        bytes(raw_ciphertext),
        bytes.fromhex(str(snapshot_sha)),
    ))


def _hex_digest(value, label):
    text = str(value or "")
    if len(text) != 64 or any(char not in "0123456789abcdef" for char in text):
        raise MigrateError("BUNDLE_MAC_MISMATCH", "%s is truncated or not lowercase hex" % label)
    return text


def verify_outer_mac(k_mac, canonical_header, master_salt, enc_salt, raw_ciphertext, snapshot_sha, mac_hex):
    """AC6/AC7: a wrong passphrase fails here before any decryption starts."""
    expected = outer_mac_hex(k_mac, canonical_header, master_salt, enc_salt, raw_ciphertext, snapshot_sha)
    try:
        matched = hmac.compare_digest(expected, _hex_digest(mac_hex, "mac_hex"))
    except MigrateError:
        raise
    except (TypeError, ValueError) as exc:
        raise MigrateError("BUNDLE_MAC_MISMATCH", "the outer HMAC-SHA256 tag is truncated") from exc
    if not matched:
        raise MigrateError(
            "BUNDLE_MAC_MISMATCH",
            "the outer HMAC-SHA256 does not match; wrong passphrase or tampered bundle",
        )
    return True


def seal_bundle(*, plaintext, passphrase, master_salt, enc_salt, header_fields, probe=None, run=None):
    """Encrypt-then-MAC seal: `raw_ciphertext` on disk, framed header bound by HMAC.

    The bytes-in/bytes-out signature is kept for callers, but the pipeline itself
    streams through files: only the returned ciphertext is buffered.
    """
    if run is None:
        with tempfile.TemporaryDirectory(prefix="mega2-seal-bytes-") as workdir:
            plaintext_path = Path(workdir) / "payload.bin"
            ciphertext_path = Path(workdir) / "ciphertext.bin"
            with open(plaintext_path, "wb") as handle:
                for chunk in _iter_handle_chunks(io.BytesIO(bytes(plaintext))):
                    handle.write(chunk)
            sealed = seal_bundle_to_file(
                plaintext_path=plaintext_path,
                ciphertext_path=ciphertext_path,
                passphrase=passphrase,
                master_salt=master_salt,
                enc_salt=enc_salt,
                header_fields=header_fields,
                probe=probe,
            )
            raw_ciphertext = Path(ciphertext_path).read_bytes()
        return {
            "header": sealed["header"],
            "canonical_header_bytes": sealed["canonical_header_bytes"],
            "raw_ciphertext": raw_ciphertext,
            "final_snapshot_sha256": sealed["final_snapshot_sha256"],
            "mac_hex": sealed["mac_hex"],
            "salted_probe": sealed["salted_probe"],
        }
    if len(bytes(master_salt)) != MASTER_SALT_BYTES:
        raise MigrateError("MASTER_SALT_LENGTH", "master_salt must be 16 bytes")
    if len(bytes(enc_salt)) != ENC_SALT_BYTES:
        raise MigrateError("ENC_SALT_LENGTH", "enc_salt must be 8 bytes")
    k_enc, k_mac = derive_master_keys(passphrase, master_salt)
    probe = probe or salted_header_probe(salt=enc_salt)
    ciphertext = openssl_cipher_stream("encrypt", bytes(plaintext), k_enc, enc_salt, run=run)
    raw_ciphertext = strip_salted_header(probe, ciphertext, salt=enc_salt)
    header = dict(header_fields or {})
    header.update({
        "version": BUNDLE_VERSION,
        "kdf_iters": KDF_ITERS,
        "master_salt_hex": bytes(master_salt).hex(),
        "enc_salt_hex": bytes(enc_salt).hex(),
        "payload_mac": payload_mac(k_mac, bytes(plaintext)),
    })
    canonical = canonical_header_bytes(header)
    snapshot = final_snapshot_sha256(canonical, master_salt, enc_salt, raw_ciphertext)
    mac_hex = outer_mac_hex(k_mac, canonical, master_salt, enc_salt, raw_ciphertext, snapshot)
    header["final_snapshot_sha256"] = snapshot
    header["mac_hex"] = mac_hex
    return {
        "header": header,
        "canonical_header_bytes": canonical,
        "raw_ciphertext": raw_ciphertext,
        "final_snapshot_sha256": snapshot,
        "mac_hex": mac_hex,
        "salted_probe": probe,
    }


_STREAM_CHUNK_BYTES = 1024 * 1024


def _iter_handle_chunks(handle, chunk_size=_STREAM_CHUNK_BYTES):
    while True:
        chunk = handle.read(chunk_size)
        if not chunk:
            break
        yield chunk


def _iter_file_chunks(path, chunk_size=_STREAM_CHUNK_BYTES):
    with open(str(path), "rb") as handle:
        for chunk in _iter_handle_chunks(handle, chunk_size):
            yield chunk


def _open_private_file(path, mode=GRANT_KEY_MODE):
    fd = os.open(
        str(path),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
    os.chmod(str(path), mode)
    return os.fdopen(fd, "wb")


def final_snapshot_sha256_file(canonical_header, master_salt, enc_salt, ciphertext_path):
    """Streaming AC5 digest over a ciphertext file (no full-body copy)."""
    header = bytes(canonical_header)
    digest = hashlib.sha256()
    for part in (u32be(len(header)), header, bytes(master_salt), bytes(enc_salt)):
        digest.update(part)
    for chunk in _iter_file_chunks(ciphertext_path):
        digest.update(chunk)
    return digest.hexdigest()


def outer_mac_hex_file(k_mac, canonical_header, master_salt, enc_salt, ciphertext_path, snapshot_sha):
    """Streaming AC6 outer HMAC over a ciphertext file."""
    header = bytes(canonical_header)
    mac = hmac.new(bytes(k_mac), digestmod=hashlib.sha256)
    for part in (u32be(len(header)), header, bytes(master_salt), bytes(enc_salt)):
        mac.update(part)
    for chunk in _iter_file_chunks(ciphertext_path):
        mac.update(chunk)
    mac.update(bytes.fromhex(str(snapshot_sha)))
    return mac.hexdigest()


def payload_mac_file(k_mac, plaintext_path):
    """Streaming AC6 payload HMAC over a decrypted staging file."""
    mac = hmac.new(bytes(k_mac), digestmod=hashlib.sha256)
    mac.update(PAYLOAD_MAC_DOMAIN)
    for chunk in _iter_file_chunks(plaintext_path):
        mac.update(chunk)
    return mac.hexdigest()


def openssl_cipher_stream_to_file(mode, source, destination, k_enc, enc_salt):
    """AC4 streaming: pipe the payload between two files through `openssl enc`.

    stdin and stdout are real file descriptors, so Python never buffers the
    payload. The passphrase still travels only on the `-pass fd:` pipe.
    """
    line = passphrase_line(k_enc)
    argv = openssl_cipher_argv(mode, enc_salt, 0)
    read_fd, write_fd = os.pipe()
    write_handle = write_fd
    proc = None
    err = b""
    try:
        os.write(write_handle, line)
        os.close(write_handle)
        write_handle = None
        argv[argv.index("-pass") + 1] = "fd:%d" % read_fd
        with open(str(source), "rb") as stdin_handle:
            with _open_private_file(destination) as stdout_handle:
                proc = subprocess.Popen(
                    argv,
                    stdin=stdin_handle,
                    stdout=stdout_handle,
                    stderr=subprocess.PIPE,
                    pass_fds=(read_fd,),
                )
                _stdout, err = proc.communicate()
    finally:
        if write_handle is not None:
            os.close(write_handle)
        os.close(read_fd)
    if proc is None or proc.returncode != 0:
        raise MigrateError(
            "OPENSSL_CIPHER_FAILED",
            "openssl enc failed: %s" % (err or b"").decode("utf-8", "replace").strip(),
        )
    return str(destination)


def _strip_header_file(probe, source, destination, salt):
    """Streaming `strip_salted_header` over files."""
    if probe.get("has_salted_header"):
        expected = _require_exact_salt(salt, "the payload salt")
        with open(str(source), "rb") as src:
            prefix = src.read(SALTED_HEADER_BYTES)
            if len(prefix) <= SALTED_HEADER_BYTES or prefix[:8] != SALTED_MAGIC:
                raise MigrateError("SALTED_HEADER_MISSING", "the expected Salted__ header is missing")
            if prefix[8:16] != expected:
                raise MigrateError(
                    "SALTED_PROBE_HEADER_MISMATCH",
                    "the Salted__ header salt does not match the payload salt",
                )
            with _open_private_file(destination) as dst:
                dst.write(prefix[SALTED_HEADER_BYTES:])
                for chunk in _iter_handle_chunks(src):
                    dst.write(chunk)
        return str(destination)
    with open(str(source), "rb") as src, _open_private_file(destination) as dst:
        for chunk in _iter_handle_chunks(src):
            dst.write(chunk)
    return str(destination)


def _restore_header_file(probe, source, destination, salt):
    """Streaming `restore_salted_header` over files."""
    salt_bytes = _require_exact_salt(salt, "the payload salt")
    with open(str(source), "rb") as src, _open_private_file(destination) as dst:
        if probe.get("has_salted_header"):
            dst.write(SALTED_MAGIC + salt_bytes)
        for chunk in _iter_handle_chunks(src):
            dst.write(chunk)
    return str(destination)


def seal_bundle_to_file(*, plaintext_path, ciphertext_path, passphrase, master_salt, enc_salt,
                        header_fields, probe=None):
    """Constant-memory AC5/AC6 seal: the payload is streamed, never buffered whole."""
    if len(bytes(master_salt)) != MASTER_SALT_BYTES:
        raise MigrateError("MASTER_SALT_LENGTH", "master_salt must be 16 bytes")
    if len(bytes(enc_salt)) != ENC_SALT_BYTES:
        raise MigrateError("ENC_SALT_LENGTH", "enc_salt must be 8 bytes")
    k_enc, k_mac = derive_master_keys(passphrase, master_salt)
    probe = probe or salted_header_probe(salt=enc_salt)
    workdir = tempfile.mkdtemp(prefix="mega2-seal-")
    try:
        encrypted = Path(workdir) / "encrypted.bin"
        openssl_cipher_stream_to_file("encrypt", plaintext_path, encrypted, k_enc, enc_salt)
        _strip_header_file(probe, encrypted, ciphertext_path, enc_salt)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    header = dict(header_fields or {})
    header.update({
        "version": BUNDLE_VERSION,
        "kdf_iters": KDF_ITERS,
        "master_salt_hex": bytes(master_salt).hex(),
        "enc_salt_hex": bytes(enc_salt).hex(),
        "payload_mac": payload_mac_file(k_mac, plaintext_path),
    })
    canonical = canonical_header_bytes(header)
    snapshot = final_snapshot_sha256_file(canonical, master_salt, enc_salt, ciphertext_path)
    mac_hex = outer_mac_hex_file(k_mac, canonical, master_salt, enc_salt, ciphertext_path, snapshot)
    header["final_snapshot_sha256"] = snapshot
    header["mac_hex"] = mac_hex
    return {
        "header": header,
        "canonical_header_bytes": canonical,
        "ciphertext_path": str(ciphertext_path),
        "final_snapshot_sha256": snapshot,
        "mac_hex": mac_hex,
        "salted_probe": probe,
    }


def open_bundle_to_file(*, envelope, plaintext_path, passphrase, probe=None):
    """Constant-memory AC7 open: verify the outer MAC first, then decrypt to a 0600 file."""
    header = dict(envelope["header"])
    ciphertext_path = str(envelope["ciphertext_path"])
    try:
        version = int(header.get("version"))
    except (TypeError, ValueError) as exc:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle version is not 1") from exc
    if version != BUNDLE_VERSION:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle version is not 1")
    try:
        kdf_iters = int(header.get("kdf_iters"))
    except (TypeError, ValueError) as exc:
        raise MigrateError("BUNDLE_HEADER_INVALID", "kdf_iters is not an integer") from exc
    if kdf_iters != KDF_ITERS:
        raise MigrateError("KDF_ITERS_PINNED", "the bundle KDF is not pinned at %d" % KDF_ITERS)
    canonical = canonical_header_bytes(header)
    try:
        master_salt = bytes.fromhex(str(header["master_salt_hex"]))
        enc_salt = bytes.fromhex(str(header["enc_salt_hex"]))
    except (KeyError, ValueError) as exc:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle salts are missing or not hex") from exc
    if len(master_salt) != MASTER_SALT_BYTES or len(enc_salt) != ENC_SALT_BYTES:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle salt lengths are invalid")
    snapshot = final_snapshot_sha256_file(canonical, master_salt, enc_salt, ciphertext_path)
    claimed = str(header.get("final_snapshot_sha256") or "")
    if len(claimed) != 64 or any(char not in "0123456789abcdef" for char in claimed):
        raise MigrateError(
            "BUNDLE_SNAPSHOT_MISMATCH",
            "final_snapshot_sha256 does not match the framed header and ciphertext",
        )
    if not hmac.compare_digest(snapshot, claimed):
        raise MigrateError(
            "BUNDLE_SNAPSHOT_MISMATCH",
            "final_snapshot_sha256 does not match the framed header and ciphertext",
        )
    k_enc, k_mac = derive_master_keys(passphrase, master_salt)
    expected_mac = outer_mac_hex_file(k_mac, canonical, master_salt, enc_salt, ciphertext_path, snapshot)
    if not hmac.compare_digest(expected_mac, _hex_digest(header.get("mac_hex"), "mac_hex")):
        raise MigrateError(
            "BUNDLE_MAC_MISMATCH",
            "the outer HMAC-SHA256 does not match; wrong passphrase or tampered bundle",
        )
    probe = probe or salted_header_probe(salt=enc_salt)
    workdir = tempfile.mkdtemp(prefix="mega2-open-")
    try:
        restored = Path(workdir) / "restored.bin"
        _restore_header_file(probe, ciphertext_path, restored, enc_salt)
        openssl_cipher_stream_to_file("decrypt", restored, plaintext_path, k_enc, enc_salt)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    expected_payload = str(header.get("payload_mac") or "")
    actual_payload = payload_mac_file(k_mac, plaintext_path)
    if len(expected_payload) != 64 or not hmac.compare_digest(actual_payload, expected_payload):
        raise MigrateError(
            "BUNDLE_PAYLOAD_MAC_MISMATCH", "payload_mac does not match the decrypted tar stream",
        )
    return str(plaintext_path)


def open_bundle(*, envelope, passphrase, probe=None, run=None):
    """Verify the outer snapshot digest and HMAC first, then decrypt and check `payload_mac`."""
    header = dict(envelope["header"])
    raw_ciphertext = bytes(envelope["raw_ciphertext"])
    if run is None:
        with tempfile.TemporaryDirectory(prefix="mega2-open-bytes-") as workdir:
            ciphertext_path = Path(workdir) / "ciphertext.bin"
            plaintext_path = Path(workdir) / "payload.bin"
            with open(ciphertext_path, "wb") as handle:
                for chunk in _iter_handle_chunks(io.BytesIO(raw_ciphertext)):
                    handle.write(chunk)
            open_bundle_to_file(
                envelope={"header": header, "ciphertext_path": str(ciphertext_path)},
                plaintext_path=plaintext_path,
                passphrase=passphrase,
                probe=probe,
            )
            return Path(plaintext_path).read_bytes()
    try:
        version = int(header.get("version"))
    except (TypeError, ValueError) as exc:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle version is not 1") from exc
    if version != BUNDLE_VERSION:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle version is not 1")
    try:
        kdf_iters = int(header.get("kdf_iters"))
    except (TypeError, ValueError) as exc:
        raise MigrateError("BUNDLE_HEADER_INVALID", "kdf_iters is not an integer") from exc
    if kdf_iters != KDF_ITERS:
        raise MigrateError("KDF_ITERS_PINNED", "the bundle KDF is not pinned at %d" % KDF_ITERS)
    canonical = canonical_header_bytes(header)
    try:
        master_salt = bytes.fromhex(str(header["master_salt_hex"]))
        enc_salt = bytes.fromhex(str(header["enc_salt_hex"]))
    except (KeyError, ValueError) as exc:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle salts are missing or not hex") from exc
    if len(master_salt) != MASTER_SALT_BYTES or len(enc_salt) != ENC_SALT_BYTES:
        raise MigrateError("BUNDLE_HEADER_INVALID", "bundle salt lengths are invalid")
    snapshot = final_snapshot_sha256(canonical, master_salt, enc_salt, raw_ciphertext)
    claimed = str(header.get("final_snapshot_sha256") or "")
    if len(claimed) != 64 or any(char not in "0123456789abcdef" for char in claimed):
        raise MigrateError(
            "BUNDLE_SNAPSHOT_MISMATCH",
            "final_snapshot_sha256 does not match the framed header and ciphertext",
        )
    if not hmac.compare_digest(snapshot, claimed):
        raise MigrateError(
            "BUNDLE_SNAPSHOT_MISMATCH",
            "final_snapshot_sha256 does not match the framed header and ciphertext",
        )
    k_enc, k_mac = derive_master_keys(passphrase, master_salt)
    verify_outer_mac(
        k_mac, canonical, master_salt, enc_salt, raw_ciphertext, snapshot, header.get("mac_hex"),
    )
    probe = probe or salted_header_probe(salt=enc_salt)
    ciphertext = restore_salted_header(probe, raw_ciphertext, enc_salt)
    plaintext = openssl_cipher_stream("decrypt", ciphertext, k_enc, enc_salt, run=run)
    expected_payload = str(header.get("payload_mac") or "")
    actual_payload = payload_mac(k_mac, plaintext)
    if len(expected_payload) != 64 or not hmac.compare_digest(actual_payload, expected_payload):
        raise MigrateError(
            "BUNDLE_PAYLOAD_MAC_MISMATCH", "payload_mac does not match the decrypted tar stream",
        )
    return plaintext


def grant_key_path(authority_root):
    """`$AUTHORITY_ROOT/cutover-grant-signing.key` (`0600` inside `0700`)."""
    return Path(str(authority_root)) / GRANT_KEY_NAME


def encode_grant_private_key(seed):
    """The private key file body: 64 lowercase hex characters plus one newline."""
    if len(bytes(seed)) != GRANT_KEY_SEED_BYTES:
        raise MigrateError("GRANT_KEY_SEED_LENGTH", "the Ed25519 seed must be 32 bytes")
    return bytes(seed).hex().encode("ascii") + b"\n"


def decode_grant_private_key(body):
    """Recover the 32-byte seed from the private key file body."""
    try:
        text = bytes(body).decode("ascii")
    except (UnicodeDecodeError, TypeError, ValueError) as exc:
        raise MigrateError("GRANT_KEY_FORMAT", "the private key file is not ASCII hex") from exc
    text = text.strip()
    if len(text) != 64:
        raise MigrateError("GRANT_KEY_FORMAT", "the private key file must be 64 hex characters")
    if any(char not in "0123456789abcdef" for char in text):
        raise MigrateError("GRANT_KEY_FORMAT", "the private key file must be lowercase hex")
    return bytes.fromhex(text)


def grant_key_document(seed):
    """The public view of one Ed25519 grant key, with its out-of-band fingerprint."""
    seed_bytes = bytes(seed)
    public_key = ed25519.public_key_from_seed(seed_bytes)
    return {
        "seed": seed_bytes,
        "public_key": public_key,
        "public_key_pem": ed25519.encode_public_key_pem(public_key),
        "source_grant_key_sha256": ed25519.public_key_fingerprint(public_key),
    }


def _require_authority_dir(authority_root, *, create=False, chmod_fn=os.chmod):
    """The authority directory must be a real `0700` directory."""
    root = Path(str(authority_root))
    if not root.exists():
        if not create:
            raise MigrateError("GRANT_KEY_MISSING", "no authority directory at %s" % root)
        root.mkdir(parents=True, exist_ok=True, mode=AUTHORITY_DIR_MODE)
        chmod_fn(str(root), AUTHORITY_DIR_MODE)
    try:
        listed = os.lstat(str(root))
    except OSError as exc:
        raise MigrateError("AUTHORITY_DIR_MODE", "the authority directory could not be inspected") from exc
    if stat.S_ISLNK(listed.st_mode) or not stat.S_ISDIR(listed.st_mode):
        raise MigrateError("AUTHORITY_DIR_MODE", "the authority root must be a real directory")
    mode = stat.S_IMODE(listed.st_mode)
    if mode != AUTHORITY_DIR_MODE:
        raise MigrateError(
            "AUTHORITY_DIR_MODE",
            "the authority directory mode is %o, expected 0700" % mode,
        )
    return root


def _fsync_dir(path):
    dir_fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def write_grant_key_file(path, seed, *, open_fn=os.open, write_fn=os.write, fsync_fn=os.fsync,
                         close_fn=os.close, chmod_fn=os.chmod):
    """AC2: persist the Ed25519 private key with mode `0600`.

    The temporary name is created exclusively and only removed when this call
    created it; the directory is synced after the removal, so no second `0600`
    name survives a crash. No-replace publication is kept via `os.link`.
    """
    body = encode_grant_private_key(seed)
    parent = _require_authority_dir(Path(str(path)).parent, create=True, chmod_fn=chmod_fn)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    temporary = parent / (".cutover-grant-signing.key.%s" % os.urandom(8).hex())
    fd = None
    created = False
    published = False
    try:
        fd = open_fn(str(temporary), flags, GRANT_KEY_MODE)
        created = True
        chmod_fn(str(temporary), GRANT_KEY_MODE)
        pending = body
        written = 0
        while pending:
            count = write_fn(fd, pending)
            if not count:
                raise MigrateError("GRANT_KEY_WRITE_SHORT", "the grant key write made no progress")
            written += int(count)
            pending = body[written:]
        if written != len(body):
            raise MigrateError("GRANT_KEY_WRITE_SHORT", "the grant key write was short")
        fsync_fn(fd)
        close_fn(fd)
        fd = None
        os.link(str(temporary), str(path))
        published = True
        result = {
            "path": str(path),
            "mode": stat.S_IMODE(os.lstat(str(path)).st_mode),
            "bytes": len(body),
            "source_grant_key_pem": grant_key_document(seed)["public_key_pem"],
            "source_grant_key_sha256": grant_key_document(seed)["source_grant_key_sha256"],
        }
    finally:
        if fd is not None:
            try:
                close_fn(fd)
            except OSError:
                pass
        if created:
            # Only the name this call created may be unlinked, and the removal
            # is made durable after the link: link, unlink, then parent fsync.
            cleanup_error = None
            try:
                os.unlink(str(temporary))
            except FileNotFoundError:
                pass
            except OSError as exc:
                cleanup_error = exc
            _fsync_dir(parent)
            if cleanup_error is not None:
                raise MigrateError(
                    "GRANT_KEY_CLEANUP_FAILED",
                    "temporary grant key %s could not be removed (published=%s): %s"
                    % (temporary.name, published, cleanup_error),
                ) from cleanup_error
    return result


def load_grant_key(authority_root, *, read_bytes=None):
    """Load the grant key from `$AUTHORITY_ROOT/cutover-grant-signing.key`."""
    root = _require_authority_dir(authority_root, create=False)
    path = grant_key_path(root)
    # `O_NONBLOCK` keeps a FIFO from blocking the type check that follows.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except FileNotFoundError as exc:
        raise MigrateError("GRANT_KEY_MISSING", "no cutover grant signing key at %s" % path.name) from exc
    except OSError as exc:
        raise MigrateError(
            "GRANT_KEY_MODE",
            "the grant signing key could not be opened without following links",
        ) from exc
    try:
        pinned = os.fstat(fd)
        if not stat.S_ISREG(pinned.st_mode):
            raise MigrateError("GRANT_KEY_MODE", "the grant signing key is not a regular file")
        mode = stat.S_IMODE(pinned.st_mode)
        if mode != GRANT_KEY_MODE:
            raise MigrateError("GRANT_KEY_MODE", "the grant signing key mode is %o, expected 0600" % mode)
        if read_bytes is not None:
            body = read_bytes()
        else:
            chunks = []
            while True:
                piece = os.read(fd, 4096)
                if not piece:
                    break
                chunks.append(piece)
            body = b"".join(chunks)
    finally:
        os.close(fd)
    seed = decode_grant_private_key(body)
    return grant_key_document(seed)


def grant_public_view(authority_root):
    """`migrate show-grant-pubkey` output: PEM and the out-of-band SHA-256 fingerprint."""
    document = load_grant_key(authority_root)
    return {
        "source_grant_pubkey_pem": document["public_key_pem"],
        "source_grant_key_sha256": document["source_grant_key_sha256"],
        "key_path": GRANT_KEY_NAME,
    }



def _tree_paths_nofollow(root):
    """Yield `root` and every descendant without following symlinks."""
    root = Path(str(root))
    yield root
    try:
        root_info = os.lstat(root)
    except OSError:
        return
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(dirnames + filenames):
            yield Path(dirpath) / name


def close_freeze_stop_barrier(docker, services):
    """Stop every present container by its captured id and require the three-field barrier."""
    fields = {}
    for name in sorted(services):
        entry = services[name]
        if not entry.get("existed"):
            continue
        target = str(entry.get("cid") or "")
        if not target:
            raise MigrateError("FREEZE_SERVICE_INCOMPLETE", "service %s has no captured container id" % name)
        rc, _out, err = docker.run(["update", "--restart=no", target])
        if rc != 0:
            raise MigrateError("BACKUP_BARRIER_UPDATE_FAILED", "docker update failed for %s: %s" % (name, str(err).strip()))
        rc, _out, err = docker.run(["stop", target])
        if rc != 0:
            raise MigrateError("BACKUP_BARRIER_STOP_FAILED", "docker stop failed for %s: %s" % (name, str(err).strip()))
        rc, out, err = docker.run(["inspect", target])
        if rc != 0:
            raise MigrateError("BACKUP_BARRIER_INSPECT_FAILED", "docker inspect failed for %s: %s" % (name, str(err).strip()))
        payload = json.loads(out)
        raw = payload[0] if isinstance(payload, list) else payload
        if str(raw.get("Id") or "") != target:
            raise MigrateError("FREEZE_INVENTORY_MISMATCH",
                               "the stopped container for %s is not the captured id %s" % (name, target))
        fields[name] = br.barrier_fields(raw)
    open_names = sorted(
        name for name, state in fields.items()
        if not (state["running"] is False and state["restart_policy"] == "no" and state["status"] == "exited")
    )
    if open_names:
        raise MigrateError("BACKUP_BARRIER_OPEN", "stop barrier left open: %s" % ",".join(open_names))
    return {"fields": fields, "open": open_names}


def assert_phase1_stop_barrier(docker, services):
    """Refuse the Phase 1 drain unless every captured container still shows the three-field barrier.

    Only the container ids this freeze recorded count. The running authority
    anchor and unrelated projects on the same daemon are not part of it, and a
    listing without a recorded container would prove nothing.
    """
    if docker is None:
        raise MigrateError("STOP_BARRIER_OPEN", "phase 1 drain requires a Docker reader for the stop barrier")
    if not isinstance(services, dict) or not services:
        raise MigrateError("STOP_BARRIER_OPEN", "phase 1 drain requires the frozen service tuples")
    reader = DockerCallAdapter(docker)
    stopped = {}
    for name in sorted(services):
        entry = services[name]
        if not entry.get("existed"):
            continue
        cid = str(entry.get("cid") or "")
        if not cid:
            raise MigrateError("STOP_BARRIER_OPEN", "service %s has no captured container id" % name)
        rc, out, err = reader.run(["inspect", cid])
        try:
            payload = json.loads(out) if rc == 0 else None
        except (TypeError, ValueError):
            payload = None
        raw = payload[0] if isinstance(payload, list) and payload else payload
        if not isinstance(raw, dict) or str(raw.get("Id") or "") != cid:
            raise MigrateError(
                "STOP_BARRIER_OPEN", "the captured container of %s cannot be proven stopped: %s" % (name, str(err).strip()),
            )
        if br.barrier_fields(raw) != {"running": False, "restart_policy": "no", "status": "exited"}:
            raise MigrateError(
                "STOP_BARRIER_OPEN", "service %s left the stop barrier; phase 1 requires it closed" % name,
            )
        stopped[name] = cid
    return {"containers": stopped, "running": 0}


SIGTERM_EXIT_BASE = 128


PASSPHRASE_FILE_MODE = 0o600


PASSPHRASE_MAX_BYTES = 4096


PLAINTEXT_STAGING_PREFIX = "mega2-migrate-plaintext-"


PLAINTEXT_STAGING_MODE = 0o700


PASSPHRASE_CHILD_ARGV_TOKENS = ("--passphrase-fd", "--passphrase-file", "--passphrase", "--unencrypted")


PASSPHRASE_FILE_ENV = "MEGA2_MIGRATE_PASSPHRASE_FILE"


PASSPHRASE_FD_ENV = "MEGA2_MIGRATE_PASSPHRASE_FD"


def _passphrase_line(data):
    """Decode one passphrase line the same way for a file and an fd."""
    raw = bytes(data)
    if b"\n" in raw:
        raw = raw.split(b"\n", 1)[0]
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    if not raw:
        raise MigrateError("PASSPHRASE_EMPTY", "the passphrase source returned no bytes")
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MigrateError("PASSPHRASE_INVALID", "the passphrase is not valid UTF-8") from exc
    return raw


def read_passphrase_file(path, *, lstat=os.lstat):
    """AC6/AC7: only a `0600` regular passphrase file is accepted."""
    try:
        info = lstat(str(path))
    except OSError as exc:
        raise MigrateError("PASSPHRASE_FILE_PERMISSIONS", "passphrase file is not readable") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MigrateError("PASSPHRASE_FILE_PERMISSIONS", "passphrase file must be a regular 0600 file")
    mode = stat.S_IMODE(info.st_mode)
    if mode != PASSPHRASE_FILE_MODE:
        raise MigrateError("PASSPHRASE_FILE_PERMISSIONS", "passphrase file mode must be 0600")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise MigrateError("PASSPHRASE_FILE_PERMISSIONS", "passphrase file could not be opened") from exc
    try:
        opened = os.fstat(fd)
        if stat.S_IMODE(opened.st_mode) != PASSPHRASE_FILE_MODE or not stat.S_ISREG(opened.st_mode):
            raise MigrateError("PASSPHRASE_FILE_PERMISSIONS", "passphrase file changed mode before it was read")
        chunks = []
        total = 0
        while True:
            block = os.read(fd, 4096)
            if not block:
                break
            chunks.append(block)
            total += len(block)
            if total > 4096:
                raise MigrateError("PASSPHRASE_FILE_PERMISSIONS", "passphrase file is too large")
    finally:
        os.close(fd)
    return _passphrase_line(b"".join(chunks))


def read_passphrase_fd(fd, *, read_fd=None):
    """AC8: read the passphrase from a numeric fd; it never appears in argv."""
    reader = read_fd or os.read
    chunks = []
    try:
        while True:
            block = reader(int(fd), 4096)
            if not block:
                break
            chunks.append(block)
            if b"\n" in block:
                break
    except (OSError, ValueError, TypeError) as exc:
        raise MigrateError("PASSPHRASE_FD_INVALID", "the passphrase fd could not be read") from exc
    return _passphrase_line(b"".join(chunks))


def read_passphrase_tty(prompt="migrate export passphrase: ", *, getpass_fn=None, tty_path="/dev/tty", signal_module=None):
    """No-echo TTY read. Handlers are installed before echo is muted."""
    import signal as signal_mod
    import termios
    import warnings

    module = signal_module or signal_mod
    try:
        fd = os.open(str(tty_path), os.O_RDWR | getattr(os, "O_NOCTTY", 0))
    except OSError as exc:
        raise MigrateError("PASSPHRASE_TTY_REQUIRED", "interactive passphrase input requires a controlling TTY") from exc
    value = None
    original = None
    old_handlers = {}
    muted = False
    try:
        if not os.isatty(fd):
            raise MigrateError("PASSPHRASE_TTY_REQUIRED", "interactive passphrase input requires a TTY")
        try:
            original = termios.tcgetattr(fd)
        except termios.error as exc:
            raise MigrateError("PASSPHRASE_TTY_REQUIRED", "TTY echo control is unavailable") from exc

        def _restore_on_signal(signum, _frame):
            try:
                if original is not None:
                    termios.tcsetattr(fd, termios.TCSANOW, original)
            finally:
                raise SystemExit(SIGTERM_EXIT_BASE + int(signum))

        for signum in (getattr(module, "SIGTERM", None), getattr(module, "SIGINT", None), getattr(module, "SIGHUP", None)):
            if signum is None:
                continue
            try:
                old_handlers[signum] = module.getsignal(signum)
                module.signal(signum, _restore_on_signal)
            except (ValueError, OSError) as exc:
                raise MigrateError("PASSPHRASE_TTY_REQUIRED", "TTY signal handlers could not be installed") from exc
        quiet = list(original)
        quiet[3] = quiet[3] & ~termios.ECHO
        try:
            termios.tcsetattr(fd, termios.TCSANOW, quiet)
        except termios.error as exc:
            raise MigrateError("PASSPHRASE_TTY_REQUIRED", "TTY echo could not be disabled") from exc
        muted = True
        try:
            if getpass_fn is None:
                os.write(fd, prompt.encode("utf-8"))
                chunks = []
                while True:
                    block = os.read(fd, 1)
                    if not block or block == b"\n":
                        break
                    chunks.append(block)
                value = b"".join(chunks)
            else:
                with warnings.catch_warnings():
                    warnings.simplefilter("error")
                    try:
                        value = getpass_fn(prompt)
                    except Warning as exc:
                        raise MigrateError("PASSPHRASE_TTY_REQUIRED", "TTY echo control failed") from exc
        finally:
            if muted and original is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSANOW, original)
                except termios.error:
                    pass
    finally:
        for signum, previous in old_handlers.items():
            try:
                module.signal(signum, previous)
            except (ValueError, OSError):
                pass
        os.close(fd)
    if value is None:
        raise MigrateError("PASSPHRASE_EMPTY", "no passphrase was entered on the TTY")
    if isinstance(value, bytes):
        raw = value[:-1] if value.endswith(b"\r") else value
        if not raw:
            raise MigrateError("PASSPHRASE_EMPTY", "no passphrase was entered on the TTY")
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MigrateError("PASSPHRASE_INVALID", "the passphrase is not valid UTF-8") from exc
        return raw
    text = str(value).rstrip("\r\n")
    if not text:
        raise MigrateError("PASSPHRASE_EMPTY", "no passphrase was entered on the TTY")
    return text.encode("utf-8")


def resolve_export_passphrase(options, *, getpass_fn=None, read_fd=None, lstat=os.lstat, tty_path="/dev/tty"):
    """Resolve exactly one passphrase source. The audit record carries no secret and no length."""
    file_path = options.get("passphrase_file")
    fd = options.get("passphrase_fd")
    if file_path and fd is not None:
        raise MigrateError("PASSPHRASE_SOURCE_CONFLICT", "use --passphrase-file or --passphrase-fd, not both")
    if file_path:
        source = "file"
        secret = read_passphrase_file(file_path, lstat=lstat)
    elif fd is not None:
        source = "fd"
        secret = read_passphrase_fd(fd, read_fd=read_fd)
    else:
        source = "tty"
        secret = read_passphrase_tty(getpass_fn=getpass_fn, tty_path=tty_path)
    return {
        "source": source,
        "passphrase": secret,
        "audit": {"source": source, "redacted": True},
    }


def child_argv_without_passphrase_sources(argv):
    """Drop passphrase source options and their values from a child argv."""
    cleaned = []
    pending = list(argv)
    while pending:
        token = str(pending.pop(0))
        name, has_equals, _inline = token.partition("=")
        if name in ("--passphrase-file", "--passphrase-fd", "--passphrase"):
            if not has_equals and pending and not str(pending[0]).startswith("-"):
                pending.pop(0)
            continue
        cleaned.append(token)
    return cleaned


def assert_child_argv_clean(argv, passphrase=None, derived_keys=()):
    """AC8: no passphrase source option, passphrase or derived key in child argv."""
    tokens = [str(token) for token in argv]
    leaked = False
    for token in tokens:
        if any(marker in token for marker in PASSPHRASE_CHILD_ARGV_TOKENS):
            leaked = True
    secrets = []
    if passphrase is not None:
        secrets.append(bytes(passphrase))
    derived = []
    for key in derived_keys or ():
        raw = bytes(key)
        derived.append(raw)
        derived.append(raw.hex().encode("ascii"))
    for token in tokens:
        encoded = token.encode("utf-8", "replace")
        for secret in derived:
            if secret and secret in encoded:
                leaked = True
        for secret in secrets:
            if not secret:
                continue
            text = secret.decode("utf-8", "replace")
            if token == text or encoded == secret:
                leaked = True
            if token == "pass:" + text or token.endswith("=" + text):
                leaked = True
            if len(secret) >= 8 and (secret in encoded or text in token):
                leaked = True
    if leaked:
        raise MigrateError("PASSPHRASE_IN_CHILD_ARGV", "a passphrase source leaked into a child argv")
    return {"argv": len(tokens), "passphrase_tokens": 0}


def admit_export_passphrase_sources(args, environ=None):
    """Validate a public export passphrase source before the closed gate.

    The shell may already have stripped the flags and handed the path or fd
    number over in the environment. The secret itself is never an environment
    value. Validation happens before the file or descriptor is trusted.
    """
    environment = os.environ if environ is None else environ
    file_path = environment.get(PASSPHRASE_FILE_ENV) or None
    fd_text = environment.get(PASSPHRASE_FD_ENV) or None
    pending = list(args or ())
    index = 0
    while index < len(pending):
        token = str(pending[index])
        name, has_equals, inline = token.partition("=")
        if name == "--unencrypted" and not has_equals:
            raise MigrateError("UNENCRYPTED_REMOVED", "migrate export no longer accepts --unencrypted")
        if name in ("--passphrase-file", "--passphrase-fd"):
            if has_equals:
                value = inline
                index += 1
            else:
                if index + 1 >= len(pending):
                    raise MigrateError("MISSING_VALUE", "the passphrase source option needs a value")
                value = str(pending[index + 1])
                index += 2
            if name == "--passphrase-file":
                if file_path:
                    raise MigrateError("PASSPHRASE_SOURCE_CONFLICT", "use one passphrase source")
                file_path = value
            else:
                if fd_text:
                    raise MigrateError("PASSPHRASE_SOURCE_CONFLICT", "use one passphrase source")
                fd_text = value
            continue
        if name == "--passphrase" or token.startswith("--passphrase="):
            raise MigrateError("UNKNOWN_ARGUMENT", "The argument is not registered.")
        index += 1
    if file_path and fd_text:
        raise MigrateError("PASSPHRASE_SOURCE_CONFLICT", "use --passphrase-file or --passphrase-fd, not both")
    if file_path:
        read_passphrase_file(file_path)
    elif fd_text is not None:
        if not str(fd_text).isdigit():
            raise MigrateError("PASSPHRASE_FD_INVALID", "the passphrase fd is not a numeric descriptor")
        read_passphrase_fd(int(fd_text))
    environment.pop(PASSPHRASE_FILE_ENV, None)
    environment.pop(PASSPHRASE_FD_ENV, None)
    return {"file": bool(file_path), "fd": fd_text is not None}


def count_plaintext_residue(work_root, staging=None):
    """AC4: leftover plaintext staging entries. A path limits the count to that attempt."""
    if staging is not None:
        path = Path(str(staging))
        return 1 if path.exists() else 0
    root = Path(str(work_root))
    if not root.is_dir():
        return 0
    return sum(1 for _path in root.glob(PLAINTEXT_STAGING_PREFIX + "*"))


def plaintext_staging_dir(work_root, tx_id=None):
    """Create an exclusive `0700` plaintext staging directory for one export attempt."""
    root = Path(str(work_root))
    root.mkdir(parents=True, exist_ok=True)
    token = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(tx_id or "stage"))
    path = root / ("%s%s-%s" % (PLAINTEXT_STAGING_PREFIX, token, os.urandom(4).hex()))
    path.mkdir(mode=PLAINTEXT_STAGING_MODE)
    os.chmod(str(path), PLAINTEXT_STAGING_MODE)
    return path


def wipe_plaintext_staging(work_root, tx_id=None, staging=None):
    """Erase only the staging directory owned by this attempt."""
    path = Path(str(staging)) if staging is not None else None
    removed = 0
    if path is not None and path.exists():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(str(path))
        else:
            path.unlink()
        removed = 1
    residue = count_plaintext_residue(work_root, staging=path)
    if residue:
        raise MigrateError("PLAINTEXT_RESIDUE", "plaintext staging survived cleanup")
    return {"removed": removed, "residue": residue, "staging": tx_id or "stage"}


def install_sigterm_wipe(work_root, tx_id=None, *, signal_module=None, staging=None):
    """Install a SIGTERM handler that wipes only this attempt, returning the previous handler."""
    import signal as signal_mod

    module = signal_module or signal_mod

    def _wipe(signum, _frame):
        wipe_plaintext_staging(work_root, tx_id, staging=staging)
        raise SystemExit(SIGTERM_EXIT_BASE + int(signum))

    previous = module.getsignal(module.SIGTERM)
    module.signal(module.SIGTERM, _wipe)
    return _wipe, previous


def run_sealed_export(work_root, *, tx_id, plaintext_writer, sealer, signal_module=None):
    """AC4: exclusive staging, wipe only this attempt, restore the prior SIGTERM handler."""
    import signal as signal_mod

    module = signal_module or signal_mod
    staging = None
    previous = None
    installed = False
    try:
        staging = plaintext_staging_dir(work_root, tx_id)
        _handler, previous = install_sigterm_wipe(
            work_root, tx_id, signal_module=module, staging=staging,
        )
        installed = True
        plaintext = plaintext_writer(staging)
        return sealer(plaintext)
    except BaseException:
        if staging is not None:
            wipe_plaintext_staging(work_root, tx_id, staging=staging)
        raise
    finally:
        if installed:
            try:
                module.signal(module.SIGTERM, previous)
            except (ValueError, OSError):
                pass
        if staging is not None:
            wipe_plaintext_staging(work_root, tx_id, staging=staging)


def drill_consistency_source(options):
    """AC5: a drill export needs `--from-backup` or `--quiesce-briefly`."""
    from_backup = options.get("from_backup")
    quiesce = bool(options.get("quiesce_briefly"))
    if from_backup and quiesce:
        raise MigrateError("DRILL_SOURCE_CONFLICT", "choose --from-backup or --quiesce-briefly, not both")
    if not from_backup and not quiesce:
        raise MigrateError(
            "DRILL_CONSISTENT_SOURCE_REQUIRED",
            "migrate export --intent=drill needs --from-backup or --quiesce-briefly",
        )
    return "from_backup" if from_backup else "quiesce_briefly"



def _storage_write_refused(exc):
    """True only for a structured freeze refusal, never for a filename or transport error."""
    errno = getattr(exc, "errno", None)
    if isinstance(exc, OSError) and errno is not None:
        return errno in (
            getattr(os, "EROFS", 30),
            getattr(os, "EACCES", 13),
            getattr(os, "EPERM", 1),
        )
    message = str(exc)
    return any(token in message for token in ("READONLY", "read-only", "read only", "AccessDenied", "EROFS"))


MIGRATE_DRILL_EXPORT_CLI_OPEN = True


MIGRATE_CUTOVER_CLI_OPEN = True


EXPORT_IDENTITY_MEMBER = "pg-physical-identity.json"


EXPORT_HEADER_MEMBER = "bundle-header.json"


EXPORT_BUNDLE_MEMBER = "bundle.json"


DRILL_METADATA_LIMIT = 4 * 1024 * 1024


EXPORT_MEMBER_MODE = 0o600


def _strict_generation(value, label):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise MigrateError("DRILL_BACKUP_INVALID", "%s must be a non-negative integer" % label)
    return value


def assert_generation_consistent(*, pg_generation, storage_generation, project="mega2"):
    """Refuse a torn snapshot. Missing evidence is not filled in from the other side."""
    pg = _strict_generation(pg_generation, "pg_generation")
    storage = _strict_generation(storage_generation, "storage_generation")
    if pg != storage:
        raise MigrateError(
            "DRILL_CROSS_GENERATION_MISMATCH",
            "project %s has PG generation %d and storage generation %d" % (project, pg, storage),
        )
    return pg


def export_destination_state(out_dir):
    """Byte identity of every regular file currently in the export directory."""
    root = Path(str(out_dir))
    state = {}
    if not root.is_dir():
        return state
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            try:
                body = path.read_bytes()
            except FileNotFoundError:
                continue
            state[str(path.relative_to(root))] = hashlib.sha256(body).hexdigest()
    return state


def _backup_invalid(message):
    raise MigrateError("DRILL_BACKUP_INVALID", message)


def _family_bound(family, database, entry=None):
    entry = entry or {}
    if not isinstance(family, dict):
        raise MigrateError(
            "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
            "database %s carries no qualified_metadata_family binding" % database,
        )
    for key in ("database", "database_oid", "table", "trigger", "bound"):
        if key not in family:
            raise MigrateError(
                "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
                "database %s qualified_metadata_family lacks %s" % (database, key),
            )
    if (family.get("bound") is not True
            or family.get("database") != database
            or family.get("table") != QUALIFIED_FAMILY_TABLE
            or family.get("trigger") != QUALIFIED_FAMILY_TRIGGER
            or entry.get("datname") != database
            or entry.get("has_mst2_physical_identity_binding") is not True
            or entry.get("mst2_metadata_family_identity") is not True):
        raise MigrateError(
            "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
            "database %s has a contradictory qualified_metadata_family binding" % database,
        )
    try:
        oid = int(family.get("database_oid"))
    except (TypeError, ValueError) as exc:
        raise MigrateError("PG_IDENTITY_QUALIFIED_FAMILY_MISSING", "database_oid is invalid") from exc
    if oid != int(entry.get("oid") or 0):
        raise MigrateError(
            "PG_IDENTITY_QUALIFIED_FAMILY_MISSING",
            "database %s qualified_metadata_family OID does not match its catalog entry" % database,
        )
    return family


def _family_unbound(database, entry):
    """True for a database without the family (`views`) whose flags all say so."""
    entry = entry or {}
    return (entry.get("has_mst2_physical_identity_binding") is False
            and entry.get("mst2_metadata_family_identity") is False
            and type(entry.get("oid")) is int
            and entry.get("qualified_metadata_family") == qualified_metadata_family_entry(database, entry["oid"], False))


def _bind_producer_families(document):
    """`backup` archives record the three binding flags per database, not the family block.

    A block is derived only when the key is absent and the flags agree; a block
    that is present is never repaired.
    """
    databases = document.get("databases") if isinstance(document, dict) else None
    for database, entry in (databases or {}).items() if isinstance(databases, dict) else ():
        if not isinstance(entry, dict) or "qualified_metadata_family" in entry:
            continue
        flags = [entry.get(key) for key in (
            "has_mst2_physical_identity_binding", "mst2_metadata_family_identity", "mst2_metadata_namespace",
        )]
        if flags in ([True] * 3, [False] * 3) and type(entry.get("oid")) is int:
            entry["qualified_metadata_family"] = qualified_metadata_family_entry(database, entry["oid"], flags[0])
    return document


def _identity_from_backup(document):
    _bind_producer_families(document)
    try:
        validate_freeze_pg_identity(document)
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "pg-physical-identity.json is not usable") from exc
    databases = document.get("databases") or {}
    if not databases:
        _backup_invalid("pg-physical-identity.json names no database")
    bound = 0
    for database, entry in databases.items():
        if _family_unbound(database, entry):
            continue
        _family_bound((entry or {}).get("qualified_metadata_family"), database, entry)
        bound += 1
    if not bound:
        raise MigrateError(
            "PG_IDENTITY_QUALIFIED_FAMILY_MISSING", "no database carries a bound qualified_metadata_family",
        )
    return document


def _archive_member_bytes(archive_path):
    bodies = {}
    try:
        with tarfile.open(str(archive_path), "r:gz") as archive:
            for member in archive:
                if not member.isfile():
                    _backup_invalid("archive member is not a regular file")
                handle = archive.extractfile(member)
                if handle is None:
                    _backup_invalid("archive member could not be read")
                bodies[member.name] = handle.read()
    except MigrateError:
        raise
    except (tarfile.TarError, EOFError, OSError, EOFError) as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "the backup archive could not be read") from exc
    return bodies


def validate_drill_backup(archive_path, *, project="mega2", expected_generation=None):
    """Verify a producer backup archive before any drill export output is written."""
    path = Path(str(archive_path))
    if path.is_symlink() or not path.is_file():
        _backup_invalid("backup archive must be a regular file")
    try:
        record = br.verify_archive(path)
    except br.BackupError as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "the backup archive failed verification") from exc
    except (tarfile.TarError, EOFError, OSError, ValueError) as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "the backup archive could not be verified") from exc
    if record.get("bundle_kind") != br.BUNDLE_KIND_BACKUP:
        _backup_invalid("drill export accepts only a bundle_kind=backup archive")
    # The streaming verifier keeps only a projection of the index, so read the
    # full manifest.json and re-check it against the sidecar-anchored digest.
    bodies = _archive_member_bytes(path)
    raw_index = bodies.get("manifest.json")
    if raw_index is None or hashlib.sha256(raw_index).hexdigest() != str(record.get("index_sha256") or ""):
        _backup_invalid("backup archive manifest.json does not match the verified index digest")
    try:
        index = json.loads(raw_index.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        _backup_invalid("backup archive manifest.json is not valid JSON")
    if not isinstance(index, dict):
        _backup_invalid("backup archive manifest.json is not an object")
    extra = index.get("extra") or {}
    if not isinstance(extra, dict):
        _backup_invalid("backup archive extra metadata is missing")
    archive_project = extra.get("project")
    if archive_project != project:
        raise MigrateError(
            "DRILL_BACKUP_PROJECT_MISMATCH",
            "backup archive project does not match the deployment",
        )
    if "pg_generation" not in extra or "storage_generation" not in extra:
        raise MigrateError("DRILL_CROSS_GENERATION_MISMATCH", "backup archive lacks independent generation evidence")
    generation = assert_generation_consistent(
        pg_generation=extra.get("pg_generation"),
        storage_generation=extra.get("storage_generation"),
        project=project,
    )
    if expected_generation is not None and generation != _strict_generation(expected_generation, "expected_generation"):
        raise MigrateError("DRILL_CROSS_GENERATION_MISMATCH", "backup generation does not match the deployment")
    prepared = extra.get("prepared_xacts")
    if isinstance(prepared, bool) or not isinstance(prepared, int) or prepared != 0:
        raise MigrateError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "backup archive does not prove pg_prepared_xacts == 0",
        )
    recorded_members = record.get("members") or []
    if len(recorded_members) + 1 != len(bodies):
        _backup_invalid("archive member set changed during verification")
    for expected in recorded_members:
        name = expected.get("name")
        body = bodies.get(name)
        if body is None or hashlib.sha256(body).hexdigest() != expected.get("sha256"):
            _backup_invalid("archive bytes differ from the verified member digest for %s" % name)
    if EXPORT_IDENTITY_MEMBER not in bodies:
        raise MigrateError("PG_IDENTITY_QUALIFIED_FAMILY_MISSING", "backup archive has no pg-physical-identity.json")
    if len(bodies[EXPORT_IDENTITY_MEMBER]) > DRILL_METADATA_LIMIT:
        _backup_invalid("pg-physical-identity.json exceeds the metadata limit")
    try:
        identity = json.loads(bodies[EXPORT_IDENTITY_MEMBER].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "pg-physical-identity.json is not valid JSON") from exc
    _identity_from_backup(identity)
    data_names = [name for name in bodies if name not in ("manifest.json", EXPORT_IDENTITY_MEMBER)]
    if not data_names:
        _backup_invalid("backup archive carries no snapshot data")
    return {
        "project": project,
        "generation": generation,
        "pg_generation": extra.get("pg_generation"),
        "storage_generation": extra.get("storage_generation"),
        "identity": identity,
        "members": bodies,
        "deployment_id": extra.get("deployment_id") or "drill-export",
        "record": record,
    }


def _tar_payload(members):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, body in members:
            raw = bytes(body)
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            info.mode = EXPORT_MEMBER_MODE
            info.mtime = 0
            archive.addfile(info, io.BytesIO(raw))
    return buffer.getvalue()


def _payload_identity(plaintext):
    try:
        with tarfile.open(fileobj=io.BytesIO(plaintext), mode="r:") as archive:
            member = archive.getmember(EXPORT_IDENTITY_MEMBER)
            handle = archive.extractfile(member)
            document = json.loads(handle.read().decode("utf-8"))
    except (tarfile.TarError, KeyError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError("PG_IDENTITY_QUALIFIED_FAMILY_MISSING", "sealed payload has no identity member") from exc
    return _identity_from_backup(document)


def _write_exclusive_member(directory, name, payload):
    path = Path(directory) / name
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, EXPORT_MEMBER_MODE)
    try:
        os.fchmod(fd, EXPORT_MEMBER_MODE)
        view = memoryview(bytes(payload))
        written = 0
        while written < len(view):
            count = os.write(fd, view[written:])
            if not count:
                raise MigrateError("EXPORT_WRITE_SHORT", "export member write made no progress")
            written += count
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def _publish_export_members(out_dir, members, tx_id):
    """Publish one complete set, removing only this attempt's verified links on failure."""
    root = Path(str(out_dir))
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / (".drill-export-%s.lock" % hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:16])
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    staging = None
    published = []
    try:
        os.fchmod(lock_fd, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        staging = root / (".drill-export-%s-%s" % (tx_id or "tx", os.urandom(4).hex()))
        staging.mkdir(mode=0o700)
        for name, payload in members:
            dest = root / name
            if dest.exists() or dest.is_symlink():
                raise MigrateError("EXPORT_DESTINATION_EXISTS", "export destination already exists")
            _write_exclusive_member(staging, name, payload)
        for name, _payload in members:
            source = staging / name
            dest = root / name
            if dest.exists() or dest.is_symlink():
                raise MigrateError("EXPORT_DESTINATION_EXISTS", "export destination already exists")
            os.link(str(source), str(dest))
            published.append((source, dest))
        dir_fd = os.open(str(root), os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        for source, dest in published:
            try:
                if dest.stat().st_ino == source.stat().st_ino:
                    dest.unlink()
            except OSError:
                pass
        raise
    finally:
        if staging is not None:
            shutil.rmtree(str(staging), ignore_errors=True)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
    return [dest for _source, dest in published]


def _probe_digest(probe):
    if probe is None:
        raise MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "a storage sentinel probe is missing")
    if hasattr(probe, "digest"):
        return probe.digest()
    if callable(probe):
        return probe()
    raise MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "a storage sentinel probe is unusable")


def _restore_probe(probe, saved):
    restore = getattr(probe, "restore", None)
    if not callable(restore):
        raise MigrateError("DRILL_STORAGE_RESTORE_REQUIRED", "a storage probe has no restore capability")
    restore(saved)


def _snapshot_probes(probes):
    saved = {}
    for name in ("pg", "redis", "rustfs"):
        if name not in (probes or {}):
            raise MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "PG, Redis and RustFS sentinels are required")
        probe = probes[name]
        if not callable(getattr(probe, "restore", None)):
            raise MigrateError("DRILL_STORAGE_RESTORE_REQUIRED", "storage probe %s cannot be restored" % name)
        saved[name] = (_probe_digest(probe), getattr(probe, "value", None))
    return saved


def _restore_probes(probes, saved):
    errors = []
    for name, state in saved.items():
        try:
            _restore_probe(probes[name], state)
        except Exception as exc:
            errors.append((name, exc))
    for name, state in saved.items():
        try:
            if _probe_digest(probes[name]) != state[0]:
                errors.append((name, MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "%s was not restored" % name)))
        except Exception as exc:
            errors.append((name, exc))
    if errors:
        raise MigrateError("DRILL_STORAGE_RESTORE_FAILED", "storage restoration failed: %s" % errors)


def run_quiesce_briefly(snapshot_fn, probes, *, out_dir, quiesce=None, resume=None):
    """Quiesce, sample every store, run the operation and prove the stores did not change.

    The baseline is taken after the pause, so a write that lands before it is
    part of the snapshot. Whatever happens, including a signal, the paused
    services are resumed; a failed resume is an error even when the snapshot
    itself succeeded. The return value is private to the caller until then.
    """
    del out_dir
    saved = None
    try:
        if quiesce is not None:
            quiesce()
        saved = _snapshot_probes(probes)
        payload = snapshot_fn()
        for name, state in saved.items():
            if _probe_digest(probes[name]) != state[0]:
                raise MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "storage sentinel %s changed" % name)
    except BaseException as exc:
        failure = None
        if saved is not None:
            try:
                _restore_probes(probes, saved)
            except MigrateError as restore_exc:
                failure = restore_exc
        if resume is not None:
            try:
                resume()
            except MigrateError as resume_exc:
                failure = resume_exc if failure is None else MigrateError(
                    failure.code, "%s; %s" % (failure.message, resume_exc.message),
                )
        if failure is not None:
            raise failure from exc
        raise
    if resume is not None:
        resume()
    return payload


def export_tail_prepared_xacts(pg, managed_dbs):
    """Require one explicit, valid zero count for the managed database set."""
    rows = pg.query(br.PREPARED_XACTS_SQL, (list(managed_dbs),))
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise MigrateError("EXTERNAL_PG_PREPARED_XACTS_UNKNOWN", "prepared transaction count is missing")
    pending = rows[0].get("pending")
    if isinstance(pending, bool) or not isinstance(pending, int) or pending < 0:
        raise MigrateError("EXTERNAL_PG_PREPARED_XACTS_UNKNOWN", "prepared transaction count is invalid")
    if pending:
        raise MigrateError(
            "EXTERNAL_PG_PREPARED_XACTS_PRESENT",
            "drill-export-tail still holds %d prepared transaction(s)" % pending,
        )
    return {"phase": "drill-export-tail", "pending": 0, "managed_dbs": [str(db) for db in managed_dbs]}


def _header_for_export(header_fields, generation, deployment_id, authority_root):
    fields = dict(header_fields or {})
    fields["bundle_kind"] = "drill"
    fields["source_generation"] = int(generation)
    fields.setdefault("source_deployment_id", deployment_id or "drill-export")
    fields.setdefault("freeze_seq", 0)
    if "source_grant_pubkey_pem" not in fields or "source_grant_key_sha256" not in fields:
        if not authority_root:
            raise MigrateError("GRANT_KEY_MISSING", "drill export needs the source grant public key")
        view = grant_public_view(authority_root)
        fields["source_grant_pubkey_pem"] = view["source_grant_pubkey_pem"]
        fields["source_grant_key_sha256"] = view["source_grant_key_sha256"]
    return fields


def quiesce_snapshot_members(snapshot, managed_dbs):
    """`snapshot.bin` is the first managed database; every further one is `db/<name>.dump`."""
    if not isinstance(snapshot, dict):
        return [("snapshot.bin", bytes(snapshot))]
    names = [str(name) for name in managed_dbs]
    if set(snapshot) != set(names) or not all(snapshot.values()):
        raise MigrateError(
            "DRILL_BACKUP_INVALID", "the snapshot holds %s, not every managed database of %s" % (sorted(snapshot), names),
        )
    return [
        ("db/%s.dump" % name if index else "snapshot.bin", bytes(snapshot[name])) for index, name in enumerate(names)
    ]


def _run_quiesce_export(
    *, options, out_dir, passphrase, master_salt, enc_salt, project, pg, managed_dbs,
    probe, header_fields, storage_probes, pg_generation, storage_generation, tx_id,
    authority_root, snapshot_fn, generation_reader=None, quiesce=None, resume=None,
):
    if pg is None or not managed_dbs:
        raise MigrateError("MIGRATE_DRIVERS_REQUIRED", "quiesce drill export needs PostgreSQL drivers")
    expected_generation = assert_generation_consistent(
        pg_generation=pg_generation, storage_generation=storage_generation, project=project,
    )
    export_tail_prepared_xacts(pg, managed_dbs)
    identity = {}

    def operation():
        identity.update(collect_freeze_pg_identity(pg, managed_dbs))
        if snapshot_fn is None:
            raise MigrateError("MIGRATE_DRIVERS_REQUIRED", "quiesce drill export needs a snapshot provider")
        snapshot = snapshot_fn()
        if generation_reader is not None:
            current = generation_reader() or {}
            assert_generation_consistent(
                pg_generation=current.get("pg_generation", current.get("pg")),
                storage_generation=current.get("storage_generation", current.get("storage")),
                project=project,
            )
            if int(current.get("pg_generation", current.get("pg"))) != expected_generation:
                raise MigrateError("DRILL_CROSS_GENERATION_MISMATCH", "generation changed during quiesce")
        members = [
            (EXPORT_IDENTITY_MEMBER, json.dumps(identity, sort_keys=True).encode("utf-8")),
        ] + quiesce_snapshot_members(snapshot, managed_dbs)
        plaintext = _tar_payload(members)
        _payload_identity(plaintext)
        deployment_id = (header_fields or {}).get("source_deployment_id") or "drill-export"
        header = _header_for_export(header_fields, expected_generation, deployment_id, authority_root)
        sealed = seal_bundle(
            plaintext=plaintext, passphrase=passphrase, master_salt=master_salt,
            enc_salt=enc_salt, header_fields=header, probe=probe,
        )
        export_tail_prepared_xacts(pg, managed_dbs)
        opened = open_bundle(
            envelope={"header": sealed["header"], "raw_ciphertext": sealed["raw_ciphertext"]},
            passphrase=passphrase, probe=probe,
        )
        _payload_identity(opened)
        return sealed

    # Nothing is public until the stores are proven unchanged and running again.
    sealed = run_quiesce_briefly(
        operation, storage_probes, out_dir=out_dir, quiesce=quiesce, resume=resume,
    )
    bundle_doc = {"header": sealed["header"], "raw_ciphertext": sealed["raw_ciphertext"].hex()}
    _publish_export_members(
        out_dir,
        (
            (EXPORT_IDENTITY_MEMBER, (json.dumps(identity, sort_keys=True) + "\n").encode("utf-8")),
            (EXPORT_HEADER_MEMBER, (json.dumps(sealed["header"], sort_keys=True) + "\n").encode("utf-8")),
            (EXPORT_BUNDLE_MEMBER, (json.dumps(bundle_doc, sort_keys=True) + "\n").encode("utf-8")),
        ),
        tx_id,
    )
    return {
        "ok": True, "bundle_kind": "drill", "source": "quiesce_briefly",
        "generation": expected_generation, "final_snapshot_sha256": sealed["final_snapshot_sha256"],
        "source_storage_changed": 0, "out_dir": str(out_dir),
    }


def run_drill_export(
    *,
    options,
    manifest_path=None,
    out_dir,
    passphrase,
    master_salt,
    enc_salt,
    project="mega2",
    pg=None,
    managed_dbs=(),
    managed_roles=(),
    unrelated_db=None,
    probe=None,
    run=None,
    payload=None,
    header_fields=None,
    export_metadata=None,
    storage_probes=None,
    pg_generation=None,
    storage_generation=None,
    tx_id="drill",
    authority_root=None,
    snapshot_fn=None,
    generation_reader=None,
    quiesce=None,
    resume=None,
    source=None,
    dir_sync=None,
    docker=None,
):
    """Produce a `bundle_kind="drill"` export from a verified backup or a quiesced snapshot."""
    del managed_roles, unrelated_db, payload, run, dir_sync
    intent = str(options.get("intent") or "")
    if intent != "drill":
        raise MigrateError(
            "MIGRATE_CUTOVER_NOT_YET_ENABLED",
            "migrate export --intent=%s is not open; only --intent=drill is" % (intent or "?"),
        )
    if manifest_path is not None:
        migrate_export_authority(manifest_path, authority_root, docker=docker)
    source = source or drill_consistency_source(options)
    # DL-53: default the importer-facing metadata into the sealed header.
    # DL-34: the MAC covers the identity marker and the payload really
    # carries the member, so an unauthenticated sibling file is not proof.
    header_fields = dict(header_fields or {})
    header_fields.update(drill_export_header_metadata(header_fields, project=project,
                                                      metadata=export_metadata))
    header_fields["physical_identity_member"] = EXPORT_IDENTITY_MEMBER
    if source == "quiesce_briefly":
        return _run_quiesce_export(
            options=options, out_dir=out_dir, passphrase=passphrase, master_salt=master_salt,
            enc_salt=enc_salt, project=project, pg=pg, managed_dbs=managed_dbs,
            probe=probe, header_fields=header_fields, storage_probes=storage_probes,
            pg_generation=pg_generation, storage_generation=storage_generation, tx_id=tx_id,
            authority_root=authority_root, snapshot_fn=snapshot_fn,
            generation_reader=generation_reader, quiesce=quiesce, resume=resume,
        )
    before = export_destination_state(out_dir)
    identity = None
    generation = None
    deployment_id = None
    sealed_members = None
    try:
        if source != "from_backup":
            raise MigrateError("DRILL_CONSISTENT_SOURCE_REQUIRED", "unknown drill export source %s" % source)
        else:
            verified = validate_drill_backup(options.get("from_backup"), project=project)
            identity = verified["identity"]
            generation = verified["generation"]
            deployment_id = verified["deployment_id"]
            members = [(EXPORT_IDENTITY_MEMBER, json.dumps(identity, sort_keys=True).encode("utf-8"))]
            for name, body in verified["members"].items():
                if name in ("manifest.json", EXPORT_IDENTITY_MEMBER):
                    continue
                members.append((name, body))
            sealed_members = members
            if pg is not None:
                export_tail_prepared_xacts(pg, managed_dbs or tuple(identity["databases"]))
        plaintext = _tar_payload(sealed_members)
        _payload_identity(plaintext)
        header = _header_for_export(header_fields, generation, deployment_id, authority_root)
        sealed = seal_bundle(
            plaintext=plaintext,
            passphrase=passphrase,
            master_salt=master_salt,
            enc_salt=enc_salt,
            header_fields=header,
            probe=probe,
        )
        bundle_doc = {
            "header": sealed["header"],
            "raw_ciphertext": sealed["raw_ciphertext"].hex(),
        }
        header_bytes = (json.dumps(sealed["header"], sort_keys=True) + "\n").encode("utf-8")
        bundle_bytes = (json.dumps(bundle_doc, sort_keys=True) + "\n").encode("utf-8")
        identity_bytes = (json.dumps(identity, sort_keys=True) + "\n").encode("utf-8")
        if pg is not None:
            export_tail_prepared_xacts(pg, managed_dbs or tuple((identity.get("databases") or {})))
        opened = open_bundle(
            envelope={"header": sealed["header"], "raw_ciphertext": sealed["raw_ciphertext"]},
            passphrase=passphrase,
            probe=probe,
        )
        _payload_identity(opened)
        _publish_export_members(
            out_dir,
            (
                (EXPORT_IDENTITY_MEMBER, identity_bytes),
                (EXPORT_HEADER_MEMBER, header_bytes),
                (EXPORT_BUNDLE_MEMBER, bundle_bytes),
            ),
            tx_id,
        )
        return {
            "ok": True,
            "bundle_kind": "drill",
            "source": source,
            "generation": generation,
            "final_snapshot_sha256": sealed["final_snapshot_sha256"],
            "source_storage_changed": 0,
            "out_dir": str(out_dir),
        }
    except Exception:
        # Only the private publisher may clean its own staging and links. Never
        # sweep files created by another writer or by an earlier successful run.
        raise


def _cli_passphrase(options):
    env_fd = os.environ.get("MEGA2_EXPORT_PASSPHRASE_FD")
    if options.get("passphrase_file") or options.get("passphrase_fd") is not None:
        return resolve_export_passphrase(options)["passphrase"]
    if env_fd not in (None, ""):
        return read_passphrase_fd(int(env_fd))
    return resolve_export_passphrase({})["passphrase"]


class PsqlPg:
    """Production PostgreSQL adapter over `psql`. Autocommit stays on."""

    def __init__(self, dsn, *, database=None, psql="psql"):
        self.dsn = str(dsn)
        self.database = database
        self.psql = psql
        self.autocommit = True

    def for_database(self, database):
        return PsqlPg(self.dsn, database=str(database), psql=self.psql)

    def _target(self):
        if not self.database:
            return self.dsn
        if "://" in self.dsn:
            head, _, tail = self.dsn.rpartition("/")
            query = ""
            if "?" in tail:
                _db, _, query = tail.partition("?")
                query = "?" + query
            return "%s/%s%s" % (head, self.database, query)
        return "%s dbname=%s" % (self.dsn, self.database)

    def _run(self, sql):
        proc = subprocess.run(
            [self.psql, "-X", "-v", "ON_ERROR_STOP=1", "-d", self._target(), "-t", "-A", "-c", sql],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            raise MigrateError(
                "EXTERNAL_PG_UNREACHABLE",
                "psql failed: %s" % (proc.stderr or proc.stdout or "").strip(),
            )
        return proc.stdout

    def query(self, sql, params=()):
        bound = bind_sql_params(sql, params)
        wrapped = "SELECT COALESCE(json_agg(row_to_json(q)), '[]'::json) FROM (%s) q" % bound.rstrip(";")
        payload = self._run(wrapped).strip() or "[]"
        rows = json.loads(payload)
        return list(rows or [])

    def execute(self, sql, params=()):
        self._run(bind_sql_params(sql, params))
        return 1

    def query_in_session(self, setup, sql, params=()):
        """Run setup statements and one query in a single psql session.

        Each `psql -c` call is a new server session, so session state such as a
        TEMP table only survives inside one invocation; psql prints the result
        of the last statement, the wrapped query.
        """
        statements = [str(item).rstrip().rstrip(";") for item in setup]
        bound = bind_sql_params(sql, params)
        statements.append(
            "SELECT COALESCE(json_agg(row_to_json(q)), '[]'::json) FROM (%s) q" % bound.rstrip(";")
        )
        payload = self._run(";\n".join(statements) + ";").strip().splitlines()
        rows = json.loads(payload[-1] if payload else "[]")
        return list(rows or [])


STORE_TREE_DIGEST_SCRIPT = (
    'set -eo pipefail; cd "$1"; '
    "find . -exec stat -c '%n|%F|%i|%s|%a|%y|%z' {} + | sort | sha256sum"
)
STORE_MEMBER_SCRIPT = 'if [ -e "$1" ]; then cat "$1"; else echo absent; fi'


class PausedStoreReader:
    """Read a paused container's volumes from a networkless, read-only sidecar.

    `docker exec` is refused while a container is paused, so the store is read
    through `--volumes-from <cid>:ro` with an image that is already local.
    """

    def __init__(self, docker, image):
        self.docker = docker
        self.image = image

    def run(self, cid, script, *args):
        rc, out, err = self.docker.run([
            "run", "--rm", "--pull", "never", "--network", "none", "--read-only", "--user", "0:0",
            "--volumes-from", "%s:ro" % cid, "--entrypoint", "sh", self.image, "-c", script, "sh", *args,
        ])
        if rc != 0:
            raise MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "a paused store is unreadable: %s" % err.strip())
        return out


class StoreTreeSentinel:
    """Zero-change evidence for one store: every inode, size and ctime under its data root.

    The export never writes the store, so there is nothing to put back; a
    changed tree is reported and is never "repaired" with invented bytes.
    """

    def __init__(self, reader, cid, path):
        self.reader = reader
        self.cid = cid
        self.path = path

    def digest(self):
        value = self.reader.run(self.cid() if callable(self.cid) else self.cid, STORE_TREE_DIGEST_SCRIPT, self.path)
        value = (value.split() or [""])[0]
        if not re.fullmatch(r"[0-9a-f]{64}", value):
            raise MigrateError("DRILL_STORAGE_SENTINEL_CHANGED", "%s returned no tree digest" % self.path)
        return value

    def restore(self, saved):
        if self.digest() != saved[0]:
            raise MigrateError("DRILL_STORAGE_RESTORE_FAILED", "%s changed during the quiesced export" % self.path)


class ManagedPgSentinel:
    """Zero-change evidence for PostgreSQL: the managed databases' tuple counters."""

    def __init__(self, pg, managed_dbs, *, clock=time.monotonic, sleep=time.sleep, settle_seconds=30):
        self.pg = pg
        self.managed_dbs = list(managed_dbs)
        self.clock = clock
        self.sleep = sleep
        self.settle_seconds = settle_seconds
        self.settled = False

    def _sample(self):
        return json.dumps(sample_frozen_counters(self.pg, self.managed_dbs), sort_keys=True, default=str)

    def digest(self):
        current = self._sample()
        deadline = self.clock() + self.settle_seconds
        # Idle backends report their last writes late, so the baseline waits
        # until two samples one statistics window apart agree.
        while not self.settled:
            self.sleep(STATS_WINDOW_SECONDS)
            again = self._sample()
            self.settled = again == current
            current = again
            if not self.settled and self.clock() >= deadline:
                raise MigrateError("DRILL_QUIESCE_FAILED", "a writer outside the project still changes PostgreSQL")
        return hashlib.sha256(current.encode("utf-8")).hexdigest()

    def restore(self, saved):
        if self.digest() != saved[0]:
            raise MigrateError("DRILL_STORAGE_RESTORE_FAILED", "PostgreSQL changed during the quiesced export")


class ProjectQuiesce:
    """Pause every running service of one project except PostgreSQL, and resume only those."""

    def __init__(self, docker, project):
        self.docker = docker
        self.project = str(project)
        self.paused = []
        self.cids = {}

    def _run(self, argv, code):
        rc, out, err = self.docker.run(argv)
        if rc != 0:
            raise MigrateError(code, "docker %s failed: %s" % (argv[0], (err or out or "").strip()))
        return out

    def discover(self):
        out = self._run([
            "ps", "--no-trunc", "--filter", "label=com.docker.compose.project=%s" % self.project,
            "--filter", "status=running", "--format", '{{.ID}}\t{{.Label "com.docker.compose.service"}}',
        ], "DRILL_QUIESCE_FAILED")
        found = {}
        for line in out.splitlines():
            cid, _tab, service = line.strip().partition("\t")
            if cid and service:
                found.setdefault(service, []).append(cid)
        for service in ("mega2", "redis", "rustfs"):
            if len(found.get(service) or ()) != 1:
                raise MigrateError(
                    "DRILL_QUIESCE_FAILED", "project %s needs exactly one running %s container" % (self.project, service),
                )
        self.cids = {service: cids[0] for service, cids in found.items()}
        stores = ("redis", "rustfs")
        writers = sorted(service for service in found if service not in stores and service != "postgres")
        return [cid for service in (*writers, *stores) for cid in found[service]]

    def quiesce(self):
        for cid in self.discover():
            # Recorded first: an interrupted `pause` may still have taken effect.
            self.paused.append(cid)
            self._run(["pause", cid], "DRILL_QUIESCE_FAILED")

    def _state(self, cid):
        return self._run(["inspect", "--format", "{{.State.Status}}", cid], "DRILL_RESUME_FAILED").strip()

    def resume(self):
        failed = []
        for cid in reversed(self.paused):
            try:
                if self._state(cid) == "paused":
                    self._run(["unpause", cid], "DRILL_RESUME_FAILED")
                if self._state(cid) != "running":
                    failed.append("%s is not running" % cid)
            except MigrateError as exc:
                failed.append(exc.message)
        self.paused = []
        if failed:
            raise MigrateError("DRILL_RESUME_FAILED", "resume the services by hand: %s" % "; ".join(failed))

    def store_image(self):
        return self._run(["inspect", "--format", "{{.Image}}", self.cids["redis"]], "DRILL_QUIESCE_FAILED").strip()


def storage_resident_generation(text, manifest):
    """The generation recorded inside the Mega2 data volume, not in the manifest.

    Every freeze, unfreeze and restore re-signs that file. A deployment that
    never ran one has no file, which is only conclusive at generation 0.
    """
    current = mf.current_generation(manifest)
    if text.strip() == "absent":
        if current == 0:
            return 0
        raise MigrateError(
            "DRILL_CROSS_GENERATION_MISMATCH",
            "the data volume carries no authority artifact, so generation %d is unproven" % current,
        )
    try:
        record = json.loads(text)
    except ValueError as exc:
        raise MigrateError("DRILL_CROSS_GENERATION_MISMATCH", "the data volume authority artifact is unusable") from exc
    for key in ("project", "deployment_id"):
        if not isinstance(record, dict) or record.get(key) != (manifest or {}).get(key):
            raise MigrateError("DRILL_CROSS_GENERATION_MISMATCH", "the data volume belongs to another %s" % key)
    return record.get("generation")


def _deployment_dsn(authority_root):
    configured = os.environ.get("MEGA_DATABASE__DB_URL")
    if configured:
        return configured
    env_path = Path(authority_root) / "mega2.env"
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        text = ""
    for line in text.splitlines():
        if line.startswith("MEGA_DATABASE__DB_URL="):
            return line.split("=", 1)[1].strip().strip("'\"")
    try:
        from deploy_local.py import config_loader
        state = config_loader.load_state(require_external_secrets=False)
        return (state.get("values") or {}).get("database.external_mega2_url")
    except Exception:
        return None


def managed_quiesce_databases(pg, database=None):
    """The business database plus `views` when this instance has it.

    One resolved set feeds the counters, the identity, the dumps and both
    prepared-transaction checks, so no managed database escapes any of them.
    """
    databases = [str(database or "mega2")]
    if pg is not None and "views" not in databases and pg.query(VIEWS_DATABASE_SQL, ("views",)):
        databases.append("views")
    return tuple(databases)


def _default_pg_dump(dsn, database=None):
    uri = urllib.parse.urlsplit(dsn)
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PGDATABASE": str(database or urllib.parse.unquote(uri.path.lstrip("/")) or "mega2"),
        "PGHOST": uri.hostname or "127.0.0.1",
        "PGPORT": str(uri.port or 5432),
        "PGUSER": urllib.parse.unquote(uri.username or "mega2"),
        "PGPASSWORD": urllib.parse.unquote(uri.password or ""),
        "PGPASSFILE": os.devnull,
        "PGCONNECT_TIMEOUT": "5",
    }
    with tempfile.TemporaryDirectory(prefix="dl114-dump-") as tmp:
        target = Path(tmp) / "mega2.dump"
        try:
            proc = subprocess.run(["pg_dump", "--format=custom", "--file", str(target)], env=env,
                                  capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise MigrateError("MIGRATE_DRIVERS_REQUIRED", "pg_dump is unavailable") from exc
        if proc.returncode != 0 or not target.is_file():
            raise MigrateError("DRILL_BACKUP_INVALID", "pg_dump failed without a snapshot")
        return target.read_bytes()


def _default_quiesce_drivers(authority_root, drivers, *, project=None):
    """Build production quiesce dependencies; injected drivers still win."""
    supplied = dict(drivers or {})
    manifest = Path(authority_root) / mf.MANIFEST_NAME
    if not manifest.is_file():
        raise MigrateError("CUTOVER_MANIFEST_REQUIRED", "quiesce export needs the deployment manifest")
    dsn = supplied.get("dsn") or _deployment_dsn(authority_root)
    if not dsn and supplied.get("pg") is None:
        raise MigrateError("MIGRATE_DRIVERS_REQUIRED", "quiesce export needs the deployment PostgreSQL DSN")
    database = urllib.parse.unquote(urllib.parse.urlsplit(dsn).path.lstrip("/")) if dsn and "://" in dsn else ""
    docker = supplied.get("quiesce_docker") or DockerListDriver()
    result = dict(supplied)
    result.setdefault("pg", PsqlPg(dsn) if dsn else None)
    if not result.get("managed_dbs"):
        result["managed_dbs"] = managed_quiesce_databases(result["pg"], database)
    lifecycle = ProjectQuiesce(docker, project or resolve_export_project(supplied))

    def reader():
        return PausedStoreReader(docker, lifecycle.store_image())

    class Store(StoreTreeSentinel):
        def __init__(self, service):
            super().__init__(None, lambda: lifecycle.cids[service], "/data")

        def digest(self):
            self.reader = reader()
            return super().digest()

    def generations():
        document = mf.load_manifest(manifest)
        marker = reader().run(lifecycle.cids["mega2"], STORE_MEMBER_SCRIPT, "/var/lib/mega2/" + br.AUTHORITY_ARTIFACT)
        return {"pg": mf.current_generation(document), "storage": storage_resident_generation(marker, document)}

    lifecycle.discover()
    initial = supplied.get("generation_reader") or generations
    result["generation_reader"] = initial
    if "pg_generation" not in supplied or "storage_generation" not in supplied:
        current = initial()
        result.setdefault("pg_generation", current["pg"])
        result.setdefault("storage_generation", current["storage"])
    result.setdefault("storage_probes", {
        "pg": ManagedPgSentinel(result["pg"], result["managed_dbs"]),
        "redis": Store("redis"),
        "rustfs": Store("rustfs"),
    })
    result["quiesce"] = supplied.get("quiesce") or lifecycle.quiesce
    result["resume"] = supplied.get("resume") or lifecycle.resume
    result["snapshot_fn"] = supplied.get("snapshot_fn") or (
        lambda: {name: _default_pg_dump(dsn, name) for name in result["managed_dbs"]}
    )
    return result


@contextmanager
def export_plaintext_guard():
    """Own every plaintext temporary of one export and wipe it on any exit.

    SIGTERM, SIGINT and SIGHUP unwind the stack as `128 + signum`, so paused
    services are resumed and private files removed before the process ends.
    """
    workdir = tempfile.mkdtemp(prefix="mega2-export-")
    previous_tempdir = tempfile.tempdir
    previous = {}

    def _stop(signum, _frame):
        for number in previous:
            signal.signal(number, signal.SIG_IGN)
        raise SystemExit(SIGTERM_EXIT_BASE + int(signum))

    try:
        tempfile.tempdir = workdir
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                previous[number] = signal.getsignal(number)
            for number in previous:
                signal.signal(number, _stop)
        yield workdir
    finally:
        tempfile.tempdir = previous_tempdir
        shutil.rmtree(workdir, ignore_errors=True)
        for number, handler in previous.items():
            signal.signal(number, handler if handler is not None else signal.SIG_DFL)
        if os.path.lexists(workdir):
            raise MigrateError("PLAINTEXT_RESIDUE", "plaintext staging survived cleanup")


def resolve_export_project(drivers=None):
    """Resolve once from driver, environment, then deployment state."""
    if (drivers or {}).get("project"):
        return str(drivers["project"])
    if os.environ.get("MEGA2_PROJECT"):
        return os.environ["MEGA2_PROJECT"]
    try:
        from deploy_local.py import config_loader
        state = config_loader.load_state(require_external_secrets=False)
        project = (state.get("values") or {}).get("deployment.project_name")
        if project:
            return str(project)
    except Exception:
        pass
    return "mega2"


def export_command(options, *, drivers=None, out=None, err=None):
    """Public drill export, with every plaintext temporary owned by this attempt."""
    try:
        with export_plaintext_guard():
            return _export_command(options, drivers=drivers, out=out, err=err)
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err or sys.stderr)
        return 2


def _export_command(options, *, drivers=None, out=None, err=None):
    """Public drill export. Drivers may be injected; `--from-backup` can run offline."""
    out = out or sys.stdout
    err = err or sys.stderr
    drivers = dict(drivers or {})
    try:
        if options.get("intent") != "drill":
            raise MigrateError("MIGRATE_CUTOVER_NOT_YET_ENABLED", "cutover export stays closed")
        source = drill_consistency_source(options)
        out_dir = options.get("output_dir") or drivers.get("out_dir")
        if not out_dir:
            raise MigrateError("EXPORT_OUTPUT_REQUIRED", "migrate export needs --output-dir")
        passphrase = drivers.get("passphrase") or _cli_passphrase(options)
        project = resolve_export_project(drivers)
        authority_root = drivers.get("authority_root") or os.environ.get("MEGA2_AUTHORITY_ROOT")
        if not authority_root:
            deploy_dir = os.environ.get("MEGA2_DEPLOY_DIR") or str(Path.home() / ".mega2")
            authority_root = str(Path(deploy_dir) / "secrets" / project)
        if source == "quiesce_briefly":
            drivers = _default_quiesce_drivers(authority_root, drivers, project=project)
        manifest_path = Path(authority_root) / "deployment-manifest.json"
        if manifest_path.is_file():
            migrate_export_authority(manifest_path, authority_root=authority_root, docker=drivers.get("docker"))
        result = run_drill_export(
            options=options,
            out_dir=out_dir,
            passphrase=passphrase,
            master_salt=drivers.get("master_salt") or os.urandom(16),
            enc_salt=drivers.get("enc_salt") or os.urandom(8),
            project=project,
            pg=drivers.get("pg"),
            managed_dbs=drivers.get("managed_dbs") or (),
            probe=drivers.get("probe"),
            header_fields=drivers.get("header_fields"),
            storage_probes=drivers.get("storage_probes"),
            pg_generation=drivers.get("pg_generation"),
            storage_generation=drivers.get("storage_generation"),
            tx_id=drivers.get("tx_id") or "drill-cli",
            authority_root=authority_root,
            snapshot_fn=drivers.get("snapshot_fn"),
            generation_reader=drivers.get("generation_reader"),
            quiesce=drivers.get("quiesce"),
            resume=drivers.get("resume"),
            docker=drivers.get("docker"),
        )
        result["source"] = source
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    except (EOFError, OSError, ValueError, tarfile.TarError) as exc:
        print(json.dumps(MigrateError("DRILL_BACKUP_INVALID", "the backup archive could not be exported").as_dict()), file=err)
        return 2
    print(json.dumps(result, sort_keys=True), file=out)
    return 0



def _hold_unfreeze_project_lock(manifest_path, authority_root, docker, project):
    """Serialize unfreeze with authorize-cutover on the issuing project lock.

    Candidate `$HOME` roots are not created here: existing unfreeze callers do
    not isolate `HOME`, and the shared lock that matters is the authority root
    that `authorize_cutover` also holds.
    """
    document = mf.load_manifest(manifest_path) or {}
    resolved_project = document.get("project") or project or "mega2"
    # Lock only the authority root. Unfreeze callers inject docker adapters
    # whose `run` signature is not the manifest inspect adapter, and creating
    # candidate `$HOME` roots would write outside the test sandbox.
    roots = [Path(str(authority_root))]
    held = []
    try:
        for root in roots:
            held.append(upd.acquire_dual_lock(resolved_project, authority_root=root))
    except upd.LockError as exc:
        for handle in reversed(held):
            upd.release_dual_lock(handle)
        raise MigrateError(exc.code, exc.message) from exc
    except BaseException:
        for handle in reversed(held):
            upd.release_dual_lock(handle)
        raise
    return held



def grant_timestamp(offset_seconds=0, *, now=None):
    """A UTC `YYYY-MM-DDTHH:MM:SSZ` timestamp."""
    current = now or datetime.datetime.now(datetime.timezone.utc)
    stamp = current + datetime.timedelta(seconds=int(offset_seconds))
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_grant_timestamp(value, label):
    text = str(value or "")
    try:
        parsed = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError as exc:
        raise MigrateError("GRANT_TIMESTAMP_INVALID", "%s is not a UTC timestamp" % label) from exc
    return parsed


def grant_authority(manifest_path, authority_root=None, *, docker=None, project=None):
    """AC1: read-only `inspect_local_write_authority(..., migrate_authorize_cutover)`."""
    root = Path(str(authority_root or Path(str(manifest_path)).parent))
    canonical = root / mf.MANIFEST_NAME
    given = Path(str(manifest_path))
    if given.expanduser().absolute() != canonical.expanduser().absolute():
        raise MigrateError("AUTHORITY_CONFLICT", "authorize-cutover requires the canonical manifest path")
    before = export_destination_state(root) if root.is_dir() else {}
    try:
        foreign = mf.foreign_active_grant(project or "", root, docker=docker)
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    if foreign is not None:
        raise MigrateError(
            "AUTHORITY_CONFLICT",
            "active_grant in %s locks migrate_authorize_cutover for project %s" % (foreign["authority_root"], project),
        )
    info = mf.inspect_local_write_authority(
        canonical,
        MIGRATE_AUTHORIZE_CUTOVER_OP,
        read_only=True,
        authority_root=root,
        project=project,
        docker=docker,
    )
    after = export_destination_state(root) if root.is_dir() else {}
    if after != before:
        raise MigrateError("AUTHORITY_INSPECTION_WROTE", "authority inspection wrote the authority root")
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(
            error.get("code") or "WRITE_AUTHORITY_REFUSED",
            error.get("message") or "write authority refused migrate_authorize_cutover",
        )
    if docker is None:
        raise MigrateError("DUAL_ANCHOR_REQUIRED", "authorize-cutover requires the daemon anchor checks")
    document = info.get("manifest") or mf.load_manifest(canonical)
    try:
        mf.verify_anchors(docker, document["project"], document["deployment_id"], str(document.get("authority_root") or root))
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    # Legacy records carry no authority_root; they are anchored at the inspected root.
    anchor_root = str(document.get("authority_root") or root)
    if Path(anchor_root).expanduser().absolute() != root.expanduser().absolute():
        raise MigrateError("AUTHORITY_CONFLICT", "daemon anchors name a different authority root")
    return info


def validate_grant_bundle_kind(bundle):
    """AC2: `authorize-cutover` refuses a `drill` bundle."""
    kind = str((bundle or {}).get("bundle_kind") or "")
    if kind == DRILL_BUNDLE_KIND:
        raise MigrateError("GRANT_BUNDLE_KIND", "authorize-cutover refuses a drill bundle")
    if kind != CUTOVER_BUNDLE_KIND:
        raise MigrateError("GRANT_BUNDLE_KIND", "authorize-cutover needs a cutover bundle")
    return kind


GRANT_RECEIPT_NAME = "cutover-grant-receipt.json"


GRANT_FIELDS = (
    "source_deployment_id",
    "source_generation",
    "grant_tx_id",
    "target_id",
    "target_challenge",
    "revoke_commit",
    "freeze_seq",
    "final_snapshot_sha256",
    "issued_at_utc",
    "expires_at_utc",
)


GRANT_IDENTITY_FIELDS = GRANT_FIELDS[:8]


GRANT_TTL_SECONDS = 3600


GRANT_SIGNING_DOMAIN = b"mega2-cutover-grant-v1\x00"


GRANT_RECEIPT_MODE = 0o600


GRANT_RECEIPT_LIMIT = 1024 * 1024


CUTOVER_BUNDLE_KIND = "cutover"


DRILL_BUNDLE_KIND = "drill"


MIGRATE_AUTHORIZE_CUTOVER_OP = "migrate_authorize_cutover"


MUTATED_OUT_STATE = "migrated-out"


COLD_LAYER_NAMES = ("pg", "redis", "rustfs", "mounts")


def grant_timestamp(offset_seconds=0, *, now=None):
    """A UTC `YYYY-MM-DDTHH:MM:SSZ` timestamp."""
    current = now or datetime.datetime.now(datetime.timezone.utc)
    stamp = current + datetime.timedelta(seconds=int(offset_seconds))
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_grant_timestamp(value, label):
    text = str(value or "")
    try:
        parsed = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    except ValueError as exc:
        raise MigrateError("GRANT_TIMESTAMP_INVALID", "%s is not a UTC timestamp" % label) from exc
    return parsed


def grant_authority(manifest_path, authority_root=None, *, docker=None, project=None):
    """AC1: read-only `inspect_local_write_authority(..., migrate_authorize_cutover)`."""
    root = Path(str(authority_root or Path(str(manifest_path)).parent))
    canonical = root / mf.MANIFEST_NAME
    given = Path(str(manifest_path))
    if given.expanduser().absolute() != canonical.expanduser().absolute():
        raise MigrateError("AUTHORITY_CONFLICT", "authorize-cutover requires the canonical manifest path")
    before = export_destination_state(root) if root.is_dir() else {}
    try:
        foreign = mf.foreign_active_grant(project or "", root, docker=docker)
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    if foreign is not None:
        raise MigrateError(
            "AUTHORITY_CONFLICT",
            "active_grant in %s locks migrate_authorize_cutover for project %s" % (foreign["authority_root"], project),
        )
    info = mf.inspect_local_write_authority(
        canonical,
        MIGRATE_AUTHORIZE_CUTOVER_OP,
        read_only=True,
        authority_root=root,
        project=project,
        docker=docker,
    )
    after = export_destination_state(root) if root.is_dir() else {}
    if after != before:
        raise MigrateError("AUTHORITY_INSPECTION_WROTE", "authority inspection wrote the authority root")
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(
            error.get("code") or "WRITE_AUTHORITY_REFUSED",
            error.get("message") or "write authority refused migrate_authorize_cutover",
        )
    if docker is None:
        raise MigrateError("DUAL_ANCHOR_REQUIRED", "authorize-cutover requires the daemon anchor checks")
    document = info.get("manifest") or mf.load_manifest(canonical)
    try:
        mf.verify_anchors(docker, document["project"], document["deployment_id"], str(document.get("authority_root") or root))
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    # Legacy records carry no authority_root; they are anchored at the inspected root.
    anchor_root = str(document.get("authority_root") or root)
    if Path(anchor_root).expanduser().absolute() != root.expanduser().absolute():
        raise MigrateError("AUTHORITY_CONFLICT", "daemon anchors name a different authority root")
    return info


def validate_grant_bundle_kind(bundle):
    """AC2: `authorize-cutover` refuses a `drill` bundle."""
    kind = str((bundle or {}).get("bundle_kind") or "")
    if kind == DRILL_BUNDLE_KIND:
        raise MigrateError("GRANT_BUNDLE_KIND", "authorize-cutover refuses a drill bundle")
    if kind != CUTOVER_BUNDLE_KIND:
        raise MigrateError("GRANT_BUNDLE_KIND", "authorize-cutover needs a cutover bundle")
    return kind


def grant_payload_fields(fields=None, *, ttl_seconds=GRANT_TTL_SECONDS, **overrides):
    """The complete 10-field grant payload, `expires_at_utc` included."""
    raw = dict(fields or {})
    raw.update(overrides)
    missing = [key for key in GRANT_IDENTITY_FIELDS if raw.get(key) in (None, "")]
    if missing:
        raise MigrateError("GRANT_PAYLOAD_INVALID", "grant payload lacks %s" % ",".join(missing))
    issued = raw.get("issued_at_utc") or grant_timestamp(0)
    expires = raw.get("expires_at_utc") or grant_timestamp(ttl_seconds)
    payload = {
        "source_deployment_id": str(raw["source_deployment_id"]),
        "source_generation": int(raw["source_generation"]),
        "grant_tx_id": str(raw["grant_tx_id"]),
        "target_id": str(raw["target_id"]),
        "target_challenge": str(raw["target_challenge"]),
        "revoke_commit": str(raw["revoke_commit"]),
        "freeze_seq": int(raw["freeze_seq"]),
        "final_snapshot_sha256": str(raw["final_snapshot_sha256"]),
        "issued_at_utc": str(issued),
        "expires_at_utc": str(expires),
    }
    return {key: payload[key] for key in GRANT_FIELDS}


def grant_canonical_bytes(payload):
    selected = {key: payload.get(key) for key in GRANT_FIELDS}
    return json.dumps(selected, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def grant_signing_bytes(payload):
    return GRANT_SIGNING_DOMAIN + grant_canonical_bytes(payload)


def grant_receipt_path(authority_root):
    return Path(str(authority_root)) / GRANT_RECEIPT_NAME


def grant_receipt_sha256(payload):
    return hashlib.sha256(grant_canonical_bytes(payload)).hexdigest()


def grant_identity_conflict(existing, payload):
    for key in GRANT_IDENTITY_FIELDS:
        if str((existing or {}).get(key)) != str(payload.get(key)):
            return key
    return None


def grant_field_conflict(existing, payload):
    for key in GRANT_FIELDS:
        if str((existing or {}).get(key)) != str(payload.get(key)):
            return key
    return None


def grant_receipt_pending_path(authority_root):
    return grant_receipt_path(authority_root).with_name(GRANT_RECEIPT_NAME + ".pending")


def read_grant_receipt(authority_root):
    path = grant_receipt_path(authority_root)
    if grant_receipt_pending_path(authority_root).exists():
        raise MigrateError("GRANT_RECEIPT_PENDING", "grant receipt publication has not been proven durable")
    try:
        info = os.lstat(str(path))
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MigrateError("GRANT_RECEIPT_INVALID", "the grant receipt must be a regular file")
    if stat.S_IMODE(info.st_mode) != GRANT_RECEIPT_MODE:
        raise MigrateError("GRANT_RECEIPT_INVALID", "the grant receipt mode is not 0600")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or stat.S_IMODE(opened.st_mode) != GRANT_RECEIPT_MODE:
            raise MigrateError("GRANT_RECEIPT_INVALID", "the grant receipt changed before it was read")
        chunks = []
        total = 0
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            total += len(block)
            if total >= GRANT_RECEIPT_LIMIT:
                raise MigrateError("GRANT_RECEIPT_INVALID", "the grant receipt exceeds the size bound")
            chunks.append(block)
    finally:
        os.close(fd)
    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError("GRANT_RECEIPT_INVALID", "the grant receipt is not valid JSON") from exc


def _assert_grant_not_expired(payload, *, now=None):
    expires = _parse_grant_timestamp(payload.get("expires_at_utc"), "expires_at_utc")
    issued = _parse_grant_timestamp(payload.get("issued_at_utc"), "issued_at_utc")
    if expires <= issued:
        raise MigrateError("GRANT_TIMESTAMP_INVALID", "expires_at_utc must be after issued_at_utc")
    current = now or datetime.datetime.now(datetime.timezone.utc)
    if current >= expires:
        raise MigrateError("GRANT_EXPIRED", "the grant receipt has expired and is not renewed")


def bind_grant_to_manifest(document, payload, bundle):
    """Refuse a payload or bundle that does not match the frozen manifest."""
    if str(document.get("deployment_id")) != str(payload.get("source_deployment_id")):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "source_deployment_id does not match the manifest")
    if int(document.get("generation") or 0) != int(payload.get("source_generation")):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "source_generation does not match the manifest")
    manifest_freeze = document.get("freeze_seq")
    if manifest_freeze is None and isinstance(document.get("freeze_intent"), dict):
        manifest_freeze = document["freeze_intent"].get("freeze_seq")
    if manifest_freeze is None or int(manifest_freeze) != int(payload.get("freeze_seq")):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "freeze_seq does not match the manifest")
    bundle_digest = str((bundle or {}).get("final_snapshot_sha256") or "")
    if len(bundle_digest) != 64 or bundle_digest != str(payload.get("final_snapshot_sha256")):
        raise MigrateError("GRANT_SNAPSHOT_MISMATCH", "bundle final_snapshot_sha256 does not match the grant")
    return True


def assert_bundle_from_this_freeze(authority_root, document, bundle):
    """An operator's archive must be the one this very freeze sealed.

    `bundle["source"]` is the authenticated-by-digest archive header. It is
    compared with the locked manifest, the local grant key and the digest the
    export recorded in the freeze state, so an archive of an earlier freeze or
    of another deployment never reaches `active_grant`.
    """
    header = (bundle or {}).get("source")
    if header is None:
        return None
    freeze_seq = document.get("freeze_seq")
    if freeze_seq is None:
        freeze_seq = (document.get("freeze_intent") or {}).get("freeze_seq")
    view = grant_public_view(authority_root)
    expected = {
        "project": document.get("project"),
        "source_deployment_id": document.get("deployment_id"),
        "source_generation": mf.current_generation(document),
        "freeze_seq": freeze_seq,
        "source_grant_key_sha256": view["source_grant_key_sha256"],
        "source_grant_pubkey_pem": view["source_grant_pubkey_pem"],
    }
    wrong = sorted(name for name, value in expected.items() if header.get(name) is None or header[name] != value)
    if wrong:
        raise MigrateError("GRANT_SOURCE_MISMATCH", "the bundle header names another source: %s" % ",".join(wrong))
    exported = read_pre_freeze_state(authority_root).get("exported_bundle") or {}
    if exported.get("final_snapshot_sha256") != bundle.get("final_snapshot_sha256"):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "the bundle is not the one this freeze exported")
    return expected


def recheck_cold_freeze(authority_root, document, *, cold_proof=None):
    """Revalidate every cold layer recorded by the completed freeze."""
    root = Path(str(authority_root))
    path = freeze_state_path(root)
    if path.is_symlink() or not path.is_file():
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "authorize-cutover needs pre_freeze_state.json")
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "pre_freeze_state.json must be mode 0600")
    try:
        state = validate_pre_freeze_state(json.loads(path.read_text(encoding="utf-8")))
    except MigrateError as exc:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "pre_freeze_state.json is not usable") from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "pre_freeze_state.json is not usable") from exc
    if state.get("project") != document.get("project"):
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "pre_freeze_state project does not match")
    manifest_freeze = document.get("freeze_seq")
    intent = document.get("freeze_intent") if isinstance(document.get("freeze_intent"), dict) else {}
    if manifest_freeze is None:
        manifest_freeze = intent.get("freeze_seq")
    if int(state.get("freeze_seq") or -1) != int(manifest_freeze or -2):
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "pre_freeze_state freeze_seq does not match")
    if intent.get("tx_id") and str(state.get("tx_id")) != str(intent.get("tx_id")):
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "pre_freeze_state tx_id does not match")
    stage2 = state.get("stage2") or {}
    if stage2.get("complete") is not True:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "freeze stage 2 is not complete")
    if not isinstance(state.get("external_pg_lock_state"), dict):
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "cold PostgreSQL lock proof is missing")
    if "mount_groups" not in state:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "cold mount proof is missing")
    fence_path = root / STORAGE_FENCE_VERIFIED_NAME
    if fence_path.is_symlink() or not fence_path.is_file():
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "storage-fence-verified.json is missing")
    if stat.S_IMODE(fence_path.stat().st_mode) != 0o600:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "storage-fence-verified.json must be mode 0600")
    try:
        fence = json.loads(fence_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "storage fence proof is not usable") from exc
    if fence.get("schema") != STORAGE_FENCE_SCHEMA:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "storage fence schema is unexpected")
    if fence.get("storage_fence_verified") is not True or fence.get("frozen") is not True:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "storage fence is not a frozen proof")
    if str(fence.get("tx_id")) != str(state.get("tx_id")):
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "storage fence tx_id does not match the freeze")
    if cold_proof is None:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "fresh per-layer cold proof is required")
    proved = cold_proof(state, document)
    if not isinstance(proved, dict) or proved.get("proven") is not True:
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "cold persistence recheck failed")
    if int(proved.get("freeze_seq") or -1) != int(manifest_freeze):
        raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "cold recheck freeze_seq does not match")
    for layer in COLD_LAYER_NAMES:
        if proved.get(layer) is not True:
            raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "cold layer %s was not reproven" % layer)
    return state


def _restore_manifest_bytes(manifest_path, previous):
    """Recover from a complete preimage by replace, never by truncating the live file."""
    path = Path(str(manifest_path))
    staged = path.with_name(".%s.recovery-%s.tmp" % (path.name, secrets.token_hex(6)))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(staged), flags, 0o600)
    try:
        view = memoryview(previous)
        offset = 0
        while offset < len(view):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise MigrateError("GRANT_COMMIT_UNPROVEN", "manifest recovery write was short")
            offset += written
        mf._full_fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(staged), str(path))
    os.chmod(str(path), 0o600)
    mf.fsync_dir(path.parent)
    for marker in (mf.pending_sync_path(path), mf.postdeploy_sync_marker(path)):
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
    mf.fsync_dir(path.parent)


def commit_active_grant(manifest_path, payload, *, dir_sync=None):
    """Commit `active_grant` and `migrated-out` before any receipt is signed."""
    path = Path(str(manifest_path))
    previous = path.read_bytes()
    document = mf.load_manifest(path)
    staged = copy.deepcopy(document or {})
    staged["challenge_state"] = MUTATED_OUT_STATE
    grant_record = {key: payload[key] for key in GRANT_FIELDS}
    grant_record["receipt_sha256"] = grant_receipt_sha256(payload)
    grant_record["bundle_kind"] = CUTOVER_BUNDLE_KIND
    previous_grant = document.get("active_grant")
    if previous_grant and str(document.get("challenge_state") or "") != MUTATED_OUT_STATE:
        raise MigrateError("GRANT_STATE_CONFLICT", "active_grant exists outside migrated-out")
    if previous_grant:
        conflict = grant_field_conflict(previous_grant, payload)
        if conflict:
            raise MigrateError("GRANT_CONFLICT", "active_grant already records a different %s" % conflict)
        return {"document": document, "active_grant": previous_grant, "challenge_state": document.get("challenge_state")}
    staged["active_grant"] = grant_record
    try:
        committed = mf.sync_manifest_durable(path, staged, dir_sync=dir_sync)
    except Exception:
        if path.is_file() and path.read_bytes() != previous:
            _restore_manifest_bytes(path, previous)
        else:
            marker = mf.pending_sync_path(path)
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
        raise
    on_disk = mf.load_manifest(path)
    if on_disk.get("challenge_state") != MUTATED_OUT_STATE or not on_disk.get("active_grant"):
        _restore_manifest_bytes(path, previous)
        raise MigrateError("GRANT_COMMIT_UNPROVEN", "active_grant was not durable")
    return {"document": committed, "active_grant": on_disk["active_grant"], "challenge_state": MUTATED_OUT_STATE}


def _restore_grant_receipt_pending(authority_root):
    pending = grant_receipt_pending_path(authority_root)
    pending.write_bytes(b"pending\n")
    os.chmod(pending, 0o600)


def _clear_grant_receipt_temps(authority_root):
    root = Path(str(authority_root))
    if not root.is_dir():
        return
    for tmp in root.glob(".grant-receipt.*.tmp"):
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def write_grant_receipt(authority_root, receipt, *, mode=GRANT_RECEIPT_MODE, dir_sync=None):
    """Publish with a pending marker until both file and parent are proven durable."""
    path = grant_receipt_path(authority_root)
    pending = grant_receipt_pending_path(authority_root)
    body = (json.dumps(receipt, indent=2, sort_keys=True) + "\n").encode("utf-8")
    if len(body) >= GRANT_RECEIPT_LIMIT:
        raise MigrateError("GRANT_RECEIPT_INVALID", "the grant receipt exceeds the size bound")
    pending.write_bytes(b"pending\n")
    os.chmod(pending, 0o600)
    staged = path.parent / (".grant-receipt.%d.tmp" % os.getpid())
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    published = False
    try:
        fd = os.open(str(staged), flags, mode)
        try:
            os.fchmod(fd, mode)
            offset = 0
            view = memoryview(body)
            while offset < len(view):
                written = os.write(fd, view[offset:])
                if written <= 0:
                    raise MigrateError("GRANT_RECEIPT_INVALID", "short write for the grant receipt")
                offset += written
            mf._full_fsync(fd)
        finally:
            os.close(fd)
        os.replace(str(staged), str(path))
        published = True
        os.chmod(str(path), mode)
        sync = dir_sync or mf.fsync_dir
        sync(path.parent)
        pending.unlink()
        try:
            sync(path.parent)
        except Exception:
            _restore_grant_receipt_pending(authority_root)
            raise
        return path
    except Exception:
        if not published:
            try:
                pending.unlink()
            except FileNotFoundError:
                pass
        raise
    finally:
        if staged.exists():
            try:
                staged.unlink()
            except FileNotFoundError:
                pass


def reprove_grant_receipt(authority_root, *, dir_sync=None):
    path = grant_receipt_path(authority_root)
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        mf._full_fsync(fd)
    finally:
        os.close(fd)
    sync = dir_sync or mf.fsync_dir
    sync(path.parent)
    try:
        grant_receipt_pending_path(authority_root).unlink()
    except FileNotFoundError:
        pass
    try:
        sync(path.parent)
    except Exception:
        _restore_grant_receipt_pending(authority_root)
        raise


def reconcile_grant_receipt_publication(authority_root, *, dir_sync=None):
    """Under the project lock, recover an interrupted receipt publication."""
    root = Path(str(authority_root))
    pending = grant_receipt_pending_path(root)
    receipt = grant_receipt_path(root)
    sync = dir_sync or mf.fsync_dir
    if pending.exists():
        receipt_present = False
        try:
            info = os.lstat(str(receipt))
            receipt_present = stat.S_ISREG(info.st_mode)
        except OSError:
            receipt_present = False
        if receipt_present:
            reprove_grant_receipt(root, dir_sync=dir_sync)
        else:
            try:
                pending.unlink()
            except FileNotFoundError:
                pass
            _clear_grant_receipt_temps(root)
            sync(root)
            return None
    else:
        _clear_grant_receipt_temps(root)
    return read_grant_receipt(root)


def sign_grant_payload(authority_root, payload, *, sign_fn=None):
    key_document = load_grant_key(authority_root)
    signer = sign_fn or ed25519.sign
    signature = signer(key_document["seed"], grant_signing_bytes(payload))
    return {
        "signature_hex": bytes(signature).hex(),
        "source_grant_key_sha256": key_document["source_grant_key_sha256"],
        "source_grant_pubkey_pem": key_document["public_key_pem"],
        "seed": key_document["seed"],
    }


def verify_grant_receipt(receipt, *, authority_root=None):
    """Verify the receipt against the locally pinned grant key when one is named."""
    signature = bytes.fromhex(str((receipt or {}).get("signature_hex") or ""))
    if authority_root is not None:
        key_document = load_grant_key(authority_root)
        if str(receipt.get("source_grant_key_sha256")) != str(key_document["source_grant_key_sha256"]):
            raise MigrateError("GRANT_RECEIPT_FINGERPRINT", "the receipt is not signed by the local grant key")
        public_key = ed25519.decode_public_key_pem(key_document["public_key_pem"])
    else:
        pem = str((receipt or {}).get("source_grant_pubkey_pem") or "")
        if not pem:
            raise MigrateError("GRANT_RECEIPT_INVALID", "the receipt carries no source_grant_pubkey_pem")
        public_key = ed25519.decode_public_key_pem(pem)
        if ed25519.public_key_fingerprint(public_key) != str(receipt.get("source_grant_key_sha256")):
            raise MigrateError("GRANT_RECEIPT_FINGERPRINT", "the receipt public key fingerprint does not match")
    if not ed25519.verify(public_key, grant_signing_bytes(receipt), signature):
        raise MigrateError("GRANT_RECEIPT_SIGNATURE", "the grant receipt signature is invalid")
    return True


def _receipt_from_payload(payload, signed):
    receipt = {key: payload[key] for key in GRANT_FIELDS}
    receipt.update({
        "signature_hex": signed["signature_hex"],
        "receipt_sha256": grant_receipt_sha256(payload),
        "source_grant_key_sha256": signed["source_grant_key_sha256"],
        "source_grant_pubkey_pem": signed["source_grant_pubkey_pem"],
        "bundle_kind": CUTOVER_BUNDLE_KIND,
    })
    return receipt


def _refuse_recorded_grant_conflict(recorded, existing, payload_fields):
    """Compare the supplied revoke_commit before cold proof, key access or expiry."""
    supplied = (payload_fields or {}).get("revoke_commit")
    if supplied in (None, ""):
        return
    if isinstance(recorded, dict) and str(recorded.get("revoke_commit")) != str(supplied):
        raise MigrateError("GRANT_CONFLICT", "active_grant already records a different revoke_commit")
    if isinstance(existing, dict) and str(existing.get("revoke_commit")) != str(supplied):
        raise MigrateError("GRANT_CONFLICT", "an existing grant receipt carries a different revoke_commit")


def authorize_cutover(
    *,
    manifest_path,
    authority_root,
    tx_id,
    payload_fields,
    bundle,
    sign_fn=None,
    dir_sync=None,
    docker=None,
    cold_proof=None,
    now=None,
    lock_env=None,
    mapping_capture=None,
    source_paths=None,
):
    """Issue one grant receipt after a durable `active_grant` commit."""
    root = Path(str(authority_root))
    project = "mega2"
    document = mf.load_manifest(manifest_path)
    if document:
        project = document.get("project") or project
    # The read-only daemon check precedes every lock, directory and receipt write.
    authority = grant_authority(manifest_path, root, docker=docker, project=project)
    locks = upd.lock_all_state_roots(project, env=lock_env, extra_roots=[root])
    try:
        authority = grant_authority(manifest_path, root, docker=docker, project=project)
        document = mf.load_manifest(manifest_path)
        recorded = document.get("active_grant") if document else None
        if recorded and str(document.get("challenge_state") or "") != MUTATED_OUT_STATE:
            raise MigrateError("GRANT_STATE_CONFLICT", "active_grant exists outside migrated-out")
        _refuse_recorded_grant_conflict(recorded, None, payload_fields)
        existing = reconcile_grant_receipt_publication(root, dir_sync=dir_sync)
        _refuse_recorded_grant_conflict(recorded, existing, payload_fields)
        validate_grant_bundle_kind(bundle)
        raw_fields = dict(payload_fields or {})
        if existing is not None and not raw_fields.get("issued_at_utc"):
            raw_fields["issued_at_utc"] = existing.get("issued_at_utc")
            raw_fields["expires_at_utc"] = existing.get("expires_at_utc")
        elif isinstance(recorded, dict) and not raw_fields.get("issued_at_utc"):
            raw_fields["issued_at_utc"] = recorded.get("issued_at_utc")
            raw_fields["expires_at_utc"] = recorded.get("expires_at_utc")
        payload = grant_payload_fields(raw_fields)
        bind_grant_to_manifest(document, payload, bundle)
        assert_bundle_from_this_freeze(root, document, bundle)
        recheck_cold_freeze(root, document, cold_proof=cold_proof)
        require_pre_authorization_proofs(root, document)
        require_source_mapping_proofs(root, capture=mapping_capture, source_paths=source_paths)
        load_grant_key(root)
        if existing is not None:
            conflict = grant_field_conflict(existing, payload)
            if conflict:
                raise MigrateError("GRANT_CONFLICT", "an existing grant receipt carries a different %s" % conflict)
        _assert_grant_not_expired(payload, now=now)

        if existing is not None:
            verify_grant_receipt(existing, authority_root=root)
            conflict = grant_field_conflict(existing, payload)
            if conflict:
                raise MigrateError("GRANT_CONFLICT", "an existing grant receipt carries a different %s" % conflict)
            if recorded:
                recorded_conflict = grant_field_conflict(recorded, existing)
                if recorded_conflict:
                    raise MigrateError(
                        "GRANT_CONFLICT",
                        "active_grant records a different %s than the receipt" % recorded_conflict,
                    )
            else:
                commit_active_grant(manifest_path, {key: existing[key] for key in GRANT_FIELDS}, dir_sync=dir_sync)
            reprove_grant_receipt(root, dir_sync=dir_sync)
            return {
                "ok": True,
                "tx_id": tx_id,
                "idempotent": True,
                "receipt": existing,
                "authority": {"op": authority["op"], "state": authority["state"], "allowed": True},
            }

        if recorded:
            conflict = grant_identity_conflict(recorded, payload)
            if conflict:
                raise MigrateError("GRANT_CONFLICT", "active_grant already records a different %s" % conflict)
            payload = grant_payload_fields({key: recorded[key] for key in GRANT_FIELDS})
            _assert_grant_not_expired(payload, now=now)

        if not recorded:
            commit_active_grant(manifest_path, payload, dir_sync=dir_sync)
        signed = sign_grant_payload(root, payload, sign_fn=sign_fn)
        receipt = _receipt_from_payload(payload, signed)
        path = write_grant_receipt(root, receipt, dir_sync=dir_sync)
        reprove_grant_receipt(root, dir_sync=dir_sync)
        return {
            "ok": True,
            "tx_id": tx_id,
            "idempotent": False,
            "receipt": receipt,
            "receipt_path": str(path),
            "receipt_sha256": receipt["receipt_sha256"],
            "active_grant": mf.load_manifest(manifest_path)["active_grant"],
            "authority": {"op": authority["op"], "state": authority["state"], "allowed": True},
        }
    finally:
        upd.release_all_state_roots(locks)



def _fstab_identity(path, *, lstat=os.lstat):
    info = lstat(str(path))
    digest = hashlib.sha256(Path(str(path)).read_bytes()).hexdigest()
    return {"dev": info.st_dev, "ino": info.st_ino, "digest": digest}


def _assert_fstab_unchanged(path, expected, *, lstat=os.lstat):
    if expected is None:
        return
    if not Path(str(path)).exists():
        raise MigrateError("FSTAB_ENTRY_CONFLICT", "%s disappeared before the fstab commit" % path)
    current = _fstab_identity(path, lstat=lstat)
    if current != expected:
        raise MigrateError("FSTAB_ENTRY_CONFLICT", "%s was replaced before the fstab commit" % path)


SHOW_GRANT_PUBKEY_DRY_RUN = "SHOW_GRANT_PUBKEY_DRY_RUN"


PRE_AUTH_PROOFS = ("stage2", "stage3", "d_unit", "external_t0_t1", "pg_controldata", "tree_digest")


def resolve_grant_authority_root(project="mega2", *, env=None):
    environ = os.environ if env is None else env
    deploy = environ.get("MEGA2_DEPLOY_DIR")
    if deploy:
        return Path(deploy) / "secrets" / str(project)
    home = Path(str(environ.get("HOME") or "~")).expanduser()
    return home / ".mega2" / "secrets" / str(project)


def _write_all(fd, body, write_fn):
    offset = 0
    view = memoryview(body)
    while offset < len(view):
        written = write_fn(fd, view[offset:])
        if not written:
            raise MigrateError("GRANT_KEY_WRITE_SHORT", "the grant key write made no progress")
        offset += int(written)
    if offset != len(body):
        raise MigrateError("GRANT_KEY_WRITE_SHORT", "the grant key write was short")


def reprove_grant_key_durability(authority_root, *, fsync_dir=mf.fsync_dir):
    path = grant_key_path(authority_root)
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        mf._full_fsync(fd)
    finally:
        os.close(fd)
    fsync_dir(Path(authority_root))


def show_grant_pubkey(
    *,
    authority_root,
    project="mega2",
    dry_run=False,
    env=None,
    home=None,
    link_fn=os.link,
    unlink_fn=os.unlink,
    open_fn=os.open,
    write_fn=os.write,
    fsync_fn=os.fsync,
    fsync_dir=mf.fsync_dir,
    extra_roots=(),
):
    """Dry-run writes nothing. Creation and non-dry retry are durability checked."""
    root = Path(str(authority_root))
    key_path = grant_key_path(root)
    if dry_run:
        if key_path.is_file():
            view = grant_public_view(root)
            return {"dry_run": True, "created": False, "key_path": str(key_path), "read_only": True,
                    "mode": stat.S_IMODE(key_path.stat().st_mode), **view}
        return {
            "dry_run": True, "created": False, "key_path": str(key_path), "read_only": True,
            "code": SHOW_GRANT_PUBKEY_DRY_RUN,
            "source_grant_pubkey_pem": None, "source_grant_key_sha256": None,
        }
    locks = upd.lock_all_state_roots(project, env=env, home=home, extra_roots=list(extra_roots) + [root])
    tmp_path = None
    fd = None
    owned = False
    try:
        if key_path.is_file():
            reprove_grant_key_durability(root, fsync_dir=fsync_dir)
            view = grant_public_view(root)
            return {"dry_run": False, "created": False, "key_path": str(key_path), "read_only": True, **view}
        root.mkdir(parents=True, exist_ok=True)
        os.chmod(str(root), AUTHORITY_DIR_MODE)
        seed = ed25519.generate_seed()
        body = encode_grant_private_key(seed)
        tmp_path = root / (".%s.%s.tmp" % (GRANT_KEY_NAME, os.urandom(8).hex()))
        fd = open_fn(
            str(tmp_path),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            GRANT_KEY_MODE,
        )
        owned = True
        os.fchmod(fd, GRANT_KEY_MODE)
        _write_all(fd, body, write_fn)
        fsync_fn(fd)
        os.close(fd)
        fd = None
        created = False
        try:
            link_fn(str(tmp_path), str(key_path))
            created = True
        except FileExistsError:
            created = False
        if created:
            os.chmod(str(key_path), GRANT_KEY_MODE)
            fsync_dir(root)
        reprove_grant_key_durability(root, fsync_dir=fsync_dir)
        view = grant_public_view(root)
        return {
            "dry_run": False, "created": created, "exclusive": True,
            "key_path": str(key_path), "read_only": not created,
            "mode": stat.S_IMODE(os.stat(str(key_path)).st_mode), **view,
        }
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if owned and tmp_path is not None and Path(tmp_path).exists():
            try:
                unlink_fn(str(tmp_path))
            except OSError as exc:
                upd.release_all_state_roots(locks)
                raise MigrateError("GRANT_KEY_CLEANUP_FAILED", "temporary grant key cleanup failed: %s" % exc) from exc
        upd.release_all_state_roots(locks)


def show_grant_pubkey_command(options, *, drivers=None, out=None, err=None):
    """The `migrate show-grant-pubkey` handler (read-only first)."""
    out = out or sys.stdout
    err = err or sys.stderr
    settings = dict(drivers or {})
    env = settings.get("env")
    env_map = os.environ if env is None else env
    project = settings.get("project") or env_map.get("MEGA2_PROJECT") or "mega2"
    try:
        root = settings.get("authority_root") or env_map.get("MEGA2_AUTHORITY_ROOT")
        if root is None:
            root = resolve_grant_authority_root(project, env=env)
        result = show_grant_pubkey(
            authority_root=root,
            project=project,
            dry_run=bool(options.get("dry_run")),
            env=settings.get("env"),
            home=settings.get("home"),
        )
    except (MigrateError, upd.LockError) as exc:
        print(json.dumps(exc.as_dict() if hasattr(exc, "as_dict") else {"error": {"code": getattr(exc, "code", "LOCK"), "message": str(exc)}}), file=err)
        return 2
    except OSError as exc:
        print(json.dumps(MigrateError("GRANT_KEY_IO_FAILED", "grant key I/O failed: %s" % exc).as_dict()), file=err)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


def freeze_tree_digest(document):
    """Recompute the persistent digest over every staged mount tree."""
    groups = (document or {}).get("mount_groups") or {}
    if isinstance(groups, dict):
        entries = list(groups.values())
    elif isinstance(groups, list):
        entries = groups
    else:
        raise MigrateError("GRANT_PRECONDITION_FAILED", "mount_groups must be a mapping or list")
    combined = hashlib.sha256()
    for entry in entries:
        if isinstance(entry, dict):
            mount = entry.get("mount") or entry.get("mount_point")
        else:
            mount = entry
        if not mount:
            raise MigrateError("GRANT_PRECONDITION_FAILED", "a staged mount has no path")
        combined.update(str(mount).encode("utf-8") + b"\0")
        combined.update(tree_digest(mount).encode("ascii") + b"\0")
    return combined.hexdigest()


def _frozen_mounts(state):
    """Every planned mount path of the freeze."""
    groups = (state or {}).get("mount_groups") or {}
    items = groups.items() if isinstance(groups, dict) else [(None, item) for item in groups]
    mounts = []
    for key, entry in items:
        if isinstance(entry, dict):
            mounts.append(str(entry.get("mount_point") or entry.get("mount") or key))
        else:
            mounts.append(str(key if key is not None else entry))
    return sorted(set(mounts))


def _frozen_stores(state):
    """The key-value and object stores that existed when the freeze began."""
    services = (state or {}).get("services") or {}
    return [name for name in ("redis", "rustfs") if (services.get(name) or {}).get("existed")]


def collect_frozen_sources(state, *, external_pg=None, redis=None, rustfs=None, sentinels=None,
                           pgdata_control=None, open_fn=os.open, statvfs=os.statvfs):
    """Run the DL-66 and DL-119 probes against one frozen transaction and return their record.

    `external_pg` holds the `external_pg_freeze_probes` arguments without the
    database set, which always comes from the persisted `apply_order`.
    """
    lock_state = state.get("external_pg_lock_state") or {}
    record = {"tx_id": state.get("tx_id"), "freeze_seq": state.get("freeze_seq")}
    if lock_state.get("no_external_pg") is True:
        if pgdata_control is None:
            raise MigrateError("PGDATA_NOT_CLEAN", "the bundled PGDATA needs its pg_controldata reader")
        record["external_pg"] = {"no_external_pg": True}
        record["pg_controldata"] = {"state": (pgdata_control() or {}).get("state")}
    else:
        databases = [str(db) for db in lock_state.get("apply_order") or ()]
        if not databases or not external_pg:
            raise MigrateError("EXTERNAL_PG_REVOKE_CONNECT_NOT_PROVEN", "the frozen external PostgreSQL was not probed")
        report = external_pg_freeze_probes(**dict(external_pg, managed_dbs=databases))
        record["external_pg"] = {
            "databases": databases,
            "t0": report["counters_before"],
            "t1": report["counters"],
            "window": report["stats_window"],
            "prepared_xacts_tail": report["prepared_xacts_tail"],
            "unrelated_database": report["unrelated_database_tail"].get("database"),
        }
        record["pg_controldata"] = {"external": True, "instance": report["instance"]}
    drivers = {"redis": redis, "rustfs": rustfs}
    missing = [name for name in _frozen_stores(state) if drivers[name] is None]
    if missing:
        raise MigrateError("STORAGE_PROBE_UNSUPPORTED", "no frozen probe driver for %s" % ",".join(missing))
    paths = dict(sentinels or {})
    groups = [
        dict({"mount_point": mount}, **({"sentinel_path": paths[mount]} if mount in paths else {}))
        for mount in _frozen_mounts(state)
    ]
    record["cross_storage"] = cross_storage_silence_probes(
        redis=redis, rustfs=rustfs, mount_groups=groups, open_fn=open_fn, statvfs=statvfs,
    )
    record["tree_digest"] = freeze_tree_digest(state)
    # The record is JSON on disk; compare and return what a later reader will see.
    return json.loads(json.dumps(record, sort_keys=True, default=str))


def _external_window_proven(state, record):
    """The recorded `t0 -> t1` samples cover every frozen database and show no movement."""
    lock_state = state.get("external_pg_lock_state") or {}
    evidence = record.get("external_pg") or {}
    if lock_state.get("no_external_pg") is True:
        return evidence == {"no_external_pg": True}
    databases = [str(db) for db in lock_state.get("apply_order") or ()]
    window = evidence.get("window") or {}
    try:
        assert_frozen_counter_quiescence(evidence.get("t0"), evidence.get("t1"), databases)
        elapsed = float(window["sampled_at"]) - float(window["started"])
    except (MigrateError, KeyError, TypeError, ValueError):
        return False
    return bool(databases) and evidence.get("databases") == databases and elapsed >= STATS_WINDOW_SECONDS


def _controldata_proven(state, record):
    evidence = record.get("pg_controldata") or {}
    if (state.get("external_pg_lock_state") or {}).get("no_external_pg") is True:
        return evidence.get("state") == CONTROL_DATA_SHUTDOWN
    instance = evidence.get("instance")
    return evidence.get("external") is True and isinstance(instance, list) and len(instance) == 3 and all(instance)


def _fence_units_proven(state, fence):
    """Every planned mount has one Stage 3 group whose persistent and live options are read-only."""
    groups = fence.get("groups")
    if not isinstance(groups, list) or not groups:
        return False
    seen = []
    for group in groups:
        if not isinstance(group, dict):
            return False
        darwin = group.get("backend") == "darwin"
        if not darwin and not group.get("unit"):
            return False
        options = group.get("options") if darwin else group.get("live_options")
        tokens = [part.strip() for part in str(options or "").split(",")]
        if "ro" not in tokens or "rw" in tokens:
            return False
        seen.append(str(group.get("mount_point")))
    return sorted(seen) == _frozen_mounts(state)


def _cross_storage_proven(state, record):
    report = record.get("cross_storage") or {}
    entries = [report.get(name) or {} for name in _frozen_stores(state)]
    mounts = report.get("st_rdonly") or []
    entries.extend(mounts)
    return (sorted(str(item.get("mount_point")) for item in mounts) == _frozen_mounts(state)
            and all(item.get("unchanged") is True and item.get("write_refused") is True for item in entries))


def frozen_layer_proof(authority_root, *, frozen_pg=None, statvfs=os.statvfs):
    """The production cold recheck: fresh samples compared with the recorded freeze."""
    def prove(state, _document):
        record = read_storage_fence_verified(authority_root).get("frozen_sources") or {}
        lock_state = state.get("external_pg_lock_state") or {}
        if lock_state.get("no_external_pg") is True:
            pg_layer = _controldata_proven(state, record)
        else:
            if frozen_pg is None:
                raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "the frozen PostgreSQL has no session")
            recorded = record.get("external_pg") or {}
            databases = [str(db) for db in lock_state.get("apply_order") or ()]
            instance = list(read_instance_identity(frozen_pg))
            if instance != (record.get("pg_controldata") or {}).get("instance"):
                raise MigrateError("GRANT_COLD_PROOF_REQUIRED", "the frozen PostgreSQL instance changed or restarted")
            current = json.loads(json.dumps(sample_frozen_counters(frozen_pg, databases), default=str))
            assert_frozen_counter_quiescence(recorded.get("t1"), current, databases, phase="authorize-cutover")
            assert_no_frozen_prepared_xacts(frozen_pg, databases, phase="authorize-cutover")
            pg_layer = True
        stores = _cross_storage_proven(state, record)
        mounts = _frozen_mounts(state)
        return {
            "proven": True, "freeze_seq": state.get("freeze_seq"), "pg": pg_layer, "redis": stores, "rustfs": stores,
            "mounts": bool(mounts) and all(mount_is_readonly(mount, statvfs=statvfs) for mount in mounts),
        }

    return prove


def require_pre_authorization_proofs(authority_root, document):
    """Require current transaction-bound results for all six proof layers."""
    root = Path(str(authority_root))
    try:
        state = read_pre_freeze_state(root)
        fence = read_storage_fence_verified(root)
    except MigrateError as exc:
        raise MigrateError("GRANT_PRECONDITION_MISSING", "pre-authorization proof is missing") from exc
    stage2 = state.get("stage2") or {}
    record = fence.get("frozen_sources") if isinstance(fence.get("frozen_sources"), dict) else {}
    bound = (str(record.get("tx_id")) == str(state.get("tx_id"))
             and record.get("freeze_seq") == state.get("freeze_seq"))
    proofs = {
        "stage2": stage2.get("complete") is True,
        "stage3": (fence.get("storage_fence_verified") is True and fence.get("frozen") is True
                   and bound and _cross_storage_proven(state, record)),
        "d_unit": _fence_units_proven(state, fence),
        "external_t0_t1": bound and _external_window_proven(state, record),
        "pg_controldata": bound and _controldata_proven(state, record),
        "tree_digest": bound and record.get("tree_digest") == freeze_tree_digest(state),
    }
    failed = [name for name in PRE_AUTH_PROOFS if proofs.get(name) is not True]
    if failed:
        raise MigrateError("GRANT_PRECONDITION_FAILED", "pre-authorization proof failed: %s" % ",".join(failed))
    if document.get("project") and state.get("project") != document.get("project"):
        raise MigrateError("GRANT_PRECONDITION_FAILED", "pre-authorization project does not match")
    if str(fence.get("tx_id")) != str(state.get("tx_id")):
        raise MigrateError("GRANT_PRECONDITION_FAILED", "proof transaction does not match the freeze")
    return proofs


def assert_source_smaps_read_only(smaps_text, source_paths=()):
    """No mapping under a source path may carry `VmFlags mw`.

    A quiesced source has no mapping at all, so absence is accepted, but only
    from evidence that shows it can see mappings: at least one complete record
    of a file-backed mapping, which the capturing process itself provides.
    """
    text = str(smaps_text or "")
    if not text.strip():
        raise MigrateError("SOURCE_SMAPS_UNPROVEN", "source smaps evidence is empty")
    records = []
    current = None
    for line in text.splitlines():
        if line[:1].isdigit() or (line and line[0] in "0123456789abcdef" and "-" in line.split(" ", 1)[0]):
            if current is not None:
                records.append(current)
            parts = line.split(None, 5)
            pathname = parts[5] if len(parts) >= 6 else ""
            if pathname.endswith(" (deleted)"):
                pathname = pathname[:-10]
            current = {"path": pathname, "flags": None}
        elif current is not None and line.startswith("VmFlags:"):
            current["flags"] = line.split(":", 1)[1].split()
    if current is not None:
        records.append(current)
    if not records:
        raise MigrateError("SOURCE_SMAPS_UNPROVEN", "source smaps evidence has no mapping")
    wanted = [str(path).rstrip("/") for path in source_paths or () if str(path)]
    covered = set()
    for record in records:
        path = record["path"]
        matched = [item for item in wanted if path == item or path.startswith(item + "/")]
        if not matched:
            continue
        if record["flags"] is None:
            raise MigrateError("SOURCE_SMAPS_UNPROVEN", "source mapping %s has no VmFlags" % path)
        if "mw" in record["flags"]:
            raise MigrateError("SOURCE_WRITABLE_MAPPING", "source mapping %s carries VmFlags mw" % path)
        covered.update(matched)
    control = sum(1 for record in records if record["path"].startswith("/") and record["flags"])
    if not control:
        raise MigrateError("SOURCE_SMAPS_UNPROVEN", "source smaps evidence holds no complete file mapping")
    return {"checked": len(wanted), "mapped": len(covered), "captured": control, "writable": 0}


DARWIN_LSOF_FIELDS = "pftan"


def assert_darwin_lsof_ftxt(lsof_output, path):
    """Refuse any ftxt or empty-`a` mapping under the source; unrelated libs do not count."""
    target = str(path).rstrip("/")
    if not target:
        raise MigrateError("DARWIN_LSOF_FTXT_MISSING", "lsof capture names no source path")
    process = None
    record = None
    captured = 0

    def finish(item):
        nonlocal captured
        if not item:
            return
        name = str(item.get("name") or "")
        fd = str(item.get("fd") or "")
        kind = str(item.get("type") or "")
        access = item.get("access")
        text = fd == "txt" or kind in ("txt", "ftxt")
        if text and item.get("process") and name.startswith("/"):
            captured += 1
        # `lsof` prints a blank access for a directory handle too; that is not a mapping.
        blank = access is not None and not access.strip() and kind != "DIR"
        forbidden = text or blank
        if forbidden and (name == target or name.startswith(target + "/")):
            raise MigrateError("DARWIN_LSOF_FTXT_PRESENT", "live ftxt mapping remains under %s" % target)

    for line in str(lsof_output or "").splitlines():
        if not line:
            continue
        kind, value = line[0], line[1:]
        if kind not in DARWIN_LSOF_FIELDS or (kind == "p" and not value.isdigit()):
            raise MigrateError("DARWIN_LSOF_UNPROVEN", "lsof capture holds an unexpected line %r" % line[:80])
        if kind == "p":
            finish(record)
            record = None
            process = value
        elif kind == "f":
            finish(record)
            record = {"process": process, "fd": value, "type": None, "name": None, "access": None}
        elif record is not None and kind == "t":
            record["type"] = value
        elif record is not None and kind == "n":
            record["name"] = value
        elif record is not None and kind == "a":
            record["access"] = value
    finish(record)
    if not captured:
        # Every live process maps its own executable, so a capture without one saw nothing.
        raise MigrateError("DARWIN_LSOF_UNPROVEN", "lsof capture holds no complete ftxt record")
    return {"captured": captured, "under_source": 0, "path": target}


def capture_linux_smaps(proc_root="/proc"):
    """Every live process's mappings now: header and `VmFlags` lines of each `smaps`.

    One unreadable process would hide a writer, so it refuses. A process that
    exits during the scan has no mapping left.
    """
    root = Path(str(proc_root))
    chunks = []
    pids = sorted((item.name for item in root.iterdir() if item.name.isdigit()), key=int)
    if str(os.getpid()) not in pids:
        raise MigrateError("SOURCE_SMAPS_UNPROVEN", "%s does not list the capturing process" % root)
    for pid in pids:
        try:
            with open(str(root / pid / "smaps"), encoding="utf-8", errors="surrogateescape") as handle:
                chunks.append("# pid %s\n" % pid)
                chunks.extend(
                    line for line in handle
                    if line.startswith("VmFlags:") or "-" in line.split(" ", 1)[0]
                )
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError as exc:
            raise MigrateError(
                "SOURCE_SMAPS_UNPROVEN", "the mappings of process %s cannot be read: %s" % (pid, exc),
            ) from exc
    return "".join(chunks)


def capture_darwin_lsof(host=None, *, geteuid=os.geteuid):
    """A complete `lsof` listing taken now; a partial or warned one proves nothing."""
    if geteuid() != 0:
        raise MigrateError("DARWIN_LSOF_UNPROVEN", "only root sees the mappings of every process; run with sudo")
    rc, out, err = (host or HostCommandDriver()).run(["/usr/sbin/lsof", "-nP", "-F", "pftan"])
    if rc != 0 or str(err or "").strip():
        raise MigrateError(
            "DARWIN_LSOF_UNPROVEN", "lsof did not finish cleanly (rc=%s): %s" % (rc, str(err or "").strip()[:200]),
        )
    if "p%d" % os.getpid() not in str(out or "").splitlines():
        raise MigrateError("DARWIN_LSOF_UNPROVEN", "lsof does not list the capturing process")
    return out


def capture_source_mappings(system=None):
    """The live mapping evidence of this host: `{"smaps": ...}` or `{"lsof": ...}`."""
    name = system or platform.system()
    if name == "Linux":
        return {"smaps": capture_linux_smaps()}
    if name == "Darwin":
        return {"lsof": capture_darwin_lsof()}
    raise MigrateError("GRANT_PRECONDITION_MISSING", "no mapping capture exists for %s" % (name or "this host"))


def require_source_mapping_proofs(authority_root, *, capture=None, source_paths=None):
    """Capture the live mappings inside the authorization itself and prove no source file is mapped.

    The capture runs under the caller's locks and is never read from a file,
    so it cannot be stale or belong to another freeze.
    """
    state = read_pre_freeze_state(Path(str(authority_root)))
    groups = state.get("mount_groups") or {}
    if isinstance(groups, dict):
        entries = [value if isinstance(value, dict) else {"mount": key} for key, value in groups.items()]
    else:
        entries = list(groups)
    paths = [str(item.get("mount") or item.get("mount_point") if isinstance(item, dict) else item) for item in entries]
    paths.extend(str(item) for item in (source_paths or ()))
    paths = sorted({item.rstrip("/") for item in paths if item})
    if not paths:
        raise MigrateError("GRANT_PRECONDITION_MISSING", "the freeze records no source path to prove")
    evidence = (capture or capture_source_mappings)() or {}
    results = {}
    if "smaps" in evidence:
        results["smaps"] = assert_source_smaps_read_only(evidence["smaps"], paths)
    if "lsof" in evidence:
        results["lsof"] = [assert_darwin_lsof_ftxt(evidence["lsof"], item) for item in paths]
    if not results:
        raise MigrateError("GRANT_PRECONDITION_MISSING", "the source mapping capture returned no evidence")
    return results



REVOKE_RECEIPT_DOMAIN = "revoke:"


REVOKE_RECEIPT_FIELDS = ("target_id", "target_challenge", "revoke_secret")


HOST_FSTAB_LOCK_PATH = "/var/run/mega2-fstab.lock"


REVOKE_UNFREEZING_STATE = "revoke_unfreezing"


MIGRATE_UNFREEZE_REVOKE_OP = "migrate_unfreeze_revoke"


def derive_revoke_commit(target_id, target_challenge, revoke_secret):
    """`SHA256("revoke:" || target_id || challenge || revoke_secret)`."""
    body = "%s%s%s%s" % (REVOKE_RECEIPT_DOMAIN, target_id, target_challenge, revoke_secret)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def revoke_receipt_commit(receipt):
    """Derive the commit from the receipt secret and require any recorded commit to match."""
    missing = [name for name in REVOKE_RECEIPT_FIELDS if not str((receipt or {}).get(name) or "")]
    if missing:
        raise MigrateError(
            "REVOKE_RECEIPT_INVALID", "the revoke receipt lacks %s" % ",".join(missing),
        )
    if not str(receipt.get("revoke_commit") or "").strip():
        raise MigrateError("REVOKE_RECEIPT_MISMATCH", "revoke_commit must be present and non-empty")
    derived = derive_revoke_commit(
        receipt["target_id"], receipt["target_challenge"], receipt["revoke_secret"],
    )
    recorded = str(receipt.get("revoke_commit") or derived)
    if recorded != derived:
        raise MigrateError(
            "REVOKE_RECEIPT_MISMATCH",
            "the derived revoke commit does not match the receipt revoke_commit",
        )
    return derived


def verify_revoke_receipt(receipt, document):
    """AC1: the receipt secret hash and target binding must match `active_grant`."""
    derived = revoke_receipt_commit(receipt)
    grant = (document or {}).get("active_grant")
    if not isinstance(grant, dict):
        raise MigrateError(
            "REVOKE_RECEIPT_NOT_APPLICABLE", "no active_grant is recorded for --revoke-receipt",
        )
    if derived != str(grant.get("revoke_commit") or ""):
        raise MigrateError(
            "REVOKE_RECEIPT_MISMATCH",
            "the revoke receipt commit does not match active_grant.revoke_commit",
        )
    if not str(receipt.get("revoke_commit") or "").strip():
        raise MigrateError("REVOKE_RECEIPT_MISMATCH", "revoke_commit must be present and non-empty")
    if str(receipt.get("revoke_commit") or derived) != str(grant.get("revoke_commit") or ""):
        raise MigrateError(
            "REVOKE_RECEIPT_MISMATCH",
            "the receipt revoke_commit does not match active_grant.revoke_commit",
        )
    for field in ("target_id", "target_challenge"):
        if str(receipt.get(field)) != str(grant.get(field) or ""):
            raise MigrateError(
                "REVOKE_RECEIPT_MISMATCH", "the revoke receipt %s does not match active_grant" % field,
            )
    return {
        "revoke_commit": derived,
        "target_id": str(receipt.get("target_id")),
        "target_challenge": str(receipt.get("target_challenge")),
    }


def _revoke_authority_root(manifest_path, authority_root, document):
    root = Path(str(authority_root)).expanduser().absolute()
    manifest = Path(str(manifest_path)).expanduser().absolute()
    if manifest.parent != root or manifest.name != mf.MANIFEST_NAME:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest path is not the canonical authority manifest")
    recorded = Path(str((document or {}).get("authority_root") or "")).expanduser().absolute()
    if recorded != root:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest authority_root mismatch")
    return root


def _hold_revoke_locks(document, authority_root, *, env=None, home=None):
    project = str((document or {}).get("project") or "")
    if not project:
        raise MigrateError("AUTHORITY_CONFLICT", "project is required for revoke unfreeze")
    try:
        return upd.lock_all_state_roots(project, env=env, home=home, extra_roots=[authority_root])
    except upd.LockError as exc:
        raise MigrateError(exc.code, exc.message) from exc


def _reconcile_revoke_manifest(manifest_path, *, dir_sync=None):
    if not mf.pending_sync(manifest_path):
        return mf.load_manifest(manifest_path)
    try:
        mf.sync_manifest_durable(manifest_path, dir_sync=dir_sync)
    except mf.ManifestSyncError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    except mf.AuthorityError as exc:
        if exc.code == "MANIFEST_DIR_SYNC_PENDING":
            raise MigrateError(exc.code, exc.message) from exc
        raise
    return mf.load_manifest(manifest_path)


def revoke_unfreezing_authority(manifest_path, authority_root, supplied_revoke_commit, *, docker=None):
    """`inspect_local_write_authority(manifest, "migrate_unfreeze_revoke", read_only=True)`."""
    info = mf.inspect_local_write_authority(
        manifest_path,
        MIGRATE_UNFREEZE_REVOKE_OP,
        read_only=True,
        authority_root=authority_root,
        supplied_revoke_commit=str(supplied_revoke_commit),
        docker=docker,
    )
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(
            error.get("code") or "AUTHORITY_STATE_BLOCKED",
            error.get("message") or "write authority refused migrate_unfreeze_revoke",
        )
    return info


def _load_revoke_freeze_state(authority_root, document):
    state = read_pre_freeze_state(authority_root)
    if state.get("project") != (document or {}).get("project"):
        raise MigrateError("FREEZE_STATE_SCHEMA", "pre_freeze_state project does not match the manifest")
    grant = (document or {}).get("active_grant") or {}
    if int(state.get("freeze_seq") or 0) != int(grant.get("freeze_seq") or 0):
        raise MigrateError("FREEZE_STATE_SCHEMA", "pre_freeze_state freeze_seq does not match active_grant")
    lvm_volumes(state)
    fstab = state.get("fstab") or {}
    if fstab and "path" not in fstab:
        raise MigrateError("FREEZE_STATE_SCHEMA", "fstab path is missing")
    if fstab and ("owned_entries" not in fstab or not isinstance(fstab.get("owned_entries"), list)
                  or "created_by_mega2" not in fstab):
        raise MigrateError("FREEZE_STATE_SCHEMA", "fstab restoration data is incomplete")
    return state


def _assert_revoke_project(document, locks):
    intended = str((locks or {}).get("project") or "")
    actual = str((document or {}).get("project") or "")
    if not intended or actual != intended:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest project changed while the dual lock was held")


def _advance_revoke_unfreezing_locked(manifest_path, root, receipt, *, tx_id, dir_sync=None, docker=None):
    """Verify and persist `revoke_unfreezing` while the caller holds the dual lock."""
    _reconcile_revoke_manifest(manifest_path, dir_sync=dir_sync)
    derived = revoke_receipt_commit(receipt)
    authority = revoke_unfreezing_authority(manifest_path, root, derived, docker=docker)
    document = mf.load_manifest(manifest_path)
    verification = verify_revoke_receipt(receipt, document)
    try:
        committed = mf.commit_revoke_unfreezing(
            manifest_path,
            document,
            consumed_revoke_commit=verification["revoke_commit"],
            tx_id=tx_id,
            dir_sync=dir_sync,
        )
    except mf.ManifestSyncError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    except mf.ManifestError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    persisted = mf.load_manifest(manifest_path)
    if (
        str(persisted.get("challenge_state") or "") != REVOKE_UNFREEZING_STATE
        or str(persisted.get("consumed_revoke_commit") or "") != verification["revoke_commit"]
    ):
        raise MigrateError(
            "REVOKE_UNFREEZING_UNPROVEN",
            "the authority manifest did not persist revoke_unfreezing",
        )
    return {
        "ok": True,
        "tx_id": tx_id,
        "verification": verification,
        "challenge_state": persisted["challenge_state"],
        "consumed_revoke_commit": persisted["consumed_revoke_commit"],
        "generation": mf.current_generation(persisted),
        "bumped": committed["bumped"],
        "rolled_forward": committed["rolled_forward"],
        "document": persisted,
        "authority": {"op": authority["op"], "state": authority["state"], "allowed": True},
    }


def advance_revoke_unfreezing(manifest_path, authority_root, receipt, *, tx_id, dir_sync=None,
                              env=None, home=None, docker=None):
    """AC1-AC3: verify the receipt under the dual lock, then persist `revoke_unfreezing`."""
    document = mf.load_manifest(manifest_path)
    root = _revoke_authority_root(manifest_path, authority_root, document)
    locks = _hold_revoke_locks(document, root, env=env, home=home)
    try:
        _assert_revoke_project(mf.load_manifest(manifest_path), locks)
        return _advance_revoke_unfreezing_locked(
            manifest_path, root, receipt, tx_id=tx_id, dir_sync=dir_sync, docker=docker,
        )
    finally:
        upd.release_all_state_roots(locks)


def resume_pending_revoke_unfreezing(manifest_path, receipt, *, tx_id=None, env=None, home=None,
                                     dir_sync=None, project=None, extra_roots=()):
    """AC4: restart under the dual locks and converge with `sync_manifest_durable`."""
    document = mf.load_manifest(manifest_path)
    root = Path(str(manifest_path)).expanduser().absolute().parent
    root = _revoke_authority_root(manifest_path, root, document)
    if extra_roots:
        extras = {Path(str(item)).expanduser().absolute() for item in extra_roots}
        if root not in extras and Path(str(manifest_path)).expanduser().absolute().parent not in extras:
            raise MigrateError("AUTHORITY_CONFLICT", "revoke resume must lock the manifest authority root")
    locks = _hold_revoke_locks(document, root, env=env, home=home)
    try:
        _assert_revoke_project(mf.load_manifest(manifest_path), locks)
        pending = mf.pending_sync(manifest_path)
        try:
            if pending:
                mf.sync_manifest_durable(manifest_path, dir_sync=dir_sync)
        except mf.ManifestSyncError as exc:
            raise MigrateError(exc.code, exc.message) from exc
        except mf.AuthorityError as exc:
            if getattr(exc, "code", "") == "MANIFEST_DIR_SYNC_PENDING":
                raise MigrateError(exc.code, exc.message) from exc
            raise
        converged = mf.load_manifest(manifest_path)
        verification = verify_revoke_receipt(receipt, converged)
        consumed = str(converged.get("consumed_revoke_commit") or "")
        if consumed and consumed != verification["revoke_commit"]:
            raise MigrateError(
                "REVOKE_RECEIPT_MISMATCH",
                "the supplied revoke receipt does not match consumed_revoke_commit",
            )
        return {
            "rolled_forward": bool(pending),
            "generation": mf.current_generation(converged),
            "challenge_state": str(converged.get("challenge_state") or "clean"),
            "consumed_revoke_commit": converged.get("consumed_revoke_commit"),
            "tx_id": tx_id,
            "manifest_generation": mf.current_generation(converged),
            "project": project or converged.get("project"),
        }
    finally:
        upd.release_all_state_roots(locks)


def lvm_readings_consistent(lvm_state, result):
    """AC6: `lv_uuid`, `lv_attr` (`-w`), `blockdev --getro == 0` and `writable` agree."""
    checks = {
        "lv_uuid": str(result.get("lv_uuid") or "") == str(lvm_state.get("lv_uuid") or ""),
        "lv_attr": len(str(result.get("lv_attr") or "")) >= 2 and str(result.get("lv_attr"))[1] == "w",
        "getro": str(result.get("getro")) == "0",
        "writable": bool(result.get("writable")),
    }
    if not all(checks.values()):
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "the LVM readings disagree after unfreeze: %s" % checks,
        )
    return checks


def restore_lvm_after_revoke(document, *, host):
    """AC5/AC6: call the shared `unfreeze_lvm_group_rw` and verify all three readings."""
    volumes = lvm_volumes(document)
    if not volumes:
        return {"lvm": None, "readings": None}
    results = [unfreeze_lvm_group_rw(item, host=host) for item in volumes]
    readings = [lvm_readings_consistent(item, result) for item, result in zip(volumes, results)]
    if len(volumes) == 1:
        return {"lvm": results[0], "readings": readings[0]}
    return {"lvm": results, "readings": readings}


def acquire_host_lock(path=HOST_FSTAB_LOCK_PATH, *, open_fn=os.open):
    """The host-wide fstab lock (`0600`, `flock(LOCK_EX)`), refusing a symlink."""
    target = Path(str(path))
    if target.is_symlink():
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "host lock path must not be a symlink")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = open_fn(str(target), flags, 0o600)
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "host lock open failed: %s" % exc) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "host lock is not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except Exception:
        os.close(fd)
        raise
    return {"path": str(target), "fd": fd}


def release_host_lock(handle):
    fd = (handle or {}).get("fd")
    if fd is None:
        return {"released": False}
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
    handle["fd"] = None
    return {"released": True}


def restore_fstab_after_revoke(document, *, host, host_lock_path=HOST_FSTAB_LOCK_PATH,
                               open_fn=os.open, fsync_dir=mf.fsync_dir, system="Linux"):
    """AC7/AC8: restore the host fstab under the host lock, then fsync unconditionally."""
    fstab_state = document.get("fstab") or {}
    if not fstab_state.get("path"):
        return {"fstab": None, "host_lock": None, "fsynced": False}
    fstab_path = Path(str(fstab_state["path"]))
    if fstab_path.is_symlink():
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab path must not be a symlink")
    lock = acquire_host_lock(host_lock_path, open_fn=open_fn)
    try:
        # restore_fstab_host takes the Darwin fstab lock itself (DL-147/DL-111).
        require_fstab_recovery_record(fstab_state)
        restored = restore_fstab_host(
            fstab_state["path"],
            fstab_state.get("owned_entries") or [],
            created_by_mega2=bool(fstab_state.get("created_by_mega2")),
            original_lines=fstab_state.get("original_lines") or None,
            host=host if system == "Darwin" else None,
        )
        fsynced = safe_fsync_dir(fstab_path.parent, fsync_dir=fsync_dir)
    except OSError as exc:
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "fstab parent sync failed: %s" % exc) from exc
    finally:
        release_host_lock(lock)
    return {
        "fstab": restored,
        "host_lock": str(host_lock_path),
        "fsynced": True,
        "fsync_path": fsynced,
    }


def revoke_cold_fencing_restore(manifest_path, authority_root, receipt, *, tx_id, host,
                                dir_sync=None, host_lock_path=HOST_FSTAB_LOCK_PATH,
                                open_fn=os.open, fsync_dir=mf.fsync_dir, env=None, home=None,
                                docker=None):
    """DL-52 revoke unfreeze plus the DL-147 drop-in cleanup."""
    document = mf.load_manifest(manifest_path)
    root = _revoke_authority_root(manifest_path, authority_root, document)
    locks = _hold_revoke_locks(document, root, env=env, home=home)
    try:
        _assert_revoke_project(mf.load_manifest(manifest_path), locks)
        document = _reconcile_revoke_manifest(manifest_path, dir_sync=dir_sync)
        freeze_state = _load_revoke_freeze_state(root, document)
        advanced = _advance_revoke_unfreezing_locked(
            manifest_path, root, receipt, tx_id=tx_id, dir_sync=dir_sync, docker=docker,
        )
        persisted = _require_revoke_unfreezing(manifest_path, advanced["consumed_revoke_commit"])
        lvm = restore_lvm_after_revoke(freeze_state, host=host)
        fstab = restore_fstab_after_revoke(
            freeze_state, host=host, host_lock_path=host_lock_path, open_fn=open_fn, fsync_dir=fsync_dir,
        )
        dropin = cleanup_dropin_after_revoke(
            freeze_state,
            authority_root=root,
            host=host,
            manifest_path=manifest_path,
            consumed_revoke_commit=advanced["consumed_revoke_commit"],
            host_lock_path=host_lock_path,
            open_fn=open_fn,
            dir_sync=dir_sync,
            fsync_dir=fsync_dir,
        )
        return {
            "ok": True,
            "tx_id": tx_id,
            "generation": advanced["generation"],
            "bumped": advanced["bumped"],
            "consumed_revoke_commit": advanced["consumed_revoke_commit"],
            "challenge_state": persisted["challenge_state"],
            "lvm": lvm,
            "fstab": fstab,
            "dropin": dropin,
        }
    finally:
        upd.release_all_state_roots(locks)



def _valid_frozen_unit_sha256(expected_sha):
    text = str(expected_sha or "")
    return len(text) == 64 and all(char in "0123456789abcdef" for char in text)


def _require_revoke_unfreezing(manifest_path, expected_commit):
    """Prove the durable advance before any storage effect."""
    persisted = mf.load_manifest(manifest_path)
    if (
        str(persisted.get("challenge_state") or "") != REVOKE_UNFREEZING_STATE
        or str(persisted.get("consumed_revoke_commit") or "") != str(expected_commit)
    ):
        raise MigrateError(
            "REVOKE_UNFREEZING_UNPROVEN",
            "storage restore requires a persisted revoke_unfreezing manifest",
        )
    return persisted


def _parse_dropin_show(show_output, unit_name):
    """Require an explicit `DropInPaths` property, including an empty value."""
    text = str(show_output or "")
    properties = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "=" not in line:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "systemctl show DropInPaths output is malformed",
            )
        key, value = line.split("=", 1)
        properties[key] = value
    if "DropInPaths" not in properties:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "systemctl show did not return DropInPaths",
        )
    recorded_id = properties.get("Id")
    wanted = str(unit_name or "")
    if recorded_id and wanted and recorded_id != wanted:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE",
            "systemctl show Id %s does not match %s" % (recorded_id, wanted),
        )
    return [part for part in properties["DropInPaths"].split() if part]


def _dropin_paths_evidence(host, unit_name, dropin_path):
    """One authoritative `DropInPaths` read; a listed freeze file is a conflict."""
    rc, out, err = host.run(["systemctl", "show", "-p", "DropInPaths", str(unit_name or "")])
    if rc != 0:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "systemctl show DropInPaths failed: %s" % str(err).strip(),
        )
    paths = probe.parse_dropin_paths(out)
    if str(dropin_path) in paths:
        raise MigrateError("UNIT_DROPIN_CONFLICT", "DropInPaths still lists %s" % dropin_path)
    return paths


def _reconcile_freeze_record(authority_root, *, dir_sync=None):
    """Finish a pending freeze-record parent sync before any drop-in action."""
    path = freeze_state_path(authority_root)
    marker = mf.postdeploy_sync_marker(path)
    if not marker.exists():
        return read_pre_freeze_state(authority_root)
    parent_sync = dir_sync or mf.fsync_dir
    try:
        parent_sync(path.parent)
    except OSError as exc:
        raise MigrateError("MANIFEST_SYNC_PENDING", "freeze record directory sync still failing") from exc
    try:
        marker.unlink()
    except OSError as exc:
        raise MigrateError("MANIFEST_SYNC_PENDING", "freeze record pending marker could not be cleared") from exc
    if marker.exists():
        raise MigrateError("MANIFEST_SYNC_PENDING", "freeze record parent sync is still pending")
    return read_pre_freeze_state(authority_root)


def cleanup_dropin_after_revoke(document, *, authority_root, host,
                                host_lock_path=HOST_FSTAB_LOCK_PATH, open_fn=os.open,
                                dir_sync=None, fsync_dir=mf.fsync_dir,
                                manifest_path=None, consumed_revoke_commit=None):
    """AC1 / DL-147: after the revoke advance, remove the cold drop-in through
    the five `dropin_unfreeze_phase` states under the host lock."""
    explicit_manifest = manifest_path is not None
    manifest_path = Path(manifest_path or (Path(authority_root) / "deployment-manifest.json"))
    if explicit_manifest or manifest_path.is_file():
        # Drop-in removal is legal only after a durable `revoke_unfreezing` advance.
        if mf.pending_sync(manifest_path):
            raise MigrateError(
                "AUTHORITY_STATE_BLOCKED",
                "revoke advance is not durable while the manifest sync is pending",
            )
        persisted_manifest = mf.load_manifest(manifest_path)
        if str(persisted_manifest.get("challenge_state") or "") != REVOKE_UNFREEZING_STATE:
            raise MigrateError(
                "AUTHORITY_STATE_BLOCKED",
                "drop-in removal requires challenge_state revoke_unfreezing",
            )
        consumed = str(persisted_manifest.get("consumed_revoke_commit") or "")
        if not consumed:
            raise MigrateError("AUTHORITY_STATE_BLOCKED", "consumed_revoke_commit is missing")
        if consumed_revoke_commit and consumed != str(consumed_revoke_commit):
            raise MigrateError(
                "REVOKE_RECEIPT_MISMATCH",
                "consumed_revoke_commit does not match the revoke receipt",
            )
    if freeze_state_path(authority_root).is_file():
        freeze = read_pre_freeze_state(authority_root)
    elif isinstance(document, dict) and document.get("schema") == FREEZE_STATE_SCHEMA:
        freeze = document
    else:
        raise MigrateError("FREEZE_STATE_MISSING", "no %s under the authority root" % FREEZE_STATE_NAME)
    if not freeze_dropin_records(freeze):
        return {"dropin": None, "host_lock": None, "phase": None, "phases": []}

    def refuse_unprovable_dropin(record):
        candidate = Path(record["dropin_path"])
        if candidate.is_symlink():
            raise MigrateError("UNIT_DROPIN_CONFLICT", "%s is a symlink" % candidate)
        if candidate.exists() and not _valid_frozen_unit_sha256(record["frozen_unit_sha256"]):
            raise MigrateError(
                "UNIT_DROPIN_CONFLICT",
                "the freeze drop-in is present without a matching frozen_unit_sha256",
            )

    for record in freeze_dropin_records(freeze):
        refuse_unprovable_dropin(record)

    def persisted_phase(state, record):
        systemd = state.get("systemd") or {}
        key = _dropin_unit_key(record["unit_name"], record["dropin_path"])
        unit = (systemd.get("dropin_units") or {}).get(key)
        if unit is None and str(systemd.get("dropin_path") or "") == record["dropin_path"]:
            unit = systemd
        return str((unit or {}).get("dropin_unfreeze_phase") or "frozen")

    results = []
    phases = []
    lock = acquire_host_lock(host_lock_path, open_fn=open_fn)
    try:
        if lock.get("fd") is None:
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "host lock was not acquired")
        # Re-read the persisted phase only after the host lock is held, so a
        # waiting caller cannot use a stale pre-lock phase. A pending freeze
        # record parent sync is completed before any phase is trusted.
        current = freeze
        if freeze_state_path(authority_root).is_file():
            current = _reconcile_freeze_record(authority_root, dir_sync=dir_sync)
        records = freeze_dropin_records(current)
        for record in records:
            refuse_unprovable_dropin(record)
        for record in records:
            observed = [persisted_phase(current, record)]

            def recording_dir_sync(directory, _record=record, _observed=observed):
                (dir_sync or mf.fsync_dir)(directory)
                phase = persisted_phase(read_pre_freeze_state(authority_root), _record)
                if _observed[-1] != phase:
                    _observed.append(phase)

            try:
                result = _cleanup_recorded_dropin(
                    authority_root, current, record, host=host, dir_sync=recording_dir_sync,
                    fsync_dir=fsync_dir, pending_sync_code="MANIFEST_SYNC_PENDING",
                )
            except mf.ManifestSyncError as exc:
                raise MigrateError(exc.code, exc.message) from exc
            dropin = Path(record["dropin_path"])
            if os.path.lexists(str(dropin)) and not _dropin_is_preimage(record):
                raise MigrateError("UNIT_DROPIN_CONFLICT", "the freeze drop-in %s is still present" % dropin)
            if result.get("phase") != REVOKE_DROPIN_PHASES[-1] or not result.get("removed"):
                raise MigrateError(
                    "UNIT_DROPIN_CONFLICT", "dropin_unfreeze_phase stopped at %r" % result.get("phase"),
                )
            assert_dropin_phase_monotonic(observed)
            results.append(result)
            phases.append(list(observed))
        # cleanup_freeze_dropin already observed DropInPaths after each removal.
    finally:
        release_host_lock(lock)
    return {
        "dropin": results[0] if len(results) == 1 else results,
        "removed": all(bool(item.get("removed")) for item in results),
        "host_lock": str(host_lock_path),
        "phase": results[-1].get("phase"),
        "phases": phases[0] if len(phases) == 1 else phases,
    }



def _unquote_acl_name(name):
    """One `aclitem` name without its optional double quotes."""
    text = str(name).strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('""', '"')
    return text


def parse_datacl_item(entry):
    """One `grantee=privs/grantor` `aclitem` -> `(grantee, {priv: grant_option}, grantor)`.

    A `*` grants the option to the privilege letter immediately before it, so
    `C*c` means CREATE with a grant option and CONNECT without one. Every
    other representation is refused instead of being read letter by letter.
    """
    text = str(entry).strip()
    grantee, sep, rest = text.partition("=")
    if not sep:
        raise ValueError("unparsable datacl item %r" % entry)
    privileges, _, grantor = rest.partition("/")
    grants = {}
    pending = None
    for char in privileges:
        if char == "*":
            if pending is None:
                raise ValueError("grant option without a privilege in %r" % entry)
            grants[pending] = True
            pending = None
            continue
        pending = char
        grants.setdefault(char, False)
    return _unquote_acl_name(grantee), grants, _unquote_acl_name(grantor)


def parse_datacl(datacl):
    """Every supported `datacl` representation -> parsed items, or `None` for the default ACL.

    `None`, a `{...}` text array and a sequence of `aclitem` strings are all
    accepted; a `None` result means PostgreSQL's default database ACL.
    """
    if datacl is None:
        return None
    if isinstance(datacl, str):
        text = datacl.strip()
        if text.startswith("{") and text.endswith("}"):
            text = text[1:-1]
        items = [part for part in text.split(",") if part.strip()]
    else:
        items = [str(part) for part in datacl]
    try:
        return tuple(parse_datacl_item(item) for item in items)
    except ValueError as exc:
        raise MigrateError("EXTERNAL_PG_ACL_UNSUPPORTED", str(exc)) from exc


def _tree_relative_paths(root):
    """Every path below `root`, root included, without following a symlink."""
    root = Path(str(root))
    found = ["."]
    pending = [root]
    while pending:
        current = pending.pop()
        for entry in sorted(current.iterdir(), key=lambda item: item.name):
            found.append(entry.relative_to(root).as_posix())
            if entry.is_dir() and not entry.is_symlink():
                pending.append(entry)
    return sorted(found)


def _renamed_root(entry):
    return str(entry["frozen"] if isinstance(entry, dict) else entry)


def capture_sealed_modes(renamed):
    """Every frozen group's POSIX mode map, captured before the first `chmod`."""
    return {_renamed_root(entry): capture_tree_modes(_renamed_root(entry)) for entry in renamed}


def bind_sealed_modes(document, seal):
    """Persist the `seal_frozen_groups` mode map onto the freeze document."""
    modes = (seal or {}).get("modes")
    if not isinstance(modes, dict) or not modes:
        raise MigrateError("FREEZE_STATE_MODES", "seal_frozen_groups returned no mode map")
    bound = {}
    for root, entry in modes.items():
        if not isinstance(entry, dict) or "." not in entry:
            raise MigrateError(
                "FREEZE_STATE_MODES", "the mode map for %s does not cover its root" % root,
            )
        bound[str(root)] = dict(entry)
    document["sealed_modes"] = bound
    return document["sealed_modes"]


def _recorded_sealed_modes(document):
    """The mode map already recorded on a freeze document, else `{}`."""
    if not isinstance(document, dict):
        return {}
    sealed = document.get("sealed_modes")
    if isinstance(sealed, dict) and sealed:
        return {str(root): dict(entry) for root, entry in sealed.items()}
    return {}


def _persisted_sealed_modes(authority_root):
    """The mode map already on disk, else `{}` when no freeze state exists yet."""
    try:
        return _recorded_sealed_modes(read_pre_freeze_state(authority_root))
    except MigrateError:
        return {}


UNRELATED_LIVE_DDL_REPEAT_SQL = "CREATE TEMP TABLE IF NOT EXISTS mega2_freeze_live (token text)"


UNRELATED_CURRENT_DB_SQL = UNRELATED_CURRENT_SQL


ST_RDONLY_DEFAULT = 1


REVOKE_SESSION_SQL = (
    "SELECT pid FROM pg_stat_activity "
    "WHERE datname = ANY(%s) AND pid <> pg_backend_pid() AND usename = ANY(%s)"
)


REVOKE_DATACL_SQL = "SELECT datname, datacl FROM pg_database WHERE datname = %s"


UNRELATED_INSTANCE_SQL = "SELECT system_identifier FROM pg_control_system()"


REVOKE_SESSION_POLL_ATTEMPTS = 20


REVOKE_SESSION_POLL_DELAY = 0.25


MIN_UNRELATED_PROBES = 4


UNRELATED_BOUNDARY_PROBES = 3


MAX_UNRELATED_PROBES = 8


# PostgreSQL materialises the owner entry as `owner=CTc/owner`: every privilege,
# no `*`, because an owner's right to grant is implicit.
OWNER_DEFAULT_GRANTS = {"C": False, "T": False, "c": False}


def measure_st_rdonly(mount_point, *, statvfs=os.statvfs):
    """The measured `ST_RDONLY` flag of one mount group (0 when writable)."""
    info = statvfs(str(mount_point))
    flags = int(getattr(info, "f_flag", 0))
    marker = int(getattr(os, "ST_RDONLY", ST_RDONLY_DEFAULT))
    return int(bool(flags & marker))


def _mount_covering(mounts, path):
    """The recorded mount group that contains `path`, else `None`."""
    text = str(Path(str(path)))
    for mount in mounts:
        base = str(Path(str(mount)))
        if text == base or text.startswith(base.rstrip("/") + "/"):
            return mount
    return None


def remount_groups_after_revoke(document, *, system="Linux", host, statvfs=os.statvfs):
    """AC1/AC2: remount every mount group `rw` and measure `ST_RDONLY == 0` on each."""
    groups = (document or {}).get("mount_groups")
    if not isinstance(groups, dict):
        raise MigrateError("STORAGE_FENCE_UNPROVABLE", "mount_groups evidence is missing")
    renamed = list((document or {}).get("renamed") or ())
    if renamed and not groups:
        raise MigrateError(
            "STORAGE_FENCE_UNPROVABLE", "mount_groups evidence is empty for renamed groups",
        )
    mounts = sorted(str(key) for key in groups)
    for entry in renamed:
        for field in ("src", "frozen"):
            value = (entry or {}).get(field)
            if not value:
                raise MigrateError(
                    "STORAGE_FENCE_UNPROVABLE", "a renamed group lacks its %s path" % field,
                )
            if _mount_covering(mounts, value) is None:
                raise MigrateError(
                    "STORAGE_FENCE_UNPROVABLE",
                    "mount_groups does not cover the %s path %s" % (field, value),
                )
    results = []
    for mount in mounts:
        remounted = remount_group_rw(mount, system=system, host=host, statvfs=statvfs)
        measured = measure_st_rdonly(mount, statvfs=statvfs)
        if measured != 0:
            raise MigrateError(
                "STORAGE_FENCE_UNPROVABLE", "%s still reports ST_RDONLY after remount,rw" % mount,
            )
        remounted["st_rdonly"] = measured
        results.append(remounted)
    return {
        "mounts": results,
        "count": len(results),
        "st_rdonly_total": sum(int(item["st_rdonly"]) for item in results),
    }


def owner_marker_names(root):
    """The `.mega2-owner-*` markers still present under one restored path."""
    return sorted(path.name for path in Path(str(root)).glob(".mega2-owner-*"))


def _sealed_mode_map(document):
    """Only the persisted `sealed_modes` map counts as recorded evidence."""
    sealed = (document or {}).get("sealed_modes")
    if isinstance(sealed, dict) and sealed:
        return sealed
    return {}


def _require_tree_coverage(frozen, modes):
    """The recorded map must name the root and exactly the captured tree."""
    root = Path(str(frozen))
    if not isinstance(modes, dict) or not modes:
        raise MigrateError("FREEZE_STATE_MODES", "no recorded modes for %s" % frozen)
    if "." not in modes:
        raise MigrateError("FREEZE_STATE_MODES", "the recorded modes for %s lack the root" % frozen)
    expected = set()
    for rel in _tree_relative_paths(root):
        path = root if rel == "." else root / rel
        if stat.S_ISLNK(os.lstat(path).st_mode):
            continue
        expected.add(rel)
    recorded = {str(rel) for rel in modes}
    missing = sorted(expected - recorded)
    extra = sorted(recorded - expected)
    if missing or extra:
        raise MigrateError(
            "FREEZE_STATE_MODES",
            "the recorded modes for %s do not cover the frozen tree: missing=%s extra=%s"
            % (frozen, ",".join(missing) or "0", ",".join(extra) or "0"),
        )


def _completed_posix_restore(renamed):
    """A durably finished POSIX step: every bind is home and still carries its owner markers."""
    restored = []
    for entry in reversed(renamed):
        src, frozen = str(entry["src"]), str(entry["frozen"])
        if os.path.lexists(frozen) or not Path(src).is_dir():
            raise MigrateError("STORAGE_FENCE_UNPROVABLE", "restored bind %s is no longer in place" % src)
        missing = sorted(set(entry.get("owner_markers") or ()) - set(owner_marker_names(src)))
        if missing:
            raise MigrateError("UNFREEZE_OWNER_MARKER_MISSING", "%s lost owner markers: %s" % (src, ",".join(missing)))
        restored.append({"src": src, "frozen": frozen, "owner_markers": list(entry.get("owner_markers") or ()),
                         "resumed": True})
    markers = {item["src"]: owner_marker_names(item["src"]) for item in restored}
    return {
        "posix": [], "rename": {"restored": restored, "reverse": True}, "owner_markers": markers,
        "owner_marker_count": sum(len(names) for names in markers.values()),
        "reverse": True, "events": [], "progress": [item["src"] for item in restored],
    }


def restore_posix_and_renames_after_revoke(document, *, chmod=os.chmod, rename=os.rename,
                                           authority_root=None):
    """AC3-AC5: restore recorded modes, then reverse-rename, keeping freeze-time markers.

    A crash after the reverse rename leaves `frozen` absent and `src` present
    with the freeze-time owner markers. That bind is already restored and is
    not renamed again. An unrelated destination, or a missing marker, is refused.
    """
    renamed = list(document.get("renamed") or [])
    if (document.get("revoke_restore") or {}).get("posix_complete") is True:
        return _completed_posix_restore(renamed)
    sealed_modes = _sealed_mode_map(document)
    missing_modes = [str(entry.get("frozen")) for entry in renamed if str(entry.get("frozen")) not in sealed_modes]
    if missing_modes:
        raise MigrateError(
            "FREEZE_STATE_MODES",
            "sealed_modes missing for frozen groups: %s" % ",".join(missing_modes),
        )
    states = []
    for entry in renamed:
        frozen = str(entry["frozen"])
        if "owner_markers" not in entry:
            raise MigrateError("UNFREEZE_OWNER_MARKER_MISSING", "freeze-time owner_markers missing for %s" % frozen)
        state = _rename_restore_state(entry)
        root = frozen if state == "pending" else str(entry["src"])
        _require_tree_coverage(root, sealed_modes[frozen])
        modes = sealed_modes[frozen]
        for rel in modes:
            path = Path(root) if rel == "." else Path(root) / rel
            if not path.exists():
                raise MigrateError("FREEZE_STATE_MODES", "sealed path is missing: %s" % path)
        states.append(state)
    events = []
    posix = []
    for entry, state in zip(renamed, states):
        frozen = str(entry["frozen"])
        root = frozen if state == "pending" else str(entry["src"])
        restored = restore_posix_modes(root, sealed_modes[frozen], chmod=chmod)
        for rel, mode in sorted(sealed_modes[frozen].items()):
            path = Path(root) if rel == "." else Path(root) / rel
            actual = stat.S_IMODE(os.lstat(path).st_mode)
            if actual != int(mode):
                raise MigrateError(
                    "STORAGE_FENCE_UNPROVABLE",
                    "%s mode %o does not match the recorded %o" % (path, actual, int(mode)),
                )
        posix.append(restored)
        events.append(("posix", root))
    restored = []
    progress = list(((document.get("revoke_restore") or {}).get("renames")) or [])
    for entry, state in zip(reversed(renamed), reversed(states)):
        frozen = str(entry["frozen"])
        src = str(entry["src"])
        if state == "pending":
            rename(frozen, src)
        present = owner_marker_names(src)
        missing = [name for name in entry.get("owner_markers") or () if name not in present]
        if missing:
            raise MigrateError(
                "UNFREEZE_OWNER_MARKER_MISSING",
                "%s lost owner markers after the reverse rename: %s" % (src, ",".join(missing)),
            )
        item = {"src": src, "frozen": frozen, "owner_markers": list(entry.get("owner_markers") or ()),
                "resumed": state == "restored"}
        restored.append(item)
        events.append(("rename", src))
        if src not in progress:
            progress.append(src)
        if authority_root is not None and freeze_state_path(authority_root).is_file():
            document["revoke_restore"] = dict(document.get("revoke_restore") or {}, renames=list(progress))
            write_pre_freeze_state(authority_root, document)
    if authority_root is not None and freeze_state_path(authority_root).is_file():
        # Services restart next and may write here, so the exact tree is proven once.
        document["revoke_restore"] = dict(document.get("revoke_restore") or {}, posix_complete=True)
        write_pre_freeze_state(authority_root, document)
    markers = {item["src"]: owner_marker_names(item["src"]) for item in restored}
    return {
        "posix": posix,
        "rename": {"restored": restored, "reverse": True},
        "owner_markers": markers,
        "owner_marker_count": sum(len(names) for names in markers.values()),
        "reverse": True,
        "events": events,
        "progress": progress,
    }


def _persisted_managed_roles(lock_state, managed_roles):
    persisted = lock_state.get("roles")
    if persisted is None:
        persisted = lock_state.get("managed_roles")
    if managed_roles:
        explicit = managed_role_names(managed_roles)
        if persisted is not None and sorted(str(role) for role in persisted) != sorted(explicit):
            raise MigrateError(
                "EXTERNAL_PG_ROLES_MISSING",
                "explicit managed roles do not match the persisted freeze roles",
            )
        return explicit
    return managed_role_names(persisted or ())


def _require_apply_order_coverage(lock_state):
    order = [str(db) for db in (lock_state.get("apply_order") or ())]
    databases = lock_state.get("databases") or {}
    if not order or not isinstance(databases, dict) or not databases:
        raise MigrateError("EXTERNAL_PG_LOCK_STATE", "external_pg_lock_state lacks apply_order coverage")
    missing = [db for db in databases if str(db) not in set(order)]
    unknown = [db for db in order if db not in databases]
    if missing or unknown:
        raise MigrateError(
            "EXTERNAL_PG_LOCK_STATE",
            "apply_order does not cover the recorded databases: missing=%s unknown=%s"
            % (",".join(missing) or "0", ",".join(unknown) or "0"),
        )
    for db in order:
        entry = databases.get(db)
        if not isinstance(entry, dict) or "orig_managed_db_acl" not in entry:
            raise MigrateError("EXTERNAL_PG_LOCK_STATE", "database %s lacks orig_managed_db_acl" % db)
    return order


def datacl_owner(datacl):
    """The database owner an ACL names: the one grantor nobody else granted to."""
    entries = parse_datacl(datacl) or ()
    granted = {name for name, _grants, grantor in entries if name != grantor}
    roots = {grantor for _name, _grants, grantor in entries} - granted
    return roots.pop() if len(roots) == 1 else None


def datacl_grants(datacl, owner=None):
    """`{grantee: {privilege: grant option}}`, with a NULL ACL expanded to PostgreSQL's default.

    NULL means PUBLIC may connect and create TEMP tables and the owner holds
    everything; it equals `{=Tc/owner,owner=CTc/owner}`.
    """
    entries = parse_datacl(datacl)
    if entries is None:
        default = {"": {"T": False, "c": False}}
        if owner:
            default[owner] = dict(OWNER_DEFAULT_GRANTS)
        return default
    merged = {}
    for name, grants, _grantor in entries:
        held = merged.setdefault(name, {})
        for privilege, option in grants.items():
            held[privilege] = bool(option or held.get(privilege))
    return {name: held for name, held in merged.items() if held}


def effective_datacl_grants(datacl, grantee, owner=None):
    """The PostgreSQL default-aware privileges one grantee holds on a database."""
    return dict(datacl_grants(datacl, owner).get(str(grantee)) or {})


def _direct_connect_grant(datacl, role, owner=None):
    """`(holds CONNECT, CONNECT grant option)` for one grantee of a `datacl`."""
    grants = effective_datacl_grants(datacl, role, owner)
    return "c" in grants, bool(grants.get("c"))


def datacl_restore_mismatch(preimage, actual):
    """Semantic difference between the recorded preimage and the live ACL, or None.

    The one comparison of ordinary unfreeze, revoke and cleanup residue. Every
    grantee counts, the owner included: an owner that lost CONNECT is locked
    out of its own database.
    """
    owner = datacl_owner(actual) or datacl_owner(preimage)
    recorded = datacl_grants(preimage, owner)
    observed = datacl_grants(actual, owner)
    for grantee in sorted(set(recorded) | set(observed)):
        want, have = recorded.get(grantee) or {}, observed.get(grantee) or {}
        if want != have:
            return "grantee %s holds %s, the preimage recorded %s" % (
                grantee or "PUBLIC", sorted(have.items()), sorted(want.items()),
            )
    return None


def _remaining_managed_sessions(pg, databases, roles):
    return list(pg.query(REVOKE_SESSION_SQL, (databases, roles)) or ())


def terminate_managed_pg_sessions(pg, managed_dbs, managed_roles, *, maintenance_db=None,
                                  poll_attempts=None, poll_delay=None, sleep=time.sleep,
                                  probe=None):
    """AC6: only the scoped `pg_terminate_backend` evicts managed database sessions.

    One-argument `pg_terminate_backend` only reports that the signal was sent,
    so the remaining-session query is polled to a bounded deadline before the
    return is refused. `B` is sampled between polls, so a drain that blocks
    still carries concurrent evidence.
    """
    limit = max(1, int(REVOKE_SESSION_POLL_ATTEMPTS if poll_attempts is None else poll_attempts))
    delay = REVOKE_SESSION_POLL_DELAY if poll_delay is None else poll_delay
    databases = [str(db) for db in managed_dbs]
    roles = managed_role_names(managed_roles)
    try:
        drained = br.drain_external_pg_sessions(
            pg, databases, roles, maintenance_db=maintenance_db,
        )
    except br.BackupError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    sql = str(drained.get("sql") or "")
    if sql != br.DRAIN_SQL or "pg_terminate_backend" not in sql or "datname = ANY(%s)" not in sql or "usename = ANY(%s)" not in sql:
        raise MigrateError(
            "EXTERNAL_PG_DRAIN_SCOPE",
            "managed session eviction must stay on the scoped pg_terminate_backend",
        )
    terminated = list(drained.get("terminated") or ())
    if any(flag is not True for flag in terminated):
        raise MigrateError(
            "EXTERNAL_PG_DRAIN_INCOMPLETE",
            "pg_terminate_backend did not evict every managed session",
        )
    remaining = _remaining_managed_sessions(pg, databases, roles)
    polls = 1
    while remaining and polls < limit:
        if probe is not None:
            probe()
        sleep(delay)
        remaining = _remaining_managed_sessions(pg, databases, roles)
        polls += 1
    if remaining:
        raise MigrateError(
            "EXTERNAL_PG_DRAIN_INCOMPLETE",
            "managed sessions remain after pg_terminate_backend",
        )
    return {
        "sql": drained["sql"],
        "terminated": terminated,
        "count": drained["count"],
        "databases": databases,
        "roles": roles,
        "remaining": 0,
        "polls": polls,
    }


def _instance_identity(pg):
    """The `pg_control_system()` identifier that names one PostgreSQL cluster."""
    rows = pg.query(UNRELATED_INSTANCE_SQL, ())
    if not rows or not isinstance(rows[0], dict):
        raise MigrateError("EXTERNAL_PG_INSTANCE_UNKNOWN", "the instance identity is unavailable")
    for key in ("system_identifier", "pg_control_system"):
        value = rows[0].get(key)
        if value not in (None, ""):
            return str(value)
    raise MigrateError("EXTERNAL_PG_INSTANCE_UNKNOWN", "the instance identity is unavailable")


def _fresh_unrelated_token(index):
    """A write token that no earlier probe on this session can satisfy."""
    return "%s-%d-%s" % (UNRELATED_LIVE_TOKEN, int(index), os.urandom(8).hex())


def probe_unrelated_database_b(unrelated_pg, unrelated_db, *, token=None, instance=None):
    """AC8: a connection to `B` on this instance can still read and write."""
    if unrelated_pg is None:
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_MISSING", "unrelated database connection is required")
    marker = str(unrelated_db)
    current = unrelated_pg.query(UNRELATED_CURRENT_DB_SQL, ())
    current_name = ""
    if current and isinstance(current[0], dict):
        current_name = str(current[0].get("db") or current[0].get("current_database") or "")
    if current_name != marker:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "unrelated probe is connected to %s, not %s" % (current_name or "?", marker),
        )
    observed_instance = _instance_identity(unrelated_pg)
    if instance is not None and str(instance) != observed_instance:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "unrelated database %s is on instance %s, not %s" % (marker, observed_instance, instance),
        )
    exists = unrelated_pg.query(UNRELATED_DB_EXISTS_SQL, (marker,))
    if not exists:
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_MISSING", "unrelated database %s is not visible" % marker)
    live = unrelated_pg.query(UNRELATED_LIVE_READ_SQL, ())
    if not live:
        raise MigrateError("EXTERNAL_PG_UNRELATED_DB_READ_FAILED", "unrelated database %s did not answer" % marker)
    write_token = token or _fresh_unrelated_token(1)
    in_session = getattr(unrelated_pg, "query_in_session", None)
    if callable(in_session):
        # A real psql adapter opens one session per call: the TEMP table must be
        # created, written and read back inside the same session.
        rows = in_session(
            [UNRELATED_LIVE_DDL_REPEAT_SQL, bind_sql_params(UNRELATED_LIVE_WRITE_SQL, (write_token,))],
            UNRELATED_LIVE_SELECT_SQL,
        )
    else:
        unrelated_pg.execute(UNRELATED_LIVE_DDL_REPEAT_SQL, ())
        unrelated_pg.execute(UNRELATED_LIVE_WRITE_SQL, (write_token,))
        rows = unrelated_pg.query(UNRELATED_LIVE_SELECT_SQL, ())
    tokens = [str(row.get("token")) for row in rows if isinstance(row, dict)]
    if write_token not in tokens:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED",
            "unrelated database %s did not return the fresh temp write %s" % (marker, write_token),
        )
    return {
        "database": marker,
        "read": True,
        "write": True,
        "rows": len(tokens),
        "token": write_token,
        "instance": observed_instance,
    }


# Seconds between background probes of `B` while the return runs.
UNRELATED_WATCH_INTERVAL = 0.2


class _UnrelatedSampler:
    """Sampling of unrelated database `B` with a fresh write token each time.

    One probe runs per boundary phase and per restored database. Used as a
    context manager it also probes in the background, so an outage that opens
    and closes inside one blocking statement is still recorded.
    """

    def __init__(self, unrelated_pg, unrelated_db, *, instance, limit=None):
        self.pg = unrelated_pg
        self.database = str(unrelated_db)
        self.instance = instance
        self.limit = None if limit is None else max(1, int(limit))
        self.samples = []
        self.errors = []
        self._turn = threading.Lock()
        self._stop = threading.Event()
        self._worker = None

    def __enter__(self):
        """Keep `B` under test while the managed statements run, not only between them."""
        self._worker = threading.Thread(target=self._watch, name="mega2-unrelated-db", daemon=True)
        self._worker.start()
        return self

    def __exit__(self, *_exc):
        self._stop.set()
        self._worker.join()
        return False

    def _watch(self):
        while not self._stop.wait(UNRELATED_WATCH_INTERVAL):
            if self.errors:
                return
            self()

    def __call__(self):
        with self._turn:
            return self._sample()

    def _sample(self):
        if self.limit is not None and len(self.samples) >= self.limit:
            return self.samples[-1] if self.samples else None
        token = _fresh_unrelated_token(len(self.samples) + 1)
        try:
            result = probe_unrelated_database_b(
                self.pg, self.database, token=token, instance=self.instance,
            )
        except MigrateError as exc:
            self.errors.append(exc)
            return None
        self.samples.append(result)
        return result


def restore_external_pg_preimages_continuing(pg, state, *, managed_roles, maintenance_db=None,
                                             unrelated_db=None, unrelated_pg=None, probe=None):
    """Return every reverse-order direct ACL preimage, continuing after one failure.

    Every database is read back independently, so one failed statement, one
    failed readback or one failed `B` probe never hides the databases behind it.
    """
    if getattr(pg, "autocommit", True) is False:
        raise MigrateError(
            "EXTERNAL_PG_RESTORE_INCOMPLETE",
            "reverse ACL restoration continues after a failure only in autocommit",
        )
    order = _require_apply_order_coverage(state)
    maintenance = maintenance_db or state.get("maintenance_db")
    databases = state.get("databases") or {}
    roles = managed_role_names(managed_roles)
    statements = []
    restored = []
    failures = []
    probes = []
    seen_probe_errors = len(getattr(probe, "errors", None) or ())
    for db in reversed(order):
        if maintenance and db == maintenance:
            continue
        entry = databases[db]
        datacl = entry.get("orig_managed_db_acl")
        try:
            frozen = pg.query(REVOKE_DATACL_SQL, (db,))
        except Exception as exc:
            failures.append("%s: datacl read failed before the return: %s" % (db, exc))
            frozen = []
        current = frozen[0].get("datacl") if frozen else None
        if frozen and datacl is None and current is None:
            restored.append(db)
            if probe is not None:
                probes.append(probe())
            continue
        # A NULL preimage does not name the owner; the ACL the freeze materialised does.
        owner = datacl_owner(current)
        public, public_grant = _direct_connect_grant(datacl, "")
        if public:
            statement = "GRANT CONNECT ON DATABASE %s TO PUBLIC" % sql_identifier(db)
            if public_grant:
                statement += " WITH GRANT OPTION"
        else:
            statement = "REVOKE CONNECT ON DATABASE %s FROM PUBLIC" % sql_identifier(db)
        try:
            pg.execute(statement, ())
            statements.append(statement)
        except Exception as exc:
            failures.append("%s/PUBLIC: %s" % (db, exc))
        for role in sorted(roles):
            allowed, grant_option = _direct_connect_grant(datacl, role, owner)
            if allowed:
                role_statement = "GRANT CONNECT ON DATABASE %s TO %s" % (sql_identifier(db), sql_identifier(role))
                if grant_option:
                    role_statement += " WITH GRANT OPTION"
            else:
                role_statement = "REVOKE CONNECT ON DATABASE %s FROM %s" % (sql_identifier(db), sql_identifier(role))
            try:
                pg.execute(role_statement, ())
                statements.append(role_statement)
            except Exception as exc:
                failures.append("%s/%s: %s" % (db, role, exc))
        try:
            rows = pg.query(REVOKE_DATACL_SQL, (db,))
        except Exception as exc:
            failures.append("%s: datacl readback failed: %s" % (db, exc))
        else:
            if not rows:
                failures.append("%s: datacl readback returned no row" % db)
            else:
                mismatch = datacl_restore_mismatch(datacl, rows[0].get("datacl"))
                if mismatch:
                    failures.append("%s: %s" % (db, mismatch))
        restored.append(db)
        if probe is not None:
            probes.append(probe())
    for statement in statements:
        if maintenance and br.statements_touch_database([statement], maintenance):
            raise MigrateError("EXTERNAL_PG_MAINTENANCE_SCOPE", "the PG restore touched the maintenance database")
    probe_errors = list((getattr(probe, "errors", None) or ())[seen_probe_errors:])
    try:
        usable = pg.query(UNRELATED_LIVE_SQL, ())
    except Exception as exc:
        usable = []
        failures.append("session: the autocommit connection is no longer usable: %s" % exc)
    if not usable:
        failures.append("session: the autocommit connection did not answer after the return")
    if failures:
        raise MigrateError(
            "EXTERNAL_PG_RESTORE_INCOMPLETE",
            "reverse ACL restoration continued after failures: %s" % "; ".join(failures),
        )
    if probe_errors:
        first = probe_errors[0]
        raise MigrateError(
            first.code,
            "unrelated database %s was not continuously writable: %s" % (
                unrelated_db, "; ".join("%s: %s" % (item.code, item.message) for item in probe_errors),
            ),
        )
    live = None
    if unrelated_db:
        live = assert_unrelated_database_untouched(pg, unrelated_db, statements)
    return {
        "restored": restored,
        "order": restored,
        "statements": statements,
        "maintenance_untouched": maintenance,
        "unrelated": live,
        "failures": failures,
        "probes": probes,
    }


def return_external_pg_after_revoke(pg, document, *, managed_roles=(), maintenance_db=None,
                                    unrelated_db=None, unrelated_pg=None,
                                    poll_attempts=None, poll_delay=None, sleep=time.sleep,
                                    unrelated_probe_limit=None):
    """AC7/AC8: reverse `apply_order` preimage return keeping unrelated database `B` live."""
    lock_state = document.get("external_pg_lock_state") or {}
    if lock_state.get("no_external_pg") is True:
        if lock_state.get("apply_order") or lock_state.get("databases"):
            raise MigrateError("EXTERNAL_PG_LOCK_STATE", "no_external_pg state still names managed databases")
        return {"skipped": "no_external_pg"}
    order = _require_apply_order_coverage(lock_state)
    roles = _persisted_managed_roles(lock_state, managed_roles)
    maintenance = maintenance_db or lock_state.get("maintenance_db")
    if not unrelated_db or unrelated_pg is None:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "unrelated database B and its own connection are required",
        )
    marker = str(unrelated_db)
    managed = {str(db) for db in order} | {str(db) for db in (lock_state.get("databases") or {})}
    if marker in managed:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "unrelated database %s is one of the managed databases" % marker,
        )
    if maintenance and marker == str(maintenance):
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "unrelated database %s is the maintenance database" % marker,
        )
    managed_instance = _instance_identity(pg)
    unrelated_instance = _instance_identity(unrelated_pg)
    if managed_instance != unrelated_instance:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "unrelated database %s is on instance %s, not %s"
            % (marker, unrelated_instance, managed_instance),
        )
    sampler = _UnrelatedSampler(
        unrelated_pg, marker, instance=unrelated_instance, limit=unrelated_probe_limit,
    )
    if sampler() is None:
        first = sampler.errors[0]
        raise MigrateError(first.code, first.message)
    with sampler:
        terminated = terminate_managed_pg_sessions(
            pg, order, roles, maintenance_db=maintenance, probe=sampler,
            poll_attempts=poll_attempts, poll_delay=poll_delay, sleep=sleep,
        )
        sampler()
        restored = restore_external_pg_preimages_continuing(
            pg, lock_state, managed_roles=roles, maintenance_db=maintenance,
            unrelated_db=marker, unrelated_pg=unrelated_pg, probe=sampler,
        )
        sampler()
    if sampler.errors:
        first = sampler.errors[0]
        raise MigrateError(
            first.code,
            "unrelated database %s was not continuously writable: %s" % (
                marker, "; ".join("%s: %s" % (item.code, item.message) for item in sampler.errors),
            ),
        )
    expected = [db for db in reversed(order) if not (maintenance and db == maintenance)]
    required = max(MIN_UNRELATED_PROBES, UNRELATED_BOUNDARY_PROBES + len(expected))
    if len(sampler.samples) < required:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED",
            "unrelated database %s was sampled %d times, %d are required"
            % (marker, len(sampler.samples), required),
        )
    tokens = [sample["token"] for sample in sampler.samples]
    if len(set(tokens)) != len(tokens):
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_WRITE_FAILED",
            "unrelated database %s was sampled with a reused write token" % marker,
        )
    return {
        "terminated": terminated,
        "restored": restored,
        "unrelated_before": sampler.samples[0] if sampler.samples else None,
        "unrelated_after": sampler.samples[-1] if sampler.samples else None,
        "unrelated_samples": sampler.samples,
        "unrelated_tokens": tokens,
        "instance": unrelated_instance,
    }



MUTATED_LATEST_TOKEN = ":latest"


RESTART_POLICIES = ("no", "always", "on-failure", "unless-stopped")


ROLLBACK_STAGED_PREFIX = ".mega2-verified-rollback-compose-"


def staged_rollback_compose_path(authority_root, tx_id):
    """The verified copy of the rollback compose the rebuild ran from."""
    return Path(str(authority_root)) / ("%s%s.yml" % (ROLLBACK_STAGED_PREFIX, str(tx_id)))


PIN_PUBLICATION_LOCK_NAME = ".mega2-revoke-pin-publication.lock"


def _image_ref_is_qualified(ref):
    text = str(ref or "")
    if not text or MUTATED_LATEST_TOKEN in text or text.startswith("sha256:"):
        return False
    if ":" not in text:
        return False
    name, tag = text.rsplit(":", 1)
    return bool(name) and bool(tag) and "/" not in tag and tag != "latest"


def guarded_revoke_docker_run(docker, argv):
    """Run one docker argv only after refusing `:latest` and unqualified tag destinations."""
    parts = [str(part) for part in argv]
    if any(MUTATED_LATEST_TOKEN in part for part in parts):
        raise MigrateError("SHARED_LATEST_MUTATION", "a revoke rebuild command named :latest: %s" % parts)
    if parts and parts[0] == "tag":
        if len(parts) < 3 or not _image_ref_is_qualified(parts[2]):
            raise MigrateError(
                "SHARED_LATEST_MUTATION",
                "a revoke rebuild tag destination is unqualified or floating: %s" % (parts[2:] or parts),
            )
    return docker.run(parts)


def container_inspect(docker, name):
    """`docker inspect <name>` -> the whole container object, or a refusal."""
    rc, out, err = guarded_revoke_docker_run(docker, ["inspect", name])
    if rc != 0:
        raise MigrateError(
            "ROLLBACK_IMAGE_INSPECT_FAILED", "docker inspect failed for %s: %s" % (name, err.strip()),
        )
    try:
        payload = json.loads(out)
    except (TypeError, ValueError) as exc:
        raise MigrateError("ROLLBACK_IMAGE_INSPECT_FAILED", "%s inspect output is not JSON" % name) from exc
    raw = payload[0] if isinstance(payload, list) else payload
    if not isinstance(raw, dict):
        raise MigrateError("ROLLBACK_IMAGE_INSPECT_FAILED", "%s inspect output is not an object" % name)
    return raw


def container_image_ref(docker, name):
    """`docker inspect <name>` -> the container `.Image` (image id) or a refusal."""
    image = str(container_inspect(docker, name).get("Image") or "")
    if not image:
        raise MigrateError("ROLLBACK_IMAGE_INSPECT_FAILED", "%s reports no .Image" % name)
    return image


def container_runtime(raw):
    """The effective runtime configuration of one inspected container."""
    config = raw.get("Config") or {}
    host = raw.get("HostConfig") or {}
    mounts = []
    for item in raw.get("Mounts") or ():
        mounts.append((
            str(item.get("Source") or ""),
            str(item.get("Destination") or item.get("Target") or ""),
        ))
    for bind in host.get("Binds") or ():
        parts = str(bind).split(":")
        if len(parts) >= 2:
            mounts.append((parts[0], parts[1]))
    return {
        "env": sorted(str(value) for value in (config.get("Env") or ())),
        "cmd": [str(value) for value in (config.get("Cmd") or ())],
        "entrypoint": [str(value) for value in (config.get("Entrypoint") or ())],
        "mounts": sorted(mounts),
        "network_mode": str(host.get("NetworkMode") or ""),
    }


def container_restart_policy(raw):
    """The `--restart=` value that reproduces one inspected restart policy."""
    policy = ((raw.get("HostConfig") or {}).get("RestartPolicy") or {})
    name = str(policy.get("Name") or "")
    count = int(policy.get("MaximumRetryCount") or 0)
    return "%s:%d" % (name, count) if count else name


def require_runtime_match(service, recorded, current):
    """The rebuilt container must keep the freeze-time mounts and runtime settings."""
    for field in ("env", "cmd", "entrypoint", "mounts", "network_mode"):
        if recorded.get(field) != current.get(field):
            raise MigrateError(
                "ROLLBACK_RUNTIME_DRIFT",
                "service %s %s is %r after the rebuild, the frozen container had %r"
                % (service, field, current.get(field), recorded.get(field)),
            )
    return True


def read_compose_bytes(path, *, code="ROLLBACK_COMPOSE_MISSING"):
    """Read one compose file once, refusing a symlink and a non-regular file."""
    target = Path(str(path))
    if target.is_symlink() or not target.is_file():
        raise MigrateError(code, "missing compose file %s" % target.name)
    fd = os.open(str(target), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MigrateError(code, "%s is not a regular file" % target.name)
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            chunks.append(block)
    finally:
        os.close(fd)
    return b"".join(chunks)


def read_rollback_compose_text(path):
    """Read the fixed rollback compose without following a symlink."""
    return read_compose_bytes(path).decode("utf-8")


def parse_rollback_compose_services(text):
    """service -> `{"image": ..., "pull_policy": ...}` for a rollback compose."""
    services = {}
    current = None
    for line in str(text).splitlines():
        stripped = line.rstrip()
        if stripped.startswith("  ") and not stripped.startswith("    ") and stripped.endswith(":"):
            current = stripped.strip()[:-1]
            services[current] = {"image": None, "pull_policy": None}
        elif current is not None and stripped.startswith("    image:"):
            services[current]["image"] = stripped.split(":", 1)[1].strip()
        elif current is not None and stripped.startswith("    pull_policy:"):
            services[current]["pull_policy"] = stripped.split(":", 1)[1].strip()
    return services


def assert_rollback_compose_pinned(path):
    """The fixed rollback compose pins the derived rollback tags with `pull_policy: never`."""
    parsed = parse_rollback_compose_services(read_rollback_compose_text(path))
    if not parsed:
        raise MigrateError("ROLLBACK_SERVICE_SET", "the rollback compose declares no service")
    pinned = {}
    for name, entry in parsed.items():
        image = str(entry.get("image") or "")
        if MUTATED_LATEST_TOKEN in image or not _image_ref_is_qualified(image):
            raise MigrateError(
                "SHARED_LATEST_MUTATION", "service %s rollback image is not a pinned rollback tag" % name,
            )
        if str(entry.get("pull_policy") or "") != "never":
            raise MigrateError(
                "ROLLBACK_PULL_POLICY", "service %s rollback pull_policy must stay never" % name,
            )
        pinned[name] = image
    return pinned


def assert_no_shared_latest_mutation(docker_calls, *, docker=None):
    """AC3: no recorded docker command mutated a shared `:latest` tag."""
    recorded = [list(call) for call in (docker_calls or ())]
    if docker is not None:
        recorded.extend(list(call) for call in (getattr(docker, "calls", None) or ()))
    offenders = [
        call for call in recorded
        if any(MUTATED_LATEST_TOKEN in str(part) for part in call)
    ]
    if offenders:
        raise MigrateError(
            "SHARED_LATEST_MUTATION", "a revoke rebuild command named :latest: %s" % offenders[0],
        )
    return {"calls": len(recorded), "latest_touched": 0}


def _existed_services(document):
    services = document.get("services") or {}
    existed = {}
    for name, snapshot in services.items():
        flag = snapshot.get("existed")
        if flag is not True and flag is not False:
            raise MigrateError("ROLLBACK_SERVICE_SET", "service %s existed flag is not boolean" % name)
        running = snapshot.get("was_running")
        if flag is True and running is not True and running is not False:
            raise MigrateError("ROLLBACK_SERVICE_SET", "service %s was_running flag is not boolean" % name)
        if flag is True:
            existed[name] = snapshot
    if not existed:
        raise MigrateError("ROLLBACK_SERVICE_SET", "no existed service is recorded for the revoke rebuild")
    return existed


def restart_policy_value(service, policy, max_retry_count):
    """The `--restart=` value that restores one recorded `(policy, max_retry_count)` pair."""
    text = str(policy or "")
    if text not in RESTART_POLICIES:
        raise MigrateError("UNFREEZE_RESTART_FAILED", "service %s has no recorded restart policy" % service)
    if isinstance(max_retry_count, bool) or not isinstance(max_retry_count, int) or max_retry_count < 0:
        raise MigrateError(
            "UNFREEZE_RESTART_FAILED",
            "service %s max_retry_count is not a non-negative integer" % service,
        )
    if max_retry_count and text != "on-failure":
        raise MigrateError(
            "UNFREEZE_RESTART_FAILED",
            "service %s records max_retry_count %d for the unbounded policy %s"
            % (service, max_retry_count, text),
        )
    return "%s:%d" % (text, max_retry_count) if max_retry_count else text


def resolve_compose_container_id(docker, *, project, compose_files, service):
    """Exactly one container id for this Compose project, file set and service."""
    argv = ["compose", "-p", str(project)]
    for item in compose_files:
        argv.extend(["-f", str(item)])
    argv.extend(["ps", "-aq", str(service)])
    rc, out, err = guarded_revoke_docker_run(docker, argv)
    if rc != 0:
        raise MigrateError(
            "ROLLBACK_IMAGE_INSPECT_FAILED",
            "compose ps failed for %s: %s" % (service, err.strip()),
        )
    ids = [line.strip() for line in str(out or "").splitlines() if line.strip()]
    if len(ids) != 1:
        raise MigrateError(
            "ROLLBACK_IMAGE_INSPECT_FAILED",
            "compose service %s resolved to %d containers" % (service, len(ids)),
        )
    return ids[0]


def verify_rebuilt_services(docker, document, container_ids):
    """AC1: every rebuilt container id runs exactly the recorded `image_id`."""
    verified = {}
    for name in sorted(container_ids):
        snapshot = (document.get("services") or {}).get(name) or {}
        recorded = str(snapshot.get("image_id") or "")
        if not recorded:
            raise MigrateError("ROLLBACK_IMAGE_MISSING", "service %s has no recorded image_id" % name)
        current = container_image_ref(docker, container_ids[name])
        if current != recorded:
            raise MigrateError(
                "ROLLBACK_IMAGE_DRIFT", "%s .Image is %s, expected %s" % (name, current, recorded),
            )
        verified[name] = {"image_id": recorded, "container_id": container_ids[name], "matched": True}
    return verified


def verify_rendered_compose(rendered_compose, existed):
    """The rendered deployment compose must be the freeze-time one, byte for byte."""
    if not rendered_compose:
        raise MigrateError(
            "ROLLBACK_RENDERED_COMPOSE_MISSING",
            "the rendered deployment compose is required to rebuild the frozen services",
        )
    digest = hashlib.sha256(read_compose_bytes(rendered_compose, code="ROLLBACK_RENDERED_COMPOSE_MISSING")).hexdigest()
    recorded = {str(snapshot.get("rendered_compose_sha256") or "") for snapshot in existed.values()}
    if len(recorded) != 1 or digest not in recorded:
        raise MigrateError(
            "ROLLBACK_RENDERED_COMPOSE_DRIFT",
            "rendered compose digest %s does not match the recorded freeze digest %s"
            % (digest, sorted(recorded)),
        )
    return digest


def stage_verified_rollback_compose(authority_root, tx_id, verified_bytes):
    """Publish the verified rollback bytes as a private sibling Compose file."""
    staged = staged_rollback_compose_path(authority_root, tx_id)
    br.write_private_file(staged, verified_bytes, mode=0o600)
    return staged


def require_staged_rollback_bytes(staged, digest):
    """The staged rollback compose must still hold exactly the verified bytes."""
    current = read_compose_bytes(staged)
    if hashlib.sha256(current).hexdigest() != digest:
        raise MigrateError(
            "ROLLBACK_COMPOSE_MISSING", "the staged rollback compose changed before compose consumed it",
        )
    return current


def acquire_revoke_pin_lock(authority_root):
    """Serialise pin publication with a private `flock(LOCK_EX)` in the authority root."""
    path = Path(str(authority_root)) / PIN_PUBLICATION_LOCK_NAME
    if path.is_symlink():
        raise MigrateError("ROLLBACK_PIN_LOCK", "the pin publication lock must not be a symlink")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise MigrateError("ROLLBACK_PIN_LOCK", "pin publication lock open failed: %s" % exc) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MigrateError("ROLLBACK_PIN_LOCK", "the pin publication lock is not a regular file")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except Exception:
        os.close(fd)
        raise
    return {"path": str(path), "fd": fd}


def release_revoke_pin_lock(handle):
    if not handle or handle.get("fd") is None:
        return
    try:
        fcntl.flock(handle["fd"], fcntl.LOCK_UN)
    finally:
        os.close(handle["fd"])
        handle["fd"] = None


def publish_revoke_pins(docker, authority_root, image_ids, *, project="mega2", run=None):
    """Publish both pin forms completely, rolling the previous state back on failure."""
    runner = run or (lambda argv: guarded_revoke_docker_run(docker, argv))
    override_path = Path(str(authority_root)) / br.PINNED_OVERRIDE_NAME
    previous_override = override_path.read_bytes() if override_path.is_file() else None
    previous_tags = {}
    published = {}
    try:
        for service, image_id in sorted(image_ids.items()):
            tag = br.active_current_tag(project, service)
            rc, out, err = runner(["inspect", "--format", "{{.Id}}", tag])
            previous_tags[tag] = str(out).strip() if rc == 0 and str(out or "").strip() else None
            rc, out, err = runner(["tag", image_id, tag])
            if rc != 0:
                raise MigrateError("ACTIVE_TAG_FAILED", "cannot set %s: %s" % (tag, err.strip()))
            published[service] = tag
        override = br.write_pinned_images_override(authority_root, image_ids, project=project)
        path = Path(str(override.get("path") or ""))
        if not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o600:
            raise MigrateError("ROLLBACK_OVERRIDE_MODE", "pinned-images-override.yml must stay 0600")
        text = path.read_text(encoding="utf-8")
        if MUTATED_LATEST_TOKEN in text or "pull_policy: never" not in text:
            raise MigrateError("ROLLBACK_OVERRIDE_MODE", "pinned-images-override.yml is not a pinned override")
        for service, image_id in sorted(image_ids.items()):
            # The override pins each service to its project-exclusive
            # `mega2-active/...:current` tag, which was just set to image_id.
            if str(image_id) not in text and published.get(service, "") not in text:
                raise MigrateError(
                    "ROLLBACK_OVERRIDE_MODE", "pinned-images-override.yml does not pin %s" % service,
                )
    except Exception:
        for tag, image_id in sorted(previous_tags.items()):
            if image_id is None:
                runner(["rmi", tag])
            else:
                runner(["tag", image_id, tag])
        if previous_override is not None:
            br.write_private_file(override_path, previous_override, mode=0o600)
        elif override_path.exists():
            override_path.unlink()
        raise
    return {"active_tags": published, "override": override}


def _json_runtime(raw):
    return json.loads(json.dumps(container_runtime(raw), sort_keys=True))


def frozen_runtime_proof(docker, authority_root, document, existed):
    """The freeze-time runtime of every service, persisted before Compose replaces a container."""
    recorded = (document.get("revoke_restore") or {}).get("runtime")
    if isinstance(recorded, dict) and set(recorded) == set(existed):
        return recorded
    runtime = {
        name: _json_runtime(container_inspect(docker, snapshot["cid"])) for name, snapshot in sorted(existed.items())
    }
    if freeze_state_path(authority_root).is_file():
        document["revoke_restore"] = dict(document.get("revoke_restore") or {}, runtime=runtime)
        write_pre_freeze_state(authority_root, document)
    return runtime


def rebuild_services_after_revoke(docker, authority_root, document, tx_id, *, project="mega2",
                                  rendered_compose=None, compose_overlays=()):
    """AC1-AC6: verified-compose rebuild, `.Image` and runtime proof, selective start, pin refresh."""
    tx = str(tx_id or "")
    if not tx or "/" in tx or "\\" in tx or tx in (".", "..") or ".." in tx:
        raise MigrateError("ROLLBACK_COMPOSE_MISSING", "rollback tx_id is not a safe name")
    existed = _existed_services(document)
    for name, snapshot in sorted(existed.items()):
        restart_policy_value(name, snapshot.get("restart_policy"), snapshot.get("max_retry_count"))
        if not snapshot.get("image_id") or MUTATED_LATEST_TOKEN in str(snapshot.get("image_id")):
            raise MigrateError("ROLLBACK_IMAGE_MISSING", "service %s has no recorded image_id" % name)
        if not snapshot.get("cid"):
            raise MigrateError("ROLLBACK_IMAGE_MISSING", "service %s has no recorded container id" % name)
    # DL-148: the rendered deployment compose is required and must match the
    # freeze-time digest byte for byte before any rebuild step runs.
    verify_rendered_compose(rendered_compose, existed)
    overlay_paths = [str(item) for item in (compose_overlays or ())]
    for overlay in overlay_paths:
        read_compose_bytes(overlay, code="ROLLBACK_RENDERED_COMPOSE_MISSING")
    path = br.rollback_compose_path(authority_root, tx)
    if path.is_symlink() or not path.is_file():
        raise MigrateError(
            "ROLLBACK_COMPOSE_MISSING", "missing fixed rollback file %s" % path.name,
        )
    pinned = assert_rollback_compose_pinned(path)
    if set(pinned) != set(existed):
        raise MigrateError(
            "ROLLBACK_SERVICE_SET",
            "rollback compose services %s do not match existed services %s"
            % (sorted(pinned), sorted(existed)),
        )
    for name, snapshot in sorted(existed.items()):
        expected = freeze_rollback_tag(tx, name, project)
        recorded_tag = str(snapshot.get("rollback_tag") or expected)
        if recorded_tag != expected or str(pinned.get(name) or "") != expected:
            raise MigrateError(
                "SHARED_LATEST_MUTATION",
                "service %s rollback compose image is not the derived rollback tag" % name,
            )
    rollback_bytes = read_compose_bytes(path)
    rollback_digest = hashlib.sha256(rollback_bytes).hexdigest()
    staged = stage_verified_rollback_compose(authority_root, tx, rollback_bytes)
    compose_files = ([str(rendered_compose)] if rendered_compose is not None else []) + overlay_paths + [str(staged)]
    calls = []

    def run(argv):
        result = guarded_revoke_docker_run(docker, argv)
        calls.append([str(part) for part in argv])
        return result

    def compose_argv(*rest):
        argv = ["compose", "-p", str(project)]
        for item in compose_files:
            argv.extend(["-f", item])
        argv.extend([str(part) for part in rest])
        return argv

    for name, snapshot in sorted(existed.items()):
        rc, out, err = run(["image", "inspect", snapshot["image_id"]])
        if rc != 0:
            raise MigrateError(
                "ROLLBACK_IMAGE_MISSING",
                "local image_id %s for %s is gone; pull %s by digest"
                % (snapshot["image_id"], name, ",".join(snapshot.get("repo_digests") or []) or "repo@sha256:<digest>"),
            )
    frozen_runtime = frozen_runtime_proof(docker, authority_root, document, existed)
    rebuilt = []
    container_ids = {}
    for name, snapshot in sorted(existed.items()):
        tag = freeze_rollback_tag(tx, name, project)
        rc, out, err = run(["image", "inspect", tag])
        if rc != 0:
            rc, out, err = run(["tag", snapshot["image_id"], tag])
            if rc != 0:
                raise MigrateError(
                    "ROLLBACK_TAG_FAILED",
                    "cannot re-tag %s as %s: %s" % (snapshot["image_id"], tag, err.strip()),
                )
        require_staged_rollback_bytes(staged, rollback_digest)
        rc, out, err = run(compose_argv("up", "--no-start", "--no-deps", name))
        if rc != 0:
            raise MigrateError("ROLLBACK_REBUILD_FAILED", "compose rebuild failed for %s: %s" % (name, err.strip()))
        require_staged_rollback_bytes(staged, rollback_digest)
        container_ids[name] = resolve_compose_container_id(
            docker, project=project, compose_files=compose_files, service=name,
        )
        rebuilt.append(name)
    verified = verify_rebuilt_services(docker, document, container_ids)
    for name in sorted(container_ids):
        require_runtime_match(
            name, frozen_runtime[name], _json_runtime(container_inspect(docker, container_ids[name])),
        )
    policies = {}
    for name, snapshot in sorted(existed.items()):
        value = restart_policy_value(
            name, snapshot.get("restart_policy"), snapshot.get("max_retry_count"),
        )
        rc, out, err = run(["update", "--restart=%s" % value, container_ids[name]])
        if rc != 0:
            raise MigrateError(
                "UNFREEZE_RESTART_FAILED",
                "restart policy restore failed for %s: %s" % (name, err.strip()),
            )
        readback = container_restart_policy(container_inspect(docker, container_ids[name]))
        if readback != value:
            raise MigrateError(
                "UNFREEZE_RESTART_FAILED",
                "service %s restart policy read back as %s, expected %s" % (name, readback, value),
            )
        policies[name] = value
    image_ids = pinned_image_ids(document)
    lock = acquire_revoke_pin_lock(authority_root)
    try:
        pins = publish_revoke_pins(docker, authority_root, image_ids, project=project, run=run)
    finally:
        release_revoke_pin_lock(lock)
    override_path = Path(str((pins.get("override") or {}).get("path") or ""))
    if override_path.is_file() and stat.S_IMODE(override_path.stat().st_mode) != 0o600:
        raise MigrateError("SHARED_LATEST_MUTATION", "pinned-images-override.yml must stay 0600")
    started = []
    left_stopped = []
    for name, snapshot in sorted(existed.items()):
        if snapshot.get("was_running") is True:
            rc, out, err = run(["start", container_ids[name]])
            if rc != 0:
                raise MigrateError("UNFREEZE_RESTART_FAILED", "docker start failed for %s: %s" % (name, err.strip()))
            started.append(name)
        else:
            left_stopped.append(name)
    latest = assert_no_shared_latest_mutation(calls, docker=docker)
    return {
        "compose": path.name,
        "staged_compose": staged.name,
        "rendered_compose": str(rendered_compose) if rendered_compose is not None else None,
        "compose_files": [str(item) for item in compose_files],
        "rebuilt": rebuilt,
        "verified": verified,
        "container_ids": container_ids,
        "runtime": {name: frozen_runtime[name] for name in sorted(frozen_runtime)},
        "restart_policies": policies,
        "started": started,
        "left_stopped": left_stopped,
        "active_tags": pins["active_tags"],
        "override": pins["override"],
        "shared_latest_touched": False,
        "latest": latest,
    }



def _readonly_write_refused(exc):
    """True only when the failure is a read-only or privilege refusal."""
    if isinstance(exc, PermissionError):
        return True
    text = ("%s %s" % (type(exc).__name__, exc)).lower()
    needles = (
        "read-only",
        "read only",
        "readonly",
        "permission denied",
        "insufficient privilege",
        "cannot execute",
    )
    return any(needle in text for needle in needles)


STREAM_BOUND = 32 * 1024 * 1024


def bounded_stream_bytes(data, label):
    """Refuse a cipher or archive buffer that is not strictly under 32 MiB."""
    raw = bytes(data)
    if len(raw) >= STREAM_BOUND:
        raise MigrateError(
            "STREAM_BOUND_EXCEEDED",
            "%s is %d bytes; the streaming bound is under %d" % (label, len(raw), STREAM_BOUND),
        )
    return raw


class ExportOutputGuard:
    """AC8: a refused export must leave the export directory byte-for-byte unchanged."""

    def __init__(self, out_dir):
        self.out_dir = Path(str(out_dir))
        self.before = export_destination_state(self.out_dir)

    def discard_new(self):
        removed = 0
        if self.out_dir.is_dir():
            for entry in sorted(self.out_dir.iterdir()):
                if entry.name in self.before:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(str(entry))
                else:
                    entry.unlink()
                removed += 1
        return removed

    def new_entries(self):
        return [name for name in export_destination_state(self.out_dir) if name not in self.before]


BACKUP_MANIFEST_MEMBER = "backup-manifest.json"


def read_backup_manifest(archive_path):
    """AC4: read `backup-manifest.json` out of a verified backup archive."""
    path = Path(str(archive_path))
    try:
        info = os.lstat(str(path))
    except OSError as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "backup archive %s is missing" % path.name) from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MigrateError("DRILL_BACKUP_INVALID", "backup archive %s must be a regular file" % path.name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "backup archive %s is unreadable" % path.name) from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise MigrateError("DRILL_BACKUP_INVALID", "backup archive %s must be a regular file" % path.name)
        with os.fdopen(fd, "rb") as raw:
            fd = None
            with tarfile.open(fileobj=raw, mode="r:*") as archive:
                for member in archive.getmembers():
                    if member.name.lstrip("./") != BACKUP_MANIFEST_MEMBER:
                        continue
                    if member.issym() or member.islnk() or not member.isfile():
                        raise MigrateError("DRILL_BACKUP_INVALID", "backup-manifest.json is not a regular member")
                    if int(member.size) < 0 or int(member.size) >= STREAM_BOUND:
                        raise MigrateError(
                            "DRILL_BACKUP_INVALID",
                            "backup-manifest.json exceeds the streaming bound",
                        )
                    handle = archive.extractfile(member)
                    if handle is None:
                        raise MigrateError("DRILL_BACKUP_INVALID", "backup-manifest.json is not readable")
                    body = handle.read(STREAM_BOUND)
                    if len(body) >= STREAM_BOUND or len(body) != int(member.size):
                        raise MigrateError("DRILL_BACKUP_INVALID", "backup-manifest.json is truncated or oversized")
                    document = json.loads(body.decode("utf-8"))
                    if not isinstance(document, dict):
                        raise MigrateError("DRILL_BACKUP_INVALID", "backup-manifest.json is not an object")
                    return document
    except MigrateError:
        raise
    except (tarfile.TarError, OSError, ValueError, UnicodeDecodeError) as exc:
        raise MigrateError("DRILL_BACKUP_INVALID", "backup archive is unreadable: %s" % exc) from exc
    finally:
        if fd is not None:
            os.close(fd)
    raise MigrateError("DRILL_BACKUP_INVALID", "backup archive carries no %s" % BACKUP_MANIFEST_MEMBER)


def verify_storage_sentinels(probes):
    """Digest every configured cross-storage sentinel driver."""
    digests = {}
    for name, probe in sorted((probes or {}).items()):
        digester = getattr(probe, "digest", None)
        if callable(digester):
            digests[str(name)] = str(digester())
        elif callable(probe):
            digests[str(name)] = str(probe())
        else:
            digests[str(name)] = json.dumps(dict(probe), sort_keys=True, default=str)
    return digests


def assert_storage_sentinels_unchanged(before, after):
    """AC5: every Redis/RustFS/ST_RDONLY sentinel is byte-identical after the attempt."""
    changed = sorted(name for name in sorted(set(before) | set(after)) if before.get(name) != after.get(name))
    if changed:
        raise MigrateError(
            "DRILL_STORAGE_SENTINEL_CHANGED",
            "the source storage changed during the quiesced attempt: %s" % ",".join(changed),
        )
    return {"checked": sorted(before), "changed": 0}


def write_export_member(out_dir, name, payload):
    """Write one `0600` archive member atomically and fsync the export directory."""
    member = str(name)
    if (
        not member
        or member in (".", "..")
        or "/" in member
        or "\\" in member
        or member.startswith(".")
    ):
        raise MigrateError("EXPORT_MEMBER_NAME", "export member name %r is not a plain file" % member)
    if isinstance(payload, (bytes, bytearray)):
        data = bytes(payload)
    else:
        data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    data = bounded_stream_bytes(data, "export member %s" % member)
    directory = Path(str(out_dir))
    directory.mkdir(parents=True, exist_ok=True)
    dest = directory / member
    staged = directory / (".%s.%d.tmp" % (member, os.getpid()))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(staged), flags, EXPORT_MEMBER_MODE)
    try:
        os.fchmod(fd, EXPORT_MEMBER_MODE)
        offset = 0
        view = memoryview(data)
        while offset < len(view):
            written = os.write(fd, view[offset:offset + 1024 * 1024])
            if written <= 0:
                raise MigrateError("EXPORT_MEMBER_WRITE", "short write for export member %s" % member)
            offset += written
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(str(staged))
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(str(staged), str(dest))
    dir_fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return dest


def collect_export_pg_identity(pg, managed_dbs):
    """AC1: the archive identity document carries the `qualified_metadata_family` binding."""
    document = collect_freeze_pg_identity(pg, managed_dbs)
    validate_freeze_pg_identity(document)
    return document


def migrate_entry_for(options):
    """Bare cutover export stays on the legacy export gate; an archive selects cutover export."""
    command = options.get("command")
    if command == "export":
        if options.get("intent") == "drill":
            if "MIGRATE_DRILL_EXPORT_CLI_OPEN" in globals():
                return "migrate export drill"
            return "migrate export"
        archive = options.get("archive")
        if archive is None and options.get("positional"):
            archive = options.get("positional")[0]
        if options.get("intent") == "cutover" and "MIGRATE_CUTOVER_CLI_OPEN" in globals():
            return "migrate export cutover"
        return "migrate export"
    if command == "import":
        return "migrate import drill" if options.get("intent") == "drill" else "migrate import cutover"
    if command == "unfreeze":
        if options.get("revoke_receipt") is not None:
            return "migrate unfreeze revoke-receipt"
        return "migrate unfreeze"
    if command == "authorize-cutover":
        return "migrate authorize-cutover"
    if command == "show-grant-pubkey":
        return "migrate show-grant-pubkey"
    if command == "prepare-target":
        return "migrate prepare-target"
    if command == "revoke-cutover":
        return "migrate revoke-cutover"
    if command == "drill-cleanup":
        return "migrate drill-cleanup"
    if command == "cutover":
        return "migrate cutover"
    return "migrate %s" % command


SHOW_GRANT_PUBKEY_OP = "show_grant_pubkey"


MIGRATE_AUTHORIZE_CUTOVER_ENTRY = "migrate authorize-cutover"


MIGRATE_SHOW_GRANT_PUBKEY_ENTRY = "migrate show-grant-pubkey"


MIGRATE_IMPORT_DRILL_ENTRY = "migrate import drill"


MIGRATE_IMPORT_CUTOVER_ENTRY = "migrate import cutover"


MIGRATE_PREPARE_TARGET_ENTRY = "migrate prepare-target"


MIGRATE_REVOKE_CUTOVER_ENTRY = "migrate revoke-cutover"


GRANT_CLI_ALLOWED_COMMANDS = (
    "export", "unfreeze", "authorize-cutover", "show-grant-pubkey", "import",
    "prepare-target", "revoke-cutover",
)


LSOF_FROZEN_PATTERN = "ftxt"


SMAPS_FLAG_TOKEN = "mw"


PRE_AUTH_CHECKS = (
    "stage2",
    "stage3",
    "unit_dropin",
    "external_pg_quiescence",
    "pg_controldata",
    "tree_digest",
)


def show_grant_pubkey_state(authority_root):
    """The key path and its existence before any `show-grant-pubkey` call."""
    path = grant_key_path(authority_root)
    return {"key_path": str(path), "exists": path.is_file()}


def assert_show_grant_pubkey_dry_run(authority_root, *, before_state, dry_run=True):
    """AC1: `--dry-run` never creates, truncates or chmods the key path."""
    state = show_grant_pubkey_state(authority_root)
    if dry_run and state["exists"] != before_state["exists"]:
        raise MigrateError(
            "GRANT_KEY_DRY_RUN_WRITE", "a --dry-run must not touch the key path",
        )
    return {"dry_run": bool(dry_run), "key_path": state["key_path"],
            "untouched": state["exists"] == before_state["exists"]}


def grant_key_creation_contract(result):
    """AC2/AC3: a freshly created key file records `O_EXCL` and mode `0600`."""
    if not result.get("created"):
        return {"created": False, "exclusive": True, "mode_ok": True}
    mode = int(result.get("mode") or 0)
    return {
        "created": True,
        "exclusive": bool(result.get("exclusive", True)),
        "mode": mode,
        "mode_ok": mode == GRANT_KEY_MODE,
    }


def pre_authorization_checks(checks):
    """AC4: every freeze proof must be green before a grant receipt is signed."""
    missing = [name for name in PRE_AUTH_CHECKS if name not in dict(checks or {})]
    if missing:
        raise MigrateError(
            "GRANT_PRECONDITION_MISSING", "pre-authorization checks missing: %s" % ",".join(missing),
        )
    failed = [name for name in PRE_AUTH_CHECKS if not (checks or {}).get(name)]
    if failed:
        raise MigrateError(
            "GRANT_PRECONDITION_FAILED",
            "a freeze proof failed before signing the cutover grant: %s" % ",".join(failed),
        )
    return {"checked": list(PRE_AUTH_CHECKS), "failed": 0, "signed": True}


def file_sha256_or_none(path):
    target = Path(str(path))
    try:
        info = os.lstat(str(target))
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise MigrateError("FSTAB_ENTRY_CONFLICT", "external fstab %s is not a regular file" % target.name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags)
    try:
        digest = hashlib.sha256()
        while True:
            block = os.read(fd, 65536)
            if not block:
                break
            digest.update(block)
    finally:
        os.close(fd)
    return digest.hexdigest()



_AUTHORIZE_CUTOVER_BASE = authorize_cutover


GRANT_ACTIVE_STATE = "migrated-out"


REVOKE_DROPIN_PHASES = ("frozen", "unlinking", "unlinked", "dir_synced", "reloaded")


def revoke_dropin_phase_trace(document):
    """The persisted `dropin_unfreeze_phase` recorded on the manifest document."""
    return str((((document or {}).get("systemd") or {}).get("dropin_unfreeze_phase")) or "frozen")


def assert_dropin_phase_monotonic(phases):
    """The five states must appear in order with no state visited twice."""
    seen = list(phases)
    for state in seen:
        if state not in REVOKE_DROPIN_PHASES:
            raise MigrateError("UNIT_DROPIN_CONFLICT", "unknown dropin_unfreeze_phase %r" % state)
    indexes = [REVOKE_DROPIN_PHASES.index(state) for state in seen]
    if indexes != sorted(indexes) or len(set(indexes)) != len(indexes):
        raise MigrateError(
            "UNIT_DROPIN_CONFLICT", "dropin_unfreeze_phase moved backwards or repeated: %s" % seen,
        )
    return {"phases": seen, "monotonic": True, "states": len(seen)}


def _rename_restore_state(entry):
    """Classify one bind as pending, already restored, or unsafe to resume."""
    frozen = str(entry["frozen"])
    src = str(entry["src"])
    frozen_present = Path(frozen).exists()
    src_present = os.path.lexists(src)
    expected = [str(name) for name in entry.get("owner_markers") or ()]
    if frozen_present and src_present:
        raise MigrateError("UNFREEZE_RENAME_COLLISION", "the restore target already exists: %s" % src)
    if frozen_present and not src_present:
        present = owner_marker_names(frozen)
        missing = [name for name in expected if name not in present]
        if missing:
            raise MigrateError(
                "UNFREEZE_OWNER_MARKER_MISSING",
                "%s lost owner markers before the reverse rename: %s" % (frozen, ",".join(missing)),
            )
        return "pending"
    if (not frozen_present) and src_present:
        present = owner_marker_names(src)
        missing = [name for name in expected if name not in present]
        if missing:
            raise MigrateError(
                "UNFREEZE_OWNER_MARKER_MISSING",
                "%s is present without the freeze-time owner markers: %s" % (src, ",".join(missing)),
            )
        return "restored"
    raise MigrateError(
        "STORAGE_FENCE_UNPROVABLE",
        "neither the frozen path nor the restore target is present: %s" % frozen,
    )


REVOKE_RECEIPT_REQUIRED_CODE = "REVOKE_RECEIPT_REQUIRED"


REVOKE_RECEIPT_READ_BOUND = 65536


PG_DATACL_SQL = "SELECT datname, datacl FROM pg_database WHERE datname = ANY(%s)"


REVOKE_CLEANUP_SCHEMA = "mega2.revoke-cleanup.v1"


REVOKE_DEPLOYMENT_LOCK_NAME = "revoke-unfreeze.lock"


def load_revoke_receipt(receipt_path):
    """A missing receipt is refused with `REVOKE_RECEIPT_REQUIRED`."""
    if not receipt_path:
        raise MigrateError(
            REVOKE_RECEIPT_REQUIRED_CODE, "migrate unfreeze --revoke-receipt needs a receipt file",
        )
    path = Path(str(receipt_path))
    if path.is_symlink() or not path.is_file():
        raise MigrateError(
            REVOKE_RECEIPT_REQUIRED_CODE, "revoke receipt %s is missing" % path.name,
        )
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise MigrateError(
            REVOKE_RECEIPT_REQUIRED_CODE, "revoke receipt %s is missing" % path.name,
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MigrateError("REVOKE_RECEIPT_INVALID", "revoke receipt is not a regular file")
        if info.st_size > REVOKE_RECEIPT_READ_BOUND:
            raise MigrateError("REVOKE_RECEIPT_INVALID", "revoke receipt exceeds the read bound")
        chunks = []
        total = 0
        while True:
            block = os.read(fd, 4096)
            if not block:
                break
            total += len(block)
            if total > REVOKE_RECEIPT_READ_BOUND:
                raise MigrateError("REVOKE_RECEIPT_INVALID", "revoke receipt exceeds the read bound")
            chunks.append(block)
    finally:
        os.close(fd)
    try:
        document = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MigrateError("REVOKE_RECEIPT_INVALID", "revoke receipt is unreadable: %s" % exc) from exc
    if not isinstance(document, dict):
        raise MigrateError("REVOKE_RECEIPT_INVALID", "revoke receipt is not a JSON object")
    return document


def revoke_resume_authority(manifest_path, authority_root, supplied_revoke_commit, *, docker=None):
    """`inspect_local_write_authority(manifest, "migrate_unfreeze_revoke", read_only=True)`."""
    info = mf.inspect_local_write_authority(
        manifest_path,
        MIGRATE_UNFREEZE_REVOKE_OP,
        read_only=True,
        authority_root=authority_root,
        supplied_revoke_commit=str(supplied_revoke_commit),
        docker=docker,
    )
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(
            error.get("code") or "AUTHORITY_STATE_BLOCKED",
            error.get("message") or "write authority refused migrate_unfreeze_revoke",
        )
    return info


def external_pg_preimage_residue(pg, document, *, maintenance_db=None):
    """Managed databases whose `datacl` still differs from the frozen preimage."""
    lock_state = (document or {}).get("external_pg_lock_state") or {}
    databases = lock_state.get("databases") or {}
    maintenance = maintenance_db or lock_state.get("maintenance_db")
    names = sorted(db for db in databases if db != maintenance)
    if not names:
        return {"databases": [], "unreturned": [], "residue": 0}
    rows = list(pg.query(PG_DATACL_SQL, (names,)) or ())
    current = {str(row.get("datname")): row.get("datacl") for row in rows}
    unreturned = []
    for name in names:
        original = (databases.get(name) or {}).get("orig_managed_db_acl")
        if name not in current or datacl_restore_mismatch(original, current.get(name)):
            unreturned.append(name)
    return {"databases": names, "unreturned": unreturned, "residue": len(unreturned)}


def rebuilt_container_residue(docker, document, *, authority_root=None, tx_id=None, project="mega2"):
    """Services whose Compose container `.Image` does not match the recorded `image_id`."""
    incomplete = []
    services = document.get("services") or {}
    compose_path = None
    if authority_root is not None and tx_id:
        compose_path = br.rollback_compose_path(authority_root, tx_id)
    for name, snapshot in sorted(services.items()):
        if not snapshot.get("existed"):
            continue
        recorded = str(snapshot.get("image_id") or "")
        target = name
        if compose_path is not None and Path(compose_path).is_file():
            try:
                target = resolve_compose_container_id(
                    docker, project=project, compose_files=[str(compose_path)], service=name,
                )
            except MigrateError:
                incomplete.append(name)
                continue
        else:
            # Cleanup removes the rollback file first; Compose's own labels still name the container.
            rc, out, _err = docker.run([
                "ps", "-aq", "--no-trunc", "--filter", "label=com.docker.compose.project=%s" % project,
                "--filter", "label=com.docker.compose.service=%s" % name,
                "--filter", "label=com.docker.compose.oneoff=False",
            ])
            ids = str(out or "").split()
            if rc != 0 or len(ids) != 1:
                incomplete.append(name)
                continue
            target = ids[0]
        rc, out, err = docker.run(["inspect", target])
        if rc != 0:
            incomplete.append(name)
            continue
        try:
            payload = json.loads(out)
        except (TypeError, ValueError):
            incomplete.append(name)
            continue
        raw = payload[0] if isinstance(payload, list) else payload
        if not isinstance(raw, dict) or str(raw.get("Image") or "") != recorded:
            incomplete.append(name)
    return {"services": sorted(services), "incomplete": incomplete, "residue": len(incomplete)}


def revoke_fence_residue(authority_root, document, tx_id):
    """Leftover `pre_freeze_state.json` plus leftover `rollback-compose-<tx_id>.yml`."""
    state = freeze_state_path(authority_root)
    compose = br.rollback_compose_path(authority_root, tx_id)
    staged = staged_rollback_compose_path(authority_root, tx_id)
    residue = {
        "staged_rollback_compose": int(staged.is_symlink() or staged.exists()),
        "pre_freeze_state": int(state.is_symlink() or state.exists()),
        "rollback_compose": int(compose.is_symlink() or compose.exists()),
    }
    return {"residue": residue, "total": sum(residue.values())}


def revoke_cleanup_journal_path(authority_root, tx_id):
    return Path(str(authority_root)) / ("revoke-cleanup-%s.json" % tx_id)


def write_revoke_cleanup_journal(authority_root, journal):
    path = revoke_cleanup_journal_path(authority_root, journal["tx_id"])
    payload = json.dumps(journal, indent=2, sort_keys=True) + "\n"
    br.write_private_file(path, payload, mode=0o600)
    return path


def read_revoke_cleanup_journal(authority_root, tx_id):
    path = revoke_cleanup_journal_path(authority_root, tx_id)
    if not path.is_file() or path.is_symlink():
        return None
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema") != REVOKE_CLEANUP_SCHEMA:
        raise MigrateError("UNFREEZE_RESIDUE", "revoke cleanup journal is not usable")
    return document


def revoke_recovery_evidence(freeze_doc):
    """What a cleanup resume needs to prove the recovery again once `pre_freeze_state.json` is gone."""
    return {
        "services": {
            name: {"existed": bool(item.get("existed")), "image_id": item.get("image_id")}
            for name, item in (freeze_doc.get("services") or {}).items()
        },
        "external_pg_lock_state": freeze_doc.get("external_pg_lock_state") or {},
    }


def assert_revoke_recovery_live(docker, pg, evidence, *, authority_root, tx_id, project, maintenance_db=None):
    """Measure both recovery invariants now: every PG preimage and every rebuilt image."""
    if not isinstance(evidence, dict) or not isinstance(evidence.get("services"), dict):
        raise MigrateError("UNFREEZE_RESIDUE", "the cleanup journal carries no recovery evidence to recheck")
    lock_state = evidence.get("external_pg_lock_state") or {}
    if lock_state.get("databases") and pg is None:
        raise MigrateError("EXTERNAL_PG_UNREACHABLE", "the cleanup needs PostgreSQL to recheck the returned ACLs")
    returned = external_pg_preimage_residue(pg, evidence, maintenance_db=maintenance_db)
    rebuilt = rebuilt_container_residue(
        docker, evidence, authority_root=authority_root, tx_id=tx_id, project=project,
    )
    if returned["residue"] or rebuilt["residue"]:
        raise MigrateError(
            "UNFREEZE_RESIDUE",
            "revoke_unfreezing roll-forward left pg=%d rebuild=%d unfinished: %s" % (
                returned["residue"], rebuilt["residue"],
                ",".join(returned["unreturned"] + rebuilt["incomplete"]),
            ),
        )
    return returned, rebuilt


def _rollback_tag_absent(err):
    text = str(err or "").lower()
    return "no such image" in text or "not found" in text


def cleanup_revoke_residue(docker, authority_root, document, tx_id, *, journal=None):
    """Idempotent fence cleanup. Already-absent tags and files are success."""
    removed = {"rollback_tags": [], "rollback_compose": False, "pre_freeze_state": False,
               "storage_fence_verified": False}
    tags = dict((document or {}).get("rollback_tags") or {})
    if journal and journal.get("rollback_tags"):
        tags.update(journal.get("rollback_tags") or {})
    if not tags:
        for name, snapshot in sorted(((document or {}).get("services") or {}).items()):
            if snapshot.get("existed"):
                tags[name] = snapshot.get("rollback_tag") or freeze_rollback_tag(tx_id, name, _frozen_project(document))
    for name, tag in sorted(tags.items()):
        if not tag:
            continue
        rc, out, err = docker.run(["image", "rm", tag])
        if rc != 0 and not _rollback_tag_absent(err):
            present, _out, _err = docker.run(["image", "inspect", tag])
            if present == 0:
                raise MigrateError(
                    "ROLLBACK_TAG_CLEANUP_FAILED", "cannot drop rollback tag %s: %s" % (tag, err.strip()),
                )
        removed["rollback_tags"].append(tag)
    compose = br.rollback_compose_path(authority_root, tx_id)
    if compose.exists() or compose.is_symlink():
        if compose.is_symlink():
            raise MigrateError("ROLLBACK_COMPOSE_MISSING", "rollback compose must not be a symlink")
        compose.unlink()
        removed["rollback_compose"] = True
    staged = staged_rollback_compose_path(authority_root, tx_id)
    if staged.exists() or staged.is_symlink():
        staged.unlink()
        removed["staged_rollback_compose"] = True
    proof = Path(str(authority_root)) / STORAGE_FENCE_VERIFIED_NAME
    if proof.exists() or proof.is_symlink():
        proof.unlink()
        removed["storage_fence_verified"] = True
    state = freeze_state_path(authority_root)
    if state.exists() or state.is_symlink():
        if state.is_symlink():
            raise MigrateError("FREEZE_STATE_MISSING", "pre_freeze_state must not be a symlink")
        state.unlink()
        removed["pre_freeze_state"] = True
    return removed


def _manifest_revoke_tx(document):
    block = (document or {}).get("revoke_unfreezing")
    if isinstance(block, dict) and block.get("tx_id"):
        return str(block.get("tx_id"))
    intent = (document or {}).get("freeze_intent")
    if isinstance(intent, dict) and intent.get("tx_id"):
        return str(intent.get("tx_id"))
    return ""


def _bind_revoke_transaction(document, freeze_doc, tx_id):
    expected = str(tx_id or "")
    if not expected:
        raise MigrateError("UNFREEZE_RESIDUE", "revoke transaction id is missing")
    manifest_tx = _manifest_revoke_tx(document)
    freeze_tx = str((freeze_doc or {}).get("tx_id") or "")
    intent = (document or {}).get("freeze_intent") or {}
    intent_tx = str(intent.get("tx_id") or "") if isinstance(intent, dict) else ""
    grant = (document or {}).get("active_grant") or {}
    grant_seq = grant.get("freeze_seq") if isinstance(grant, dict) else None
    freeze_seq = (freeze_doc or {}).get("freeze_seq")
    intent_seq = intent.get("freeze_seq") if isinstance(intent, dict) else None
    if manifest_tx and manifest_tx != expected:
        raise MigrateError(
            "AUTHORITY_STATE_BLOCKED",
            "manifest revoke_unfreezing.tx_id %s does not match %s" % (manifest_tx, expected),
        )
    if freeze_tx and freeze_tx != expected:
        raise MigrateError("UNFREEZE_RESIDUE", "pre_freeze_state tx_id does not match the revoke transaction")
    if intent_tx and intent_tx != expected:
        raise MigrateError(
            "AUTHORITY_STATE_BLOCKED",
            "freeze_intent.tx_id %s does not match %s" % (intent_tx, expected),
        )
    if grant_seq is not None and freeze_seq is not None and int(grant_seq) != int(freeze_seq):
        raise MigrateError("AUTHORITY_STATE_BLOCKED", "freeze_seq does not match the active grant")
    if intent_seq is not None and freeze_seq is not None and int(intent_seq) != int(freeze_seq):
        raise MigrateError("AUTHORITY_STATE_BLOCKED", "freeze_seq does not match freeze_intent")
    return expected


def _changes_host_storage(freeze_doc):
    """True when the revoke must edit fstab, systemd or LVM state shared by every project."""
    return bool((freeze_doc.get("fstab") or {}).get("path") or freeze_dropin_records(freeze_doc)
                or lvm_volumes(freeze_doc))


def _preflight_revoke(authority_root, freeze_doc, *, pg, managed_roles, maintenance_db, unrelated_db,
                      unrelated_pg, host_lock_path, open_fn):
    """Refuse an unusable revoke before the manifest, the host or PostgreSQL changes."""
    if _changes_host_storage(freeze_doc):
        # One lock serves every project on this host; there is no private fallback.
        release_host_lock(acquire_host_lock(host_lock_path, open_fn=open_fn))
    plan_external_pg_recovery(
        pg, freeze_doc, managed_roles, maintenance_db=maintenance_db,
        unrelated_db=unrelated_db, unrelated_pg=unrelated_pg,
    )


def _finish_committed_revoke(manifest_path, authority_root, receipt_commit, tx_id, *, dir_sync=None):
    """Remove the journal of a revoke whose manifest commit already landed, else return `None`."""
    document = mf.load_manifest(manifest_path) or {}
    if str(document.get("challenge_state") or "clean") != "clean" or mf.pending_sync(manifest_path):
        return None
    journal = read_revoke_cleanup_journal(authority_root, tx_id)
    if (journal is None or journal.get("phase") != "cleaned"
            or str(journal.get("consumed_revoke_commit") or "") != receipt_commit
            or journal.get("generation") != mf.current_generation(document)
            or mf.revoke_completion_residue_total(document)
            or revoke_fence_residue(authority_root, {}, tx_id)["total"]):
        return None
    resign_unfrozen_artifact(manifest_path, journal)
    revoke_cleanup_journal_path(authority_root, tx_id).unlink()
    _sync_authority_dir(authority_root, dir_sync)
    return {
        "ok": True, "tx_id": tx_id, "resumed": True, "consumed_revoke_commit": receipt_commit,
        "generation": mf.current_generation(document), "bumped": False, "challenge_state": "clean",
        "steps": {"journal_removed": True}, "shared_latest_touched": False,
    }


def complete_revoke_unfreezing(
    *,
    manifest_path,
    authority_root,
    receipt,
    tx_id,
    docker,
    pg,
    host,
    system="Linux",
    managed_roles=(),
    maintenance_db=None,
    unrelated_db=None,
    unrelated_pg=None,
    project="mega2",
    dir_sync=None,
    statvfs=os.statvfs,
    fsync_dir=mf.fsync_dir,
    host_lock_path=None,
    open_fn=os.open,
    chmod=os.chmod,
    rendered_compose=None,
    lock_env=None,
):
    """The crash-safe `revoke_unfreezing` resume and completion.

    From `migrated-out` the receipt advances the manifest once; from
    `revoke_unfreezing` the supplied receipt must equal
    `consumed_revoke_commit` and no generation bump happens again.
    """
    receipt_commit = revoke_receipt_commit(receipt)
    lock_path = Path(str(authority_root)) / REVOKE_DEPLOYMENT_LOCK_NAME
    # The same state-root locks every other writer holds, taken before any reconciliation.
    locks = _hold_revoke_locks(mf.load_manifest(manifest_path), authority_root, env=lock_env)
    try:
        deployment_lock = acquire_host_lock(lock_path, open_fn=open_fn)
    except BaseException:
        upd.release_all_state_roots(locks)
        raise
    try:
        _assert_revoke_project(mf.load_manifest(manifest_path), locks)
        finished = _finish_committed_revoke(
            manifest_path, authority_root, receipt_commit, tx_id, dir_sync=dir_sync,
        )
        if finished is not None:
            return finished
        return _complete_revoke_unfreezing_locked(
            manifest_path=manifest_path,
            authority_root=authority_root,
            receipt=receipt,
            receipt_commit=receipt_commit,
            tx_id=tx_id,
            docker=docker,
            pg=pg,
            host=host,
            system=system,
            managed_roles=managed_roles,
            maintenance_db=maintenance_db,
            unrelated_db=unrelated_db,
            unrelated_pg=unrelated_pg,
            project=project,
            dir_sync=dir_sync,
            statvfs=statvfs,
            fsync_dir=fsync_dir,
            host_lock_path=str(host_lock_path or HOST_FSTAB_LOCK_PATH),
            open_fn=open_fn,
            chmod=chmod,
            rendered_compose=rendered_compose,
        )
    finally:
        release_host_lock(deployment_lock)
        upd.release_all_state_roots(locks)


def _complete_revoke_unfreezing_locked(
    *,
    manifest_path,
    authority_root,
    receipt,
    receipt_commit,
    tx_id,
    docker,
    pg,
    host,
    system,
    managed_roles,
    maintenance_db,
    unrelated_db,
    unrelated_pg,
    project,
    dir_sync,
    statvfs,
    fsync_dir,
    host_lock_path,
    open_fn,
    chmod,
    rendered_compose=None,
):
    try:
        authority = revoke_resume_authority(manifest_path, authority_root, receipt_commit, docker=docker)
    except MigrateError as exc:
        if exc.code != "MANIFEST_DIR_SYNC_REQUIRED":
            raise
        mf.sync_manifest_durable(manifest_path, dir_sync=dir_sync)
        authority = revoke_resume_authority(manifest_path, authority_root, receipt_commit, docker=docker)
    document = mf.load_manifest(manifest_path)
    state = str(document.get("challenge_state") or "clean")
    resumed = False
    journal = read_revoke_cleanup_journal(authority_root, tx_id)
    if journal is None and freeze_state_path(authority_root).is_file():
        planned = read_pre_freeze_state(authority_root)
        _bind_revoke_transaction(document, planned, tx_id)
        planned_lock = planned.get("external_pg_lock_state") or {}
        unrelated_db = unrelated_db or planned_lock.get("unrelated_db") or planned.get("unrelated_db")
        _preflight_revoke(
            authority_root, planned, pg=pg, managed_roles=_persisted_managed_roles(planned_lock, managed_roles)
            if planned_lock.get("no_external_pg") is not True else (),
            maintenance_db=maintenance_db or planned_lock.get("maintenance_db"), unrelated_db=unrelated_db,
            unrelated_pg=unrelated_pg, host_lock_path=host_lock_path, open_fn=open_fn,
        )
    if state == REVOKE_UNFREEZING_STATE:
        if str(document.get("consumed_revoke_commit") or "") != receipt_commit:
            raise MigrateError(
                "REVOKE_RECEIPT_MISMATCH",
                "consumed_revoke_commit does not match the supplied revoke receipt",
            )
        mf.sync_manifest_durable(manifest_path, dir_sync=dir_sync)
        document = mf.load_manifest(manifest_path)
        resumed = True
    elif state == GRANT_ACTIVE_STATE:
        verify_revoke_receipt(receipt, document)
        mf.commit_revoke_unfreezing(
            manifest_path,
            document,
            consumed_revoke_commit=receipt_commit,
            tx_id=tx_id,
            dir_sync=dir_sync,
        )
        document = mf.load_manifest(manifest_path)
    else:
        raise MigrateError(
            "AUTHORITY_STATE_BLOCKED",
            "challenge_state=%s has no revoke_unfreezing roll-forward" % state,
        )
    generation_before = mf.current_generation(document)
    grant = document.get("active_grant") if isinstance(document.get("active_grant"), dict) else {}
    grant_tx_id = str(grant.get("grant_tx_id") or "")
    journal = read_revoke_cleanup_journal(authority_root, tx_id)
    freeze_doc = None
    if freeze_state_path(authority_root).is_file():
        freeze_doc = read_pre_freeze_state(authority_root)
    journal_ready = (
        isinstance(journal, dict)
        and str(journal.get("schema") or "") == REVOKE_CLEANUP_SCHEMA
        and str(journal.get("tx_id") or "") == str(tx_id)
        and str(journal.get("consumed_revoke_commit") or "") == receipt_commit
        and int(journal.get("generation") or -1) == int(generation_before)
        and str(journal.get("phase") or "") in ("verified", "cleaned")
    )
    if journal is not None and not journal_ready:
        raise MigrateError(
            "REVOKE_RECEIPT_MISMATCH",
            "cleanup journal does not match the supplied revoke receipt",
        )
    if freeze_doc is None and not journal_ready:
        raise MigrateError("FREEZE_STATE_MISSING", "no %s under the authority root" % FREEZE_STATE_NAME)
    _bind_revoke_transaction(document, freeze_doc or journal, tx_id)
    if unrelated_db is None:
        lock_state = ((freeze_doc or {}).get("external_pg_lock_state") or {})
        unrelated_db = lock_state.get("unrelated_db") or (freeze_doc or {}).get("unrelated_db")
    steps = {}
    if not journal_ready:
        steps["lvm"] = restore_lvm_after_revoke(freeze_doc, host=host)
        steps["fstab"] = restore_fstab_after_revoke(
            freeze_doc, host=host, host_lock_path=host_lock_path, open_fn=open_fn, fsync_dir=fsync_dir,
            system=system,
        )
        steps["dropin"] = cleanup_dropin_after_revoke(
            freeze_doc,
            authority_root=authority_root,
            host=host,
            host_lock_path=host_lock_path,
            open_fn=open_fn,
            dir_sync=dir_sync,
            fsync_dir=fsync_dir,
            manifest_path=manifest_path,
            consumed_revoke_commit=receipt_commit,
        )
        steps["remount"] = remount_groups_after_revoke(
            freeze_doc, system=system, host=host, statvfs=statvfs,
        )
        steps["posix"] = restore_posix_and_renames_after_revoke(
            freeze_doc, chmod=chmod, authority_root=authority_root,
        )
        steps["pg"] = return_external_pg_after_revoke(
            pg,
            freeze_doc,
            managed_roles=managed_roles,
            maintenance_db=maintenance_db,
            unrelated_db=unrelated_db,
            unrelated_pg=unrelated_pg,
        )
        steps["services"] = rebuild_services_after_revoke(
            docker, authority_root, freeze_doc, tx_id, project=project,
            rendered_compose=rendered_compose,
        )
        evidence = revoke_recovery_evidence(freeze_doc)
        steps["pg_preimage_residue"], steps["rebuild_residue"] = assert_revoke_recovery_live(
            docker, pg, evidence, authority_root=authority_root, tx_id=tx_id, project=project,
            maintenance_db=maintenance_db,
        )
        journal = {
            "schema": REVOKE_CLEANUP_SCHEMA,
            "tx_id": str(tx_id),
            "consumed_revoke_commit": receipt_commit,
            "generation": generation_before,
            "grant_tx_id": grant_tx_id,
            "rollback_tags": dict(freeze_doc.get("rollback_tags") or {}),
            "authority_artifact": freeze_doc.get("authority_artifact"),
            "evidence": evidence,
            "phase": "verified",
        }
        write_revoke_cleanup_journal(authority_root, journal)
    else:
        # The checkpoint proves the past; both invariants are measured again before
        # the last rollback material goes and the manifest turns clean.
        steps["pg_preimage_residue"], steps["rebuild_residue"] = assert_revoke_recovery_live(
            docker, pg, revoke_recovery_evidence(freeze_doc) if freeze_doc else journal.get("evidence"),
            authority_root=authority_root, tx_id=tx_id, project=project, maintenance_db=maintenance_db,
        )
        steps["cleanup_resumed"] = True
    steps["cleanup"] = cleanup_revoke_residue(
        docker, authority_root, freeze_doc or journal, tx_id, journal=journal,
    )
    journal["phase"] = "cleaned"
    write_revoke_cleanup_journal(authority_root, journal)
    steps["residue"] = revoke_fence_residue(authority_root, freeze_doc or {}, tx_id)
    if steps["residue"]["total"]:
        raise MigrateError(
            "UNFREEZE_RESIDUE", "freeze residue remains after the revoke unfreeze: %s" % steps["residue"],
        )
    live = mf.load_manifest(manifest_path)
    converged = mf.commit_revoke_complete(
        manifest_path,
        live,
        consumed_revoke_commit=receipt_commit,
        tx_id=tx_id,
        generation=generation_before,
        grant_tx_id=grant_tx_id or None,
        dir_sync=dir_sync,
    )
    if converged["generation"] != generation_before:
        raise MigrateError(
            "GENERATION_DOUBLE_BUMP",
            "revoke_unfreezing roll-forward bumped generation %d -> %d"
            % (generation_before, converged["generation"]),
        )
    steps["authority_artifact"] = resign_unfrozen_artifact(manifest_path, journal)
    journal_path = revoke_cleanup_journal_path(authority_root, tx_id)
    if journal_path.exists():
        journal_path.unlink()
    steps["generation"] = converged["generation"]
    steps["bumped"] = False
    steps["resumed"] = resumed
    steps["completion_residue"] = mf.revoke_completion_residue_total(converged["document"])
    if steps["completion_residue"]:
        raise MigrateError("UNFREEZE_RESIDUE", "the manifest still carries revoke fences")
    clean = mf.inspect_local_write_authority(
        manifest_path, "deploy", read_only=True, authority_root=authority_root, docker=docker,
    )
    steps["clean_authority"] = bool(clean.get("allowed"))
    if not steps["clean_authority"]:
        error = clean.get("error") or {}
        raise MigrateError(
            error.get("code") or "AUTHORITY_STATE_BLOCKED",
            error.get("message") or "revoke completion did not restore write authority",
        )
    return {
        "ok": True,
        "tx_id": tx_id,
        "resumed": resumed,
        "consumed_revoke_commit": receipt_commit,
        "generation": converged["generation"],
        "bumped": False,
        "challenge_state": "clean",
        "authority": {"op": authority["op"], "state": authority["state"], "allowed": True},
        "steps": steps,
        "shared_latest_touched": False,
    }


class HostCommandDriver:
    """Production host adapter: one argv in, `(rc, stdout, stderr)` out."""

    def run(self, argv):
        proc = subprocess.run(
            [str(part) for part in argv],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        return proc.returncode, proc.stdout, proc.stderr


class DockerListDriver:
    """Adapt `manifest.DockerClient.run(*args)` to the migrate `run(argv)` contract."""

    def __init__(self, client=None):
        self.client = client or mf.DockerClient()

    def run(self, *argv):
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = argv[0]
        return self.client.run(*[str(part) for part in argv])


def _sql_literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "ARRAY[%s]" % ",".join(_sql_literal(item) for item in value)
    text = str(value).replace("'", "''")
    return "'%s'" % text


def bind_sql_params(sql, params):
    bound = str(sql)
    for value in params or ():
        bound = bound.replace("%s", _sql_literal(value), 1)
    return bound


def resolve_revoke_authority_root(project="mega2", env=None):
    environment = os.environ if env is None else env
    deploy_dir = environment.get("MEGA2_DEPLOY_DIR") or str(Path.home() / ".mega2")
    return Path(deploy_dir) / "secrets" / str(project or "mega2")


def resolve_revoke_pg_dsn(env=None):
    environment = os.environ if env is None else env
    for key in ("MEGA2_PG_DSN", "DATABASE_ADMIN_URL", "MEGA2_EXTERNAL_ADMIN_URL"):
        value = str(environment.get(key) or "").strip()
        if value:
            return value
    return ""


def production_revoke_drivers(*, receipt, env=None, project=None):
    """Wire the host, Docker and PostgreSQL drivers for the opened revoke CLI."""
    environment = os.environ if env is None else env
    project_name = str(project or environment.get("MEGA2_PROJECT") or "mega2")
    authority_root = resolve_revoke_authority_root(project_name, env=environment)
    manifest_path = authority_root / "deployment-manifest.json"
    if not manifest_path.is_file():
        raise MigrateError("MANIFEST_MISSING", "no deployment-manifest.json under %s" % authority_root)
    document = mf.load_manifest(manifest_path)
    freeze_doc = None
    if freeze_state_path(authority_root).is_file():
        freeze_doc = read_pre_freeze_state(authority_root)
    tx_id = ""
    if freeze_doc is not None:
        tx_id = str(freeze_doc.get("tx_id") or "")
    if not tx_id:
        tx_id = _manifest_revoke_tx(document)
    if not tx_id:
        journal_guess = None
        for path in sorted(Path(authority_root).glob("revoke-cleanup-*.json")):
            journal_guess = path.name[len("revoke-cleanup-"):-len(".json")]
            break
        tx_id = str(journal_guess or "")
    if not tx_id:
        raise MigrateError("UNFREEZE_RESIDUE", "revoke transaction id is missing")
    dsn = resolve_revoke_pg_dsn(environment)
    recorded = freeze_doc
    if recorded is None and str(document.get("challenge_state") or "clean") != "clean":
        # A cleanup-only resume rechecks the returned ACLs from the journal's evidence.
        recorded = (read_revoke_cleanup_journal(authority_root, tx_id) or {}).get("evidence")
    # A freeze without external PostgreSQL, and a committed revoke, need no session.
    needs_pg = recorded is not None and (
        (recorded.get("external_pg_lock_state") or {}).get("no_external_pg") is not True
    )
    if needs_pg and not dsn:
        raise MigrateError("EXTERNAL_PG_UNREACHABLE", "no PostgreSQL DSN is configured for revoke unfreeze")
    lock_state = (recorded or {}).get("external_pg_lock_state") or {}
    unrelated = (
        environment.get("MEGA2_UNRELATED_DB")
        or lock_state.get("unrelated_db")
        or (freeze_doc or {}).get("unrelated_db")
    )
    maintenance = lock_state.get("maintenance_db") or "postgres"
    roles = lock_state.get("roles") or lock_state.get("managed_roles") or ()
    pg = PsqlPg(dsn, database=maintenance) if needs_pg else None
    unrelated_pg = PsqlPg(dsn, database=str(unrelated)) if needs_pg and unrelated else None
    return {
        "manifest_path": manifest_path,
        "authority_root": authority_root,
        "receipt": receipt,
        "tx_id": tx_id,
        "docker": DockerListDriver(),
        "pg": pg,
        "host": HostCommandDriver(),
        "system": "Darwin" if sys.platform == "darwin" else "Linux",
        "managed_roles": tuple(roles),
        "maintenance_db": maintenance,
        "unrelated_db": unrelated,
        "unrelated_pg": unrelated_pg,
        "project": project_name,
        "rendered_compose": br._find_production_compose(authority_root),
    }


def production_unfreeze_drivers(*, env=None, project=None):
    """Wire the ordinary `migrate unfreeze` from the persisted freeze of this deployment."""
    environment = os.environ if env is None else env
    project_name = str(project or environment.get("MEGA2_PROJECT") or "mega2")
    authority_root = resolve_revoke_authority_root(project_name, env=environment)
    if not freeze_state_path(authority_root).is_file():
        raise MigrateError(
            "MIGRATE_DRIVERS_REQUIRED",
            "migrate unfreeze found no %s under %s, so there is no freeze to wire" % (FREEZE_STATE_NAME, authority_root),
        )
    freeze = read_pre_freeze_state(authority_root)
    lock_state = freeze.get("external_pg_lock_state") or {}
    drivers = {
        "manifest_path": authority_root / "deployment-manifest.json",
        "authority_root": authority_root,
        "tx_id": str(freeze.get("tx_id") or ""),
        "docker": DockerListDriver(),
        "host": HostCommandDriver(),
        "system": "Darwin" if sys.platform == "darwin" else "Linux",
        "project": project_name,
        "pg": None,
        "managed_roles": (),
        "rendered_compose": br._find_production_compose(authority_root),
    }
    if lock_state.get("no_external_pg") is True:
        return drivers
    dsn = resolve_revoke_pg_dsn(environment)
    if not dsn:
        raise MigrateError("EXTERNAL_PG_UNREACHABLE", "no PostgreSQL DSN is configured for migrate unfreeze")
    roles = list(lock_state.get("roles") or lock_state.get("managed_roles") or ())
    if not roles:
        roles = sorted({
            role for entry in (lock_state.get("databases") or {}).values() for role in entry.get("role_connect") or ()
        })
    maintenance = str(lock_state.get("maintenance_db") or "postgres")
    unrelated = str(
        environment.get("MEGA2_UNRELATED_DB") or lock_state.get("unrelated_db") or freeze.get("unrelated_db") or ""
    )
    if not unrelated:
        raise MigrateError(
            "EXTERNAL_PG_UNRELATED_DB_MISSING",
            "set MEGA2_UNRELATED_DB to an unrelated database of the same instance before migrate unfreeze",
        )
    drivers.update({
        "pg": PsqlPg(dsn, database=maintenance),
        "managed_roles": tuple(roles),
        "maintenance_db": maintenance,
        "unrelated_db": unrelated,
        "unrelated_pg": PsqlPg(dsn, database=unrelated),
    })
    return drivers


def _cli_refusal(exc):
    if isinstance(exc, MigrateError):
        return exc
    code = getattr(exc, "code", None) or "MIGRATE_FAILED"
    message = getattr(exc, "message", None) or str(exc) or code
    return MigrateError(str(code), str(message))


def revoke_unfreeze_command(options, *, drivers=None, out=None, err=None):
    """The opened `migrate unfreeze --revoke-receipt` handler."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        receipt = load_revoke_receipt(options.get("revoke_receipt"))
        if drivers:
            merged = dict(drivers)
        else:
            merged = production_revoke_drivers(receipt=receipt)
        merged["receipt"] = receipt
        result = complete_revoke_unfreezing(**merged)
    except (MigrateError, mf.AuthorityError, mf.ManifestSyncError) as exc:
        print(json.dumps(_cli_refusal(exc).as_dict()), file=err)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0



def package_drill_payload(*, identity_document, snapshot=None, extra_payload=b""):
    """The authenticated drill payload: a tar that really carries the identity member."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        def add(name, body):
            info = tarfile.TarInfo(name)
            info.size = len(body)
            info.mode = EXPORT_MEMBER_MODE
            info.mtime = 0
            archive.addfile(info, io.BytesIO(body))

        add(EXPORT_IDENTITY_MEMBER, (json.dumps(identity_document, sort_keys=True) + "\n").encode("utf-8"))
        if snapshot is not None:
            add("snapshot.bin", bytes(snapshot))
        if extra_payload:
            add("payload/extra.bin", bytes(extra_payload))
    return buffer.getvalue()


DRILL_IMPORT_OP = "migrate_import_drill"


DRILL_ARCHIVE_REQUIRED_CODE = "DRILL_ARCHIVE_REQUIRED"


DRILL_WORKSPACE_PREFIX = "mega2-drill-workspace-"


DRILL_WORKSPACE_MODE = 0o700


DRILL_RUN_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


IDENTITY_REBIND_SUPPORT = False


VERIFY_CLONE_SERVICE = "verify-clone"


VERIFY_CLONE_NETWORK = "verify-clone-internal"


MIGRATE_DRILL_CLI_OPEN = True


# The documented semantic refusals of `service rebind-storage-identity`.
DRILL_REBIND_REFUSAL_CODES = {22: "PG_IDENTITY_METADATA_MISMATCH", 23: "REBIND_PRECONDITION_FAILED"}


UNSAFE_TAR_TYPES = (tarfile.CHRTYPE, tarfile.BLKTYPE, tarfile.FIFOTYPE)


def immutable_image_ref(image):
    """True only for an immutable reference: `@sha256:<64 hex>` or a bare image id."""
    text = str(image or "")
    if "@sha256:" in text:
        return re.fullmatch(r"[0-9a-f]{64}", text.rsplit("@sha256:", 1)[1]) is not None
    candidate = text.split(":", 1)[1] if text.startswith("sha256:") else text
    return re.fullmatch(r"[0-9a-f]{64}", candidate) is not None


def canonical_tar_destination(name):
    """The in-root relative destination of one member, without `.`/`//` noise."""
    text = str(name).replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return "/".join(part for part in text.split("/") if part not in ("", "."))


def validate_tar_members(members):
    """Refuse absolute names, parent walks, links, devices and file/dir conflicts."""
    names = []
    files = set()
    for member in members:
        name = str(member.name)
        if name.startswith("/") or name.startswith("\\") or ".." in Path(name).parts:
            raise MigrateError("ARCHIVE_TAR_UNSAFE", "member %r escapes the workspace" % name)
        if member.issym() or member.islnk() or member.type in UNSAFE_TAR_TYPES or member.isdev():
            raise MigrateError("ARCHIVE_TAR_UNSAFE", "member %r is a link or device" % name)
        if not (member.isfile() or member.isdir()):
            raise MigrateError("ARCHIVE_TAR_UNSAFE", "member %r has an unsupported type" % name)
        normalized = name.rstrip("/")
        if normalized in names:
            raise MigrateError("ARCHIVE_TAR_UNSAFE", "duplicate member %r" % normalized)
        if member.isfile():
            files.add(normalized)
        names.append(normalized)
    for name in files:
        for other in names:
            if other != name and other.startswith(name + "/"):
                raise MigrateError("ARCHIVE_TAR_UNSAFE", "member %r is both a file and a directory" % name)
    return names


def safe_extract_tar(payload, dest_dir):
    """Stream the verified payload into `dest_dir` only after every member passed."""
    dest = Path(dest_dir)
    root = dest.resolve()
    try:
        with tarfile.open(fileobj=io.BytesIO(bytes(payload)), mode="r:") as archive:
            raw_members = archive.getmembers()
            members = validate_tar_members(raw_members)
            for member in raw_members:
                target = (dest / member.name).resolve()
                if target != root and root not in target.parents:
                    raise MigrateError("ARCHIVE_TAR_UNSAFE", "member %r resolves outside the workspace" % member.name)
            if hasattr(tarfile, "data_filter"):
                archive.extractall(dest, filter="data")
            else:
                # Python 3.9 has no filter= argument; validation above is the guard.
                archive.extractall(dest)
            # `filter="data"` discards directory modes; restore the validated metadata
            # after children exist so a later drill restore can preserve them.
            for member in raw_members:
                if not member.isdir():
                    continue
                path = dest / member.name
                if path.is_dir() and not path.is_symlink():
                    os.chmod(path, stat.S_IMODE(member.mode) & 0o777)
    except (tarfile.TarError, OSError, KeyError, ValueError, TypeError) as exc:
        raise MigrateError("ARCHIVE_TAR_UNSAFE", "tar validation failed: %s" % exc) from exc
    return sorted(members)


def tar_member_names(payload):
    """Member names of an authenticated payload without extracting anything."""
    try:
        with tarfile.open(fileobj=io.BytesIO(bytes(payload)), mode="r:") as archive:
            return [str(member.name) for member in archive.getmembers()]
    except (tarfile.TarError, OSError, KeyError, ValueError, TypeError):
        return []


def drill_workspace(work_root, *, run_id, created=None):
    validate_drill_run_id(run_id)
    root = Path(work_root) / ("%s%s" % (DRILL_WORKSPACE_PREFIX, run_id))
    if root.exists() or root.is_symlink():
        raise MigrateError("DRILL_WORKSPACE_COLLISION", "drill workspace already exists: %s" % root)
    try:
        root.mkdir(mode=DRILL_WORKSPACE_MODE, parents=True)
        os.chmod(root, DRILL_WORKSPACE_MODE)
    except OSError as exc:
        if root.exists() and root.is_dir() and not any(root.iterdir()):
            try:
                root.rmdir()
            except OSError:
                pass
        raise MigrateError("DRILL_WORKSPACE_CREATE_FAILED", "cannot reserve drill workspace: %s" % exc) from exc
    if created is not None:
        created(root)
    return root


def wipe_drill_workspace(root):
    """Erase a plaintext drill workspace; every refusal path calls this first."""
    target = Path(root)
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
    except OSError as exc:
        raise MigrateError(
            "DRILL_WORKSPACE_WIPE_FAILED",
            "cannot erase drill workspace %s: %s" % (target, exc),
        ) from exc
    if target.exists() or target.is_symlink():
        raise MigrateError("DRILL_WORKSPACE_WIPE_FAILED", "drill workspace %s survived wipe" % target)
    return True


def discard_drill_work_root(root):
    """Drop an internally allocated work root; a caller-owned root is never removed."""
    if root is None:
        return False
    try:
        shutil.rmtree(str(root))
    except OSError:
        return False
    return True


def resolve_drill_manifest_paths(drivers=None):
    """Every applicable state root's manifest, including `$XDG_CONFIG_HOME/mega2/secrets`."""
    drivers = drivers or {}
    if drivers.get("manifest_path"):
        return [(Path(drivers["manifest_path"]), drivers.get("authority_root"))]
    project = str(drivers.get("project") or os.environ.get("MEGA2_PROJECT") or "mega2")
    try:
        from . import updater as updater_module
    except ImportError:
        import updater as updater_module
    candidates = []
    for root in updater_module.authority_root_candidates(project):
        if root.is_dir():
            candidates.append((root / mf.MANIFEST_NAME, root))
    return candidates


def migrate_import_drill_authority(manifest_path, authority_root=None, *, docker=None):
    """AC6: `inspect_local_write_authority(manifest, "migrate_import_drill", read_only=True)`."""
    info = mf.inspect_local_write_authority(manifest_path, DRILL_IMPORT_OP, read_only=True,
                                            authority_root=authority_root, docker=docker)
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(error.get("code") or "WRITE_AUTHORITY_REFUSED",
                           error.get("message") or "write authority refused %s" % DRILL_IMPORT_OP)
    challenge = str(mf.load_manifest(Path(manifest_path)).get("challenge_state") or "clean")
    if challenge not in DRILL_IMPORT_ALLOWED_STATES:
        raise MigrateError("AUTHORITY_STATE_BLOCKED", "challenge_state=%s forbids %s" % (challenge, DRILL_IMPORT_OP))
    return info


def assert_drill_authority(drivers=None):
    """Inspect every supported state root; one refusal refuses the whole import."""
    candidates = resolve_drill_manifest_paths(drivers)
    if not candidates:
        raise MigrateError("DRILL_AUTHORITY_ROOT_REQUIRED",
                           "no supported state root carries a deployment manifest")
    return [migrate_import_drill_authority(path, root, docker=drivers.get("docker")) for path, root in candidates]


def archive_has_physical_identity(members, header=None):
    if isinstance(header, dict) and header.get("physical_identity_member") == EXPORT_IDENTITY_MEMBER:
        return True
    return EXPORT_IDENTITY_MEMBER in {Path(str(member)).name for member in members}


def assert_identity_rebind_supported(members, *, support=None, header=None):
    """AC7: a physically bound drill archive needs `DEP-DL-07` support before anything starts."""
    supported = IDENTITY_REBIND_SUPPORT if support is None else bool(support)
    if archive_has_physical_identity(members, header) and not supported:
        raise MigrateError("MEGA2_IDENTITY_REBIND_UNSUPPORTED",
                           "archive carries %s and DEP-DL-07 rebind is unsupported" % EXPORT_IDENTITY_MEMBER)
    return supported


def read_unpacked_identity(workspace, members):
    """The authenticated `pg-physical-identity.json` of an unpacked archive."""
    names = [str(name) for name in members if Path(str(name)).name == EXPORT_IDENTITY_MEMBER]
    if len(names) != 1:
        raise MigrateError("DRILL_REBIND_IDENTITY_REQUIRED",
                           "the archive carries %d %s members" % (len(names), EXPORT_IDENTITY_MEMBER))
    try:
        return json.loads((Path(str(workspace)) / names[0]).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise MigrateError("DRILL_REBIND_IDENTITY_REQUIRED",
                           "%s is unreadable: %s" % (EXPORT_IDENTITY_MEMBER, exc)) from exc


def assert_target_rebind_refused(*, members, target_server_address, image, pull="never", docker=None,
                                 header=None, identity=None, target_server_port=5432):
    """AC8: ask the pinned image and report only a verified refusal (real acceptance is `DEFER-DL-04`)."""
    if not archive_has_physical_identity(members, header):
        return None
    if str(pull) != "never":
        raise MigrateError("DRILL_PULL_POLICY_REQUIRED",
                           "rebind verification needs a pinned image pulled with --pull never")
    if docker is None:
        raise MigrateError("DRILL_REBIND_DRIVER_REQUIRED",
                           "the rebind probe needs a wired docker driver")
    if not immutable_image_ref(image):
        raise MigrateError("DRILL_IMAGE_PIN_REQUIRED",
                           "the rebind probe needs an immutable image reference, not %r" % (image,))
    try:
        br._strict_identity_document(identity)
    except br.BackupError as exc:
        raise MigrateError("DRILL_REBIND_IDENTITY_REQUIRED",
                           "the rebind probe needs the archive's identity document: %s" % exc.message) from exc
    # The production argv, offline and read-only: `verify-only` changes nothing even if it is accepted.
    argv = br._rebind_argv(
        image, target_server_address=target_server_address, target_server_port=target_server_port,
        expected_identity=identity, mode="verify-only", network="none",
    )
    argv[argv.index("--network"):argv.index("--network")] = ["--pull", "never"]
    rc, out, err = docker.run(*argv)
    detail = str(err or out or "").strip()
    try:
        code = int(rc)
    except (TypeError, ValueError):
        code = -1
    if code == 0:
        raise MigrateError(
            "DRILL_TARGET_REBIND_UNEXPECTED",
            "the pinned image accepted the physical rebind (%s); real acceptance is DEFER-DL-04"
            % (detail or "rc=0"),
        )
    refusal = DRILL_REBIND_REFUSAL_CODES.get(code)
    if refusal is None or refusal not in "%s\n%s" % (out or "", err or ""):
        # A usage error, a missing subcommand or a container that never ran says nothing about the address.
        raise MigrateError(
            "DRILL_REBIND_VERIFICATION_UNAVAILABLE",
            "the rebind probe could not be verified (rc=%s): %s" % (rc, detail or "no output"),
        )
    raise MigrateError(
        "DRILL_TARGET_REBIND_REFUSED",
        "physically bound drill archive refuses --target-server-address %s for %s (rc=%s: %s)"
        % (target_server_address, image, code, detail or "no output"),
    )


def verify_clone_compose(project, *, image, target_server_address=None, members=(), environment=None):
    """The isolated `verify-clone`: `internal: true` network and no published port.

    The network is what stops outbound delivery. mega2 does not read the two
    `MEGA2_*` markers; they only label the service as a drill clone.
    """
    name = "%s-%s" % (project, VERIFY_CLONE_SERVICE)
    merged = {"MEGA2_OUTBOX_DISABLED": "1", "MEGA2_VERIFY_CLONE": "1"}
    if target_server_address:
        merged["MEGA2_TARGET_SERVER_ADDRESS"] = str(target_server_address)
    for key, value in sorted((environment or {}).items()):
        merged[str(key)] = str(value)
    return {
        "services": {
            name: {
                "image": image,
                "environment": merged,
                "networks": [VERIFY_CLONE_NETWORK],
                "restart": "no",
            }
        },
        "networks": {VERIFY_CLONE_NETWORK: {"internal": True}},
    }


def verify_clone_is_isolated(compose):
    """Every clone service sits on exactly one declared `internal: true` network, unpublished."""
    networks = compose.get("networks") or {}
    if not networks or any(not (spec or {}).get("internal") for spec in networks.values()):
        return False
    for service in (compose.get("services") or {}).values():
        if service.get("ports") or service.get("network_mode"):
            return False
        attached = list(service.get("networks") or [])
        if len(attached) != 1 or attached[0] not in networks:
            return False
        environment = service.get("environment") or {}
        if environment.get("MEGA2_OUTBOX_DISABLED") != "1" or environment.get("MEGA2_VERIFY_CLONE") != "1":
            return False
    return True


def drill_import_command(options, *, drivers=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        drivers = dict(drivers or {})
        if not Path(str(options.get("archive") or "")).is_file():
            raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE, "no drill archive at %s" % options.get("archive"))
        if drivers.get("passphrase") is None:
            drivers["passphrase"] = resolve_export_passphrase(options)["passphrase"]
        if (drivers.get("intranet_probe") is None and drivers.get("network_probe") is None
                and drivers.get("probe_runner") is None):
            # The public CLI observes isolation with the real docker runtime.
            drivers["probe_runner"] = _docker_probe_runner
        with export_plaintext_guard():
            drivers = preflight_drill_import(options, drivers)
        if drivers.get("intranet"):
            result = run_intranet_drill(options, drivers=drivers)
        else:
            result = run_drill_import_with_ledger(options, drivers=drivers)
    except (MigrateError, mf.AuthorityError) as exc:
        print(json.dumps(_cli_refusal(exc).as_dict()), file=err)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


def register_manifest_ops(entries=None):
    """Confirm `migrate_import_drill` is indexed on the write-authority table."""
    matrix = mf.OP_MATRIX
    if DRILL_IMPORT_OP not in matrix:
        raise MigrateError("MIGRATE_OP_UNREGISTERED", "manifest OP_MATRIX lacks %s" % DRILL_IMPORT_OP)
    return tuple(sorted(matrix))


def write_bundle_archive(path, envelope):
    """Persist the cumulative openssl envelope: header plus hex raw_ciphertext."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(envelope or {})
    raw = payload.get("raw_ciphertext")
    if isinstance(raw, (bytes, bytearray)):
        raw_hex = bytes(raw).hex()
    else:
        raw_hex = str(raw or "")
    serial = {"header": payload.get("header") or {}, "raw_ciphertext": raw_hex}
    target.write_text(json.dumps(serial, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(target, 0o600)
    return target


def read_bundle_archive(path):
    source = Path(path)
    if not source.is_file():
        raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE, "no drill archive at %s" % source)
    try:
        envelope = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE, "archive is unreadable: %s" % exc) from exc
    raw = envelope.get("raw_ciphertext")
    if isinstance(raw, str):
        envelope["raw_ciphertext"] = bytes.fromhex(raw)
    return envelope


def unpack_drill_archive(authenticated, *, work_root, run_id, identity_support=None, created=None):
    """Extract the already authenticated payload into a fresh 0700 workspace."""
    header = authenticated["header"]
    workspace = drill_workspace(work_root, run_id=run_id, created=created)
    try:
        members = safe_extract_tar(authenticated["plaintext"], workspace)
        assert_identity_rebind_supported(members, support=identity_support, header=header)
    except MigrateError:
        wipe_drill_workspace(workspace)
        raise
    except BaseException as exc:
        wipe_drill_workspace(workspace)
        if isinstance(exc, Exception):
            raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE, "invalid drill archive: %s" % exc) from exc
        raise
    return {"workspace": workspace, "header": header, "members": members}


def open_drill_archive(archive_path, *, passphrase, work_root, run_id, expected_generation=None,
                       identity_support=None, iters=KDF_ITERS):
    """Verify and unpack one cumulative drill archive into a 0700 workspace.

    Kind, generation and identity-rebind support are checked before the
    workspace exists, so a refused archive leaves no workspace behind.
    """
    authenticated = authenticate_drill_archive(
        archive_path, passphrase=passphrase, expected_generation=expected_generation,
    )
    assert_identity_rebind_supported(
        authenticated["members"], support=identity_support, header=authenticated["header"],
    )
    return unpack_drill_archive(authenticated, work_root=work_root, run_id=run_id, identity_support=identity_support)


def preflight_drill_import(options, drivers=None):
    """Settle every refusal of a drill import before anything is allocated or probed.

    The archive is read and authenticated once. Its metadata, authority,
    generation and identity support are all checked against that single input,
    which the import then unpacks. No runtime command runs and no path is created.
    """
    options = options or {}
    drivers = dict(drivers or {})
    if drivers.get("_drill_preflight") is not None:
        return drivers
    archive = options.get("archive")
    if not archive:
        raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE, "migrate import --intent=drill needs an archive path")
    if drivers.get("passphrase") is None:
        raise MigrateError("DRILL_PASSPHRASE_REQUIRED", "a drill import needs the archive passphrase")
    authenticated = authenticate_drill_archive(archive, passphrase=drivers["passphrase"])
    header = authenticated["header"]
    drivers = drill_drivers_from_archive({"header": header}, drivers)
    for path, root in resolve_drill_manifest_paths(drivers):
        if Path(path).is_file():
            migrate_import_drill_authority(path, root, docker=drivers.get("docker"))
    manifest_path, _root = resolve_drill_manifest_path(drivers)
    _require_drill_generation(header, resolve_drill_expected_generation(drivers, manifest_path))
    assert_identity_rebind_supported(
        authenticated["members"], support=drivers.get("identity_rebind_support"), header=header,
    )
    drivers = prepare_drill_migration(options, drivers)
    if drivers.get("intranet"):
        _require_intranet_probe(drivers)
    missing = [name for name in ("pg", "docker", "start_outbox_worker") if drivers.get(name) is None]
    if missing:
        raise MigrateError(
            "VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED",
            "a drill import needs a clone database and its mega2 worker (missing: %s); "
            "this build ships no clone lifecycle of its own" % ", ".join(missing),
        )
    drivers["_drill_preflight"] = authenticated
    return drivers


def run_drill_import(options, *, drivers=None):
    """The --intent=drill pipeline against the cumulative openssl envelope."""
    options = options or {}
    drivers = preflight_drill_import(options, drivers)
    prepared = drivers["_dl53_prepared"]
    # The run id is validated before any allocation so a failed import owns nothing.
    run_id = str(drivers.get("run_id") or ("drill-" + secrets.token_hex(8)))
    validate_drill_run_id(run_id)
    created = drivers.get("_record_created")
    owned_root = None
    work_root = drivers.get("work_root")
    if not work_root:
        owned_root = tempfile.mkdtemp(prefix="mega2-drill-")
        work_root = owned_root
    try:
        opened = unpack_drill_archive(
            drivers["_drill_preflight"], work_root=work_root, run_id=run_id,
            identity_support=drivers.get("identity_rebind_support"), created=created,
        )
    except BaseException:
        discard_drill_work_root(owned_root)
        raise
    restore_owned = False
    restore_root = None
    try:
        if drivers.get("target_server_address"):
            bound = archive_has_physical_identity(opened["members"], opened["header"])
            assert_target_rebind_refused(members=opened["members"],
                                         identity=read_unpacked_identity(
                                             opened["workspace"], opened["members"]) if bound else None,
                                         target_server_port=drivers.get("target_server_port") or 5432,
                                         target_server_address=drivers["target_server_address"],
                                         image=drivers.get("image") or "mega2:verify-clone",
                                         pull=drivers.get("pull") or "never",
                                         docker=drivers.get("docker"), header=opened["header"])
        project = str(drivers.get("project") or "mega2")
        image = str(prepared["image"])
        if drivers.get("intranet"):
            compose = intranet_drill_compose(project, image=image, environment=prepared["environment"],
                                             network_name=drill_network_name(project, run_id))
        else:
            compose = verify_clone_compose(project, image=image,
                                           target_server_address=drivers.get("target_server_address"),
                                           members=opened["members"], environment=prepared["environment"])
        if not verify_clone_is_isolated(compose):
            raise MigrateError("VERIFY_CLONE_ISOLATION", "the verify-clone is not network isolated")
        restore_root = Path(drivers.get("target_root") or (
            Path(work_root) / ("mega2-drill-restore-%s" % run_id)))
        if restore_root.exists() or restore_root.is_symlink():
            raise MigrateError("DRILL_RESTORE_DESTINATION_EXISTS",
                               "refusing to restore over an existing destination: %s" % restore_root)
        restore = restore_drill_workspace(opened["workspace"], target_root=restore_root, created=created)
        restore_owned = True
        compose = attach_verify_clone_payload(compose, restore["payload_root"], project=project)
        if not verify_clone_is_isolated(compose):
            raise MigrateError("VERIFY_CLONE_ISOLATION", "the verify-clone is not network isolated")
        # The exact configuration that will run, mount included, is what gets approved.
        with observed_intranet(compose, drivers, project=project, run_id=run_id) as probe:
            outbox = run_verify_clone_outbox(dict(
                drivers, project=project, payload_root=restore["payload_root"], compose=compose, image=image,
            ))
    except BaseException:
        wipe_drill_workspace(opened["workspace"])
        if restore_owned and restore_root is not None:
            wipe_drill_restore_root(restore_root)
        discard_drill_work_root(owned_root)
        raise
    result = {
        "ok": True,
        "run_id": run_id,
        "workspace": str(opened["workspace"]),
        "header": opened["header"],
        "members": opened["members"],
        "verify_clone": compose,
        "restore": restore,
        "restore_root": str(restore_root),
        "outbox": outbox,
    }
    if probe is not None:
        result["intranet"] = {"compose": compose, "public": False, "internal": True, "probe": probe}
    if prepared["compose"] is not None:
        result["compose"] = prepared["compose"]
    if prepared["platform"] is not None:
        result["platform"] = prepared["platform"]
    return result



ROLLBACK_COMPOSE_IMAGE_KEY = "image"


MIGRATE_UNFREEZE_REVOKE_CLI_OPEN = True


SNAPSHOT_EXCLUDED_KEYS = ("final_snapshot_sha256", "mac_hex")


DRILL_IMPORT_ALLOWED_STATES = ("clean",)


MIGRATE_OP_REGISTRATIONS = (("migrate_import_drill", 7),)


def framed_parts(*parts):
    """Length-frame every part so no two boundaries can be re-split."""
    return b"".join(u32be(len(part)) + bytes(part) for part in parts)


def framed_sha256(*parts):
    return hashlib.sha256(framed_parts(*parts)).hexdigest()


def keystream(k_enc, enc_salt, length):
    """HMAC-SHA256 counter-mode keystream, standard library only."""
    stream = bytearray()
    counter = 0
    while len(stream) < length:
        stream.extend(hmac.new(bytes(k_enc), bytes(enc_salt) + u32be(counter), hashlib.sha256).digest())
        counter += 1
    return bytes(stream[:length])


def stream_xor(data, stream):
    return bytes(left ^ right for left, right in zip(bytes(data), stream))


def validate_drill_run_id(run_id):
    if not isinstance(run_id, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", run_id) is None:
        raise MigrateError("DRILL_RUN_ID_UNSAFE", "drill run_id must be a filename-safe token")
    return run_id


def resolve_drill_manifest_path(drivers=None):
    """Locate the live manifest in every supported state root, including XDG."""
    drivers = drivers or {}
    if drivers.get("manifest_path"):
        return Path(drivers["manifest_path"]), drivers.get("authority_root")
    project = str(drivers.get("project") or os.environ.get("MEGA2_PROJECT") or "mega2")
    try:
        from . import updater as upd
    except ImportError:
        import updater as upd
    for root in upd.authority_root_candidates(project):
        path = root / mf.MANIFEST_NAME
        if path.is_file():
            return path, root
    return None, None


def _require_drill_generation(header, expected_generation):
    recorded = int(header.get("source_generation") or 0)
    if recorded != int(expected_generation):
        raise MigrateError("ARCHIVE_GENERATION_MISMATCH",
                           "archive generation %d does not match the target generation %d"
                           % (recorded, int(expected_generation)))


def authenticate_drill_archive(archive_path, *, passphrase, expected_generation=None, iters=KDF_ITERS):
    """Read, decrypt and bind one drill archive; nothing it says is used before its MAC holds."""
    try:
        envelope = read_bundle_archive(archive_path)
        plaintext = open_bundle(envelope=envelope, passphrase=passphrase)
        header = dict(envelope.get("header") or {})
        if str(header.get("bundle_kind") or "") != DRILL_BUNDLE_KIND:
            raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE,
                               "archive bundle_kind=%r is not a drill bundle" % header.get("bundle_kind"))
        if expected_generation is not None:
            _require_drill_generation(header, expected_generation)
        members = tar_member_names(plaintext)
    except MigrateError:
        raise
    except Exception as exc:
        raise MigrateError(DRILL_ARCHIVE_REQUIRED_CODE, "invalid drill archive: %s" % exc) from exc
    return {"envelope": envelope, "plaintext": plaintext, "header": header, "members": members}


def resolve_drill_expected_generation(drivers=None, manifest_path=None):
    """The live manifest is authoritative; a conflicting expectation is refused."""
    drivers = drivers or {}
    supplied = drivers.get("expected_generation")
    live = None
    if manifest_path is not None:
        document = mf.load_manifest(Path(manifest_path))
        if document.get("generation") is None:
            raise MigrateError("ARCHIVE_GENERATION_MISMATCH",
                               "target manifest has no generation to bind the drill archive")
        live = int(document["generation"])
    if live is not None:
        if supplied is not None and int(supplied) != live:
            raise MigrateError("ARCHIVE_GENERATION_MISMATCH",
                               "expected generation %s conflicts with live generation %d" % (supplied, live))
        return live
    if supplied is None:
        raise MigrateError("ARCHIVE_GENERATION_REQUIRED",
                           "no target generation is available; refusing an unbound drill restore")
    return int(supplied)


DRILL_PAYLOAD_PREFIX = "payload/"


DRILL_PAYLOAD_DIR = "/var/lib/mega2"


PROVENANCE_DIR = "provenance"


PROVENANCE_ANCHOR_NAME = "source-authority-anchor.json"


SOURCE_AUTHORITY_ANCHOR = ".mega2-authority.json"


DRILL_POSIX_DIR_MODE = 0o755


DRILL_POSIX_FILE_MODE = 0o644


OUTBOX_TABLE = "cl_webhook_outbox"


OUTBOX_WORKER_ENTRY = "outbox_worker"


OUTBOX_SENTINEL_SQL = (
    "SELECT id, state, lease_owner, lease_epoch, lease_expires_at, attempt_count, "
    "next_retry_at, last_error, updated_at, payload_json "
    "FROM cl_webhook_outbox ORDER BY id"
)


MIGRATE_TARGET_CLI_OPEN = True


MIGRATE_REVOKE_CUTOVER_CLI_OPEN = True


MIGRATE_AUTHORIZE_CUTOVER_CLI_OPEN = True


def wipe_drill_restore_root(root):
    """Erase a drill restore tree owned by this attempt; permission failures surface."""
    target = Path(root)
    if not target.exists() and not target.is_symlink():
        return True
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
        else:
            shutil.rmtree(target)
    except OSError as exc:
        raise MigrateError(
            "DRILL_RESTORE_WIPE_FAILED",
            "cannot erase drill restore root %s: %s" % (target, exc),
        ) from exc
    if target.exists() or target.is_symlink():
        raise MigrateError("DRILL_RESTORE_WIPE_FAILED", "drill restore root %s survived wipe" % target)
    return True


def _restore_destination(target_root, relative):
    """Resolve one restore destination and refuse any path that leaves the target root."""
    root = Path(target_root)
    destination = root / relative
    resolved_root = root.resolve()
    resolved_destination = destination.resolve()
    if resolved_destination != resolved_root and resolved_root not in resolved_destination.parents:
        raise MigrateError("DRILL_RESTORE_PATH_ESCAPE",
                           "restore destination %r escapes %s" % (relative, root))
    return destination


def drill_restore_plan(members, *, payload_dir=DRILL_PAYLOAD_DIR):
    """Split archive members into the restored payload and the provenance-only anchors."""
    payload, provenance = [], []
    seen_anchor = False
    seen_identity = False
    for member in members:
        name = str(member)
        if Path(name).name == SOURCE_AUTHORITY_ANCHOR:
            if seen_anchor:
                raise MigrateError("DRILL_RESTORE_ANCHOR_DUPLICATE",
                                   "drill archive carries more than one %s" % SOURCE_AUTHORITY_ANCHOR)
            seen_anchor = True
            provenance.append({"member": name, "target": "%s/%s" % (PROVENANCE_DIR, PROVENANCE_ANCHOR_NAME)})
            continue
        if Path(name).name == EXPORT_IDENTITY_MEMBER:
            if name.endswith("/"):
                continue
            if seen_identity:
                raise MigrateError("DRILL_RESTORE_IDENTITY_DUPLICATE",
                                   "drill archive carries more than one %s" % EXPORT_IDENTITY_MEMBER)
            seen_identity = True
            provenance.append({"member": name, "target": "%s/%s" % (PROVENANCE_DIR, EXPORT_IDENTITY_MEMBER)})
            continue
        if name.rstrip("/") == "payload":
            continue
        if name.startswith(DRILL_PAYLOAD_PREFIX):
            relative = name[len(DRILL_PAYLOAD_PREFIX):]
            if not relative:
                continue
            payload.append({"member": name, "target": relative.rstrip("/"), "dir": name.endswith("/")})
            continue
        if name.endswith("/"):
            continue
        raise MigrateError("DRILL_RESTORE_MEMBER_UNEXPECTED",
                           "drill member %r is neither payload nor a provenance anchor" % name)
    return {"payload_dir": payload_dir, "payload": payload, "provenance": provenance}


def restore_writable_modes(root, *, chmod=os.chmod):
    """Preserve archived POSIX modes and add only the owner-write bit."""
    root = Path(root)
    touched = 0
    try:
        for path in sorted(root.rglob("*")) + [root]:
            if path.is_symlink():
                raise MigrateError("DRILL_RESTORE_SYMLINK",
                                   "restore refuses symlink %s" % path)
            current = stat.S_IMODE(path.stat().st_mode)
            chmod(path, current | stat.S_IWUSR)
            touched += 1
    except OSError as exc:
        raise MigrateError("DRILL_RESTORE_PERMISSION_DENIED",
                           "cannot restore writable POSIX modes under %s: %s" % (root, exc)) from exc
    return touched


def restore_drill_workspace(workspace, *, target_root, payload_dir=DRILL_PAYLOAD_DIR, chmod=os.chmod,
                            created=None):
    """Materialise a fresh payload; never delete a caller's existing tree."""
    space = Path(workspace)
    target = Path(target_root)
    members = sorted(
        str(path.relative_to(space)) + ("/" if path.is_dir() else "")
        for path in space.rglob("*")
    )
    plan = drill_restore_plan(members, payload_dir=payload_dir)
    if target.exists() or target.is_symlink():
        raise MigrateError("DRILL_RESTORE_DESTINATION_EXISTS",
                           "restore destination already exists: %s" % target)
    try:
        target.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise MigrateError("DRILL_RESTORE_DESTINATION_EXISTS",
                           "cannot exclusively create restore destination %s: %s" % (target, exc)) from exc
    except OSError as exc:
        raise MigrateError("DRILL_RESTORE_CREATE_FAILED",
                           "cannot create restore destination %s: %s" % (target, exc)) from exc
    restored, provenance = [], []
    dir_modes = []
    try:
        if created is not None:
            created(target)
        for entry in plan["payload"]:
            source = space / entry["member"]
            destination = _restore_destination(target, entry["target"])
            if entry.get("dir"):
                destination.mkdir(parents=True, exist_ok=True)
                if source.is_dir() and not source.is_symlink():
                    dir_modes.append((destination, stat.S_IMODE(source.stat().st_mode)))
                continue
            if source.is_symlink() or not source.is_file():
                raise MigrateError("DRILL_RESTORE_MEMBER_UNEXPECTED",
                                   "payload member %r is not a regular file" % entry["member"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            shutil.copymode(source, destination)
            restored.append(str(destination))
        try:
            for destination, mode in sorted(dir_modes, key=lambda item: len(item[0].parts), reverse=True):
                chmod(destination, mode)
        except OSError as exc:
            raise MigrateError("DRILL_RESTORE_PERMISSION_DENIED",
                               "cannot restore directory modes under %s: %s" % (target, exc)) from exc
        for entry in plan["provenance"]:
            source = space / entry["member"]
            if not source.is_file() or source.is_symlink():
                raise MigrateError("DRILL_RESTORE_MEMBER_UNEXPECTED",
                                   "provenance member %r is not a regular file" % entry["member"])
            destination = _restore_destination(target, entry["target"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            provenance.append(str(destination))
        payload_root = target / str(payload_dir).lstrip("/")
        if any(Path(item).name == SOURCE_AUTHORITY_ANCHOR for item in restored):
            raise MigrateError("DRILL_RESTORE_ANCHOR_IN_PAYLOAD",
                               "source authority anchor landed inside the restored payload")
        if payload_root.exists() and (payload_root / SOURCE_AUTHORITY_ANCHOR).exists():
            raise MigrateError("DRILL_RESTORE_ANCHOR_IN_PAYLOAD",
                               "source authority anchor landed inside %s" % payload_root)
        if not payload_root.is_dir():
            raise MigrateError("DRILL_PAYLOAD_REQUIRED",
                               "archive does not contain the writable %s tree" % payload_dir)
        modes = restore_writable_modes(payload_root, chmod=chmod)
    except Exception:
        wipe_drill_restore_root(target)
        raise
    return {
        "restored": sorted(restored),
        "provenance": sorted(provenance),
        "payload_root": str(payload_root),
        "modes": modes,
        "plan": plan,
    }


def clone_payload_mount(payload_root):
    return "%s:%s:rw" % (Path(payload_root), DRILL_PAYLOAD_DIR)


def attach_verify_clone_payload(compose, payload_root, *, project="mega2"):
    """Bind one validated clone spec to the restored payload root only."""
    bound = copy.deepcopy(compose)
    service = bound["services"]["%s-%s" % (project, VERIFY_CLONE_SERVICE)]
    service["volumes"] = [clone_payload_mount(payload_root)]
    return bound


def _outbox_row_tuple(row):
    if isinstance(row, dict):
        return [row.get(key) for key in (
            "id", "state", "lease_owner", "lease_epoch", "lease_expires_at", "attempt_count",
            "next_retry_at", "last_error", "updated_at", "payload_json",
        )]
    return list(row)


def outbox_sentinel_snapshot(pg):
    """Read the `cl_webhook_outbox` sentinel rows without writing anything."""
    if pg is None:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED",
                           "outbox sentinel snapshot needs a pg driver with query()")
    try:
        raw = pg.query(OUTBOX_SENTINEL_SQL)
    except AttributeError as exc:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED",
                           "outbox sentinel snapshot needs a pg driver with query()") from exc
    if raw is None:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED",
                           "outbox sentinel snapshot needs a pg driver that returns rows")
    rows = list(raw)
    material = json.dumps([_outbox_row_tuple(row) for row in rows], sort_keys=True, default=str)
    return {"rows": len(rows), "digest": hashlib.sha256(material.encode("utf-8")).hexdigest()}


def assert_outbox_sentinel_unchanged(before, after):
    if before != after:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRAINED",
                           "%s changed inside the isolated verify-clone" % OUTBOX_TABLE)
    return True


OUTBOX_CONTROL_SQL = (
    "UPDATE cl_webhook_outbox SET attempt_count = attempt_count + %s "
    "WHERE id = (SELECT min(id) FROM cl_webhook_outbox)"
)


def prove_outbox_detection(pg, before):
    """Positive control: the snapshot must notice a real change to a sentinel row, then its undo."""
    if not callable(getattr(pg, "execute", None)):
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED", "the clone pg driver needs execute()")
    pg.execute(OUTBOX_CONTROL_SQL, (1,))
    changed = outbox_sentinel_snapshot(pg)
    pg.execute(OUTBOX_CONTROL_SQL, (-1,))
    if changed == before or outbox_sentinel_snapshot(pg) != before:
        raise MigrateError("VERIFY_CLONE_OUTBOX_CONTROL_FAILED",
                           "a changed %s row was not detected, so an unchanged one proves nothing" % OUTBOX_TABLE)
    return True


def _require_clone_payload(payload_root):
    root = Path(payload_root)
    if not root.is_dir():
        raise MigrateError("VERIFY_CLONE_PAYLOAD_REQUIRED",
                           "the clone needs the restored %s tree" % DRILL_PAYLOAD_DIR)
    if (root / PROVENANCE_DIR).exists() or (root / SOURCE_AUTHORITY_ANCHOR).exists():
        raise MigrateError("DRILL_RESTORE_ANCHOR_IN_PAYLOAD",
                           "verify-clone payload must not contain provenance or the source anchor")


def require_clone_container(docker, container_id, compose, *, payload_root):
    """The worker runs in a live container made from the approved specification."""
    if not container_id:
        raise MigrateError("VERIFY_CLONE_OUTBOX_WORKER_REQUIRED", "the worker names no clone container")
    raw = container_inspect(docker, str(container_id))
    (service,) = compose["services"].values()
    (network,) = compose["networks"].values()
    attached = sorted(((raw.get("NetworkSettings") or {}).get("Networks") or {}))
    mounts = {str(item.get("Destination")): str(item.get("Source")) for item in raw.get("Mounts") or ()}
    checks = {
        "running": (raw.get("State") or {}).get("Running") is True,
        "image": str((raw.get("Config") or {}).get("Image") or "") == str(service["image"]),
        "network": len(attached) == 1 and network.get("name") in (None, attached[0]),
        "payload": mounts.get(DRILL_PAYLOAD_DIR) == str(payload_root),
    }
    failed = sorted(name for name, passed in checks.items() if not passed)
    if failed:
        raise MigrateError("VERIFY_CLONE_ISOLATION",
                           "clone container %s differs from the approved clone: %s" % (container_id, ",".join(failed)))
    return True


def _stop_outbox_handle(handle, drivers):
    stop = None
    if handle is not None:
        stop = getattr(handle, "stop", None)
        if stop is None and isinstance(handle, dict):
            stop = handle.get("stop")
    if stop is None:
        stop = (drivers or {}).get("stop_outbox_worker")
    if callable(stop):
        stop()


def _observe_clone_outbox_worker(handle, *, pg, payload_root):
    if handle is None:
        raise MigrateError("VERIFY_CLONE_OUTBOX_WORKER_REQUIRED",
                           "isolated verify-clone must start the real %s" % OUTBOX_WORKER_ENTRY)
    if isinstance(handle, dict):
        name = handle.get("worker")
        bound_pg = handle.get("pg")
        bound_root = handle.get("payload_root")
        started = handle.get("started")
        cycle = handle.get("cycle")
    else:
        name = getattr(handle, "worker_name", None) or getattr(handle, "worker", None)
        bound_pg = getattr(handle, "pg", None)
        bound_root = getattr(handle, "payload_root", None)
        started = getattr(handle, "started", None)
        cycle = getattr(handle, "cycle", None)
    if str(name or "") != OUTBOX_WORKER_ENTRY:
        raise MigrateError("VERIFY_CLONE_OUTBOX_WORKER_REQUIRED",
                           "isolated verify-clone must start the real %s" % OUTBOX_WORKER_ENTRY)
    if bound_pg is not pg or Path(str(bound_root or "")) != Path(payload_root):
        raise MigrateError("VERIFY_CLONE_OUTBOX_WORKER_UNBOUND",
                           "outbox_worker must share the restored clone database and payload")
    if started is not True or not callable(cycle):
        raise MigrateError("VERIFY_CLONE_OUTBOX_CYCLE_UNPROVEN",
                           "outbox_worker must expose an observed cycle against the restored clone")
    observed = cycle()
    if not isinstance(observed, int) or observed < 1:
        raise MigrateError("VERIFY_CLONE_OUTBOX_CYCLE_UNPROVEN",
                           "outbox_worker must complete a cycle against the restored clone")
    return observed


def run_verify_clone_outbox(drivers):
    """Compare the sentinel around an observed cycle of the clone's own mega2 worker.

    The caller supplies the clone database, its docker driver and the starter of
    the worker container. There is no in-process stand-in: reading the table
    from here would prove nothing about a worker.
    """
    drivers = drivers or {}
    pg = drivers.get("pg")
    payload_root = drivers.get("payload_root")
    starter = drivers.get("start_outbox_worker")
    docker = drivers.get("docker")
    if pg is None or not payload_root or starter is None or docker is None:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED",
                           "the outbox proof needs pg, docker, start_outbox_worker and the restored payload_root")
    _require_clone_payload(payload_root)
    project = str(drivers.get("project") or "mega2")
    compose = drivers.get("compose") or drivers.get("verify_clone_compose")
    if isinstance(compose, dict):
        compose = json.loads(json.dumps(compose))
    else:
        compose = verify_clone_compose(project, image=str(drivers.get("image") or "mega2:verify-clone"))
    compose = attach_verify_clone_payload(compose, payload_root, project=project)
    if not verify_clone_is_isolated(compose):
        raise MigrateError("VERIFY_CLONE_ISOLATION", "the verify-clone is not network isolated")
    before = outbox_sentinel_snapshot(pg)
    if before["rows"] < 1:
        raise MigrateError("VERIFY_CLONE_OUTBOX_SENTINEL_EMPTY",
                           "a nonempty outbox sentinel is required to prove the worker did not drain it")
    prove_outbox_detection(pg, before)
    handle = None
    try:
        handle = starter(copy.deepcopy(compose))
        container_id = handle.get("container_id") if isinstance(handle, dict) else getattr(handle, "container_id", None)
        cycles = _observe_clone_outbox_worker(handle, pg=pg, payload_root=payload_root)
        # Checked after the cycle: a worker that died early proves nothing.
        require_clone_container(docker, container_id, compose, payload_root=payload_root)
        after = outbox_sentinel_snapshot(pg)
        assert_outbox_sentinel_unchanged(before, after)
    finally:
        _stop_outbox_handle(handle, drivers)
    worker = {
        "worker": OUTBOX_WORKER_ENTRY,
        "started": True,
        "cycles": cycles,
        "container_id": str(container_id),
        "payload_root": str(payload_root),
    }
    return {"worker": worker, "before": before, "after": after, "compose": compose}



DRILL_RUN_SCHEMA = "mega2.drill-run.v1"


DRILL_RUN_STATUSES = ("planned", "active", "done", "failed")


DRILL_POLICIES = ("destroy", "retain")


DRILL_RUN_DIR_NAME = "drill-runs"


DRILL_RUN_LOCK_SUFFIX = ".lock"


DRILL_RUN_MODE = 0o600


DRILL_RUNS_DIR_MODE = 0o700


BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


MIGRATE_DRILL_CLEANUP_CLI_OPEN = True


def assert_drill_run_id(run_id):
    text = str(run_id or "")
    if (not text or text in (".", "..") or "/" in text or "\\" in text
            or ".." in Path(text).parts):
        raise MigrateError("DRILL_RUN_ID_INVALID", "unsafe drill run_id %r" % run_id)
    return text


def drill_runs_dir(config):
    """Resolve `--print-config` `paths.drill_runs_dir`, else `<project_dir>/drill-runs`."""
    paths = (config or {}).get("paths") or {}
    value = paths.get("drill_runs_dir")
    if not value:
        base = paths.get("project_dir") or paths.get("secrets_dir")
        if base:
            value = str(Path(base) / DRILL_RUN_DIR_NAME)
    if not value:
        raise MigrateError("DRILL_RUNS_DIR_REQUIRED", "print-config paths.drill_runs_dir is empty")
    return Path(value)


def resolve_drill_runs_root(drivers=None):
    drivers = drivers or {}
    if drivers.get("runs_root"):
        return Path(drivers["runs_root"])
    config = drivers.get("config")
    if config is None:
        try:
            from . import options_schema as schema
        except ImportError:
            import options_schema as schema
        try:
            config = schema.state_document(schema.load_state())
        except Exception as exc:
            raise MigrateError("DRILL_RUNS_DIR_REQUIRED",
                               "cannot resolve print-config paths.drill_runs_dir: %s" % exc) from exc
    return drill_runs_dir(config or {})


def current_boot_id(*, reader=None):
    if reader is not None:
        return str(reader())
    try:
        text = Path(BOOT_ID_PATH).read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    if sys.platform == "darwin":
        try:
            proc = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"],
                                  capture_output=True, text=True, check=False)
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except OSError:
            pass
    return "boot-unknown"


def drill_run_path(runs_root, run_id):
    return Path(runs_root) / ("%s.json" % assert_drill_run_id(run_id))


def drill_run_lock_path(runs_root, run_id):
    return Path(runs_root) / ("%s%s" % (assert_drill_run_id(run_id), DRILL_RUN_LOCK_SUFFIX))


def write_drill_run(path, document, *, dir_sync=None, replace=os.replace):
    """Atomic `0600` ledger write that proves the parent directory entry."""
    path = Path(path)
    path.parent.mkdir(mode=DRILL_RUNS_DIR_MODE, parents=True, exist_ok=True)
    os.chmod(path.parent, DRILL_RUNS_DIR_MODE)
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    handle, staged = tempfile.mkstemp(dir=str(path.parent), prefix=".drill-run.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, DRILL_RUN_MODE)
        replace(staged, str(path))
        os.chmod(path, DRILL_RUN_MODE)
        (dir_sync or mf.fsync_dir)(path.parent)
    except OSError as exc:
        raise MigrateError("DRILL_LEDGER_WRITE_FAILED",
                           "cannot persist drill ledger %s: %s" % (path, exc)) from exc
    finally:
        if os.path.exists(staged):
            os.unlink(staged)
    if (os.stat(path).st_mode & 0o777) != DRILL_RUN_MODE:
        raise MigrateError("DRILL_LEDGER_WRITE_FAILED", "drill ledger %s is not 0600" % path)
    return path


def read_drill_run(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError("DRILL_LEDGER_UNREADABLE",
                           "cannot read drill ledger %s: %s" % (path, exc)) from exc


def plan_drill_run(runs_root, *, run_id, policy="destroy", owner_pid=None, boot=None, now=None,
                   dir_sync=None, assets=(), work_root=None):
    """AC1/AC2: register planned ownership before creating any of those assets."""
    if str(policy) not in DRILL_POLICIES:
        raise MigrateError("DRILL_POLICY_INVALID", "unknown drill policy %r" % policy)
    document = {
        "schema": DRILL_RUN_SCHEMA,
        "run_id": assert_drill_run_id(run_id),
        "status": "planned",
        "policy": str(policy),
        "owner_pid": int(os.getpid() if owner_pid is None else owner_pid),
        "boot_id": boot or current_boot_id(),
        "at": now or mf.utc_now(),
        "work_root": str(work_root) if work_root is not None else None,
        "assets": [str(asset) for asset in assets],
        "created": {},
        "docker": False,
    }
    return write_drill_run(drill_run_path(runs_root, run_id), document, dir_sync=dir_sync)


def acquire_drill_run_lock(runs_root, run_id, *, open_fn=os.open, flock=fcntl.flock):
    """An exclusive non-blocking `flock` on `<run_id>.lock`; ``None`` when another session holds it."""
    path = drill_run_lock_path(runs_root, run_id)
    path.parent.mkdir(mode=DRILL_RUNS_DIR_MODE, parents=True, exist_ok=True)
    handle = open_fn(str(path), os.O_RDWR | os.O_CREAT, DRILL_RUN_MODE)
    try:
        flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        return None
    os.fchmod(handle, DRILL_RUN_MODE)
    return handle


def release_drill_run_lock(handle):
    if handle is None:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)
    return True


def drill_lock_is_held(lock_path, *, open_fn=os.open, flock=fcntl.flock):
    """True while another live session holds the non-blocking `flock` on this ledger."""
    path = Path(lock_path)
    if not path.exists():
        return False
    handle = open_fn(str(path), os.O_RDWR)
    try:
        flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        return True
    try:
        flock(handle, fcntl.LOCK_UN)
    finally:
        os.close(handle)
    return False


def drill_run_alive(document, *, pid_probe=os.kill, boot=None):
    """Kernel PID plus boot-id proof that the ledger owner is still the same live session."""
    pid = int((document or {}).get("owner_pid") or 0)
    if pid <= 0:
        return False
    if boot is not None and str(document.get("boot_id") or "") != str(boot):
        return False
    try:
        pid_probe(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def start_drill_run(runs_root, *, run_id, policy="destroy", owner_pid=None, boot=None, now=None,
                    dir_sync=None, assets=(), work_root=None):
    """Hold the `flock`, then plan the ledger before any drill asset exists."""
    if str(policy) not in DRILL_POLICIES:
        raise MigrateError("DRILL_POLICY_INVALID", "unknown drill policy %r" % policy)
    handle = acquire_drill_run_lock(runs_root, run_id)
    if handle is None:
        raise MigrateError("DRILL_RUN_LOCKED", "another session holds the drill ledger for %s" % run_id)
    try:
        if os.path.lexists(str(drill_run_path(runs_root, run_id))):
            raise MigrateError("DRILL_RUN_EXISTS", "drill run %s is still recorded; run drill-cleanup first" % run_id)
        plan_drill_run(runs_root, run_id=run_id, policy=policy, owner_pid=owner_pid, boot=boot, now=now,
                       dir_sync=dir_sync, assets=assets, work_root=work_root)
        document = read_drill_run(drill_run_path(runs_root, run_id))
        document["status"] = "active"
        document["locked"] = True
        write_drill_run(drill_run_path(runs_root, run_id), document, dir_sync=dir_sync)
    except Exception:
        release_drill_run_lock(handle)
        raise
    return {"run_id": str(run_id), "lock": handle, "document": document}


def record_drill_asset(runs_root, run_id, asset, *, dir_sync=None):
    """Record one path; an existing one is bound to the inode this run just created."""
    path = drill_run_path(runs_root, run_id)
    document = read_drill_run(path)
    assets = list(document.get("assets") or [])
    if str(asset) not in assets:
        assets.append(str(asset))
    document["assets"] = assets
    if os.path.lexists(str(asset)):
        info = os.lstat(str(asset))
        document["created"] = dict(document.get("created") or {}, **{str(asset): [info.st_dev, info.st_ino]})
    write_drill_run(path, document, dir_sync=dir_sync)
    return document


def remove_owned_drill_asset(document, asset):
    """Delete a path only when this run created it: `True` removed, `None` absent, `False` not ours.

    A planned path without a recorded inode can be the leftover of a crash right
    after `mkdir`; that directory is still empty, and only an empty one is removed.
    """
    target = Path(str(asset))
    if not os.path.lexists(str(target)):
        return None
    info = os.lstat(str(target))
    if (document.get("created") or {}).get(str(asset)) == [info.st_dev, info.st_ino]:
        return remove_drill_asset(target)
    if stat.S_ISDIR(info.st_mode):
        try:
            target.rmdir()
            return True
        except OSError:
            return False
    return False


def remove_drill_asset(asset):
    target = Path(str(asset))
    try:
        if target.is_symlink() or target.is_file():
            target.unlink()
            return True
        if target.is_dir():
            shutil.rmtree(target)
            return not target.exists()
    except OSError as exc:
        raise MigrateError("DRILL_ASSET_REMOVE_FAILED",
                           "cannot remove drill asset %s: %s" % (target, exc)) from exc
    return False


def finish_drill_run(runs_root, *, run_id, lock=None, policy=None, status="done", dir_sync=None):
    """AC5: `destroy` wipes the assets and the ledger, `retain` keeps the ledgers for `drill-cleanup`."""
    path = drill_run_path(runs_root, run_id)
    document = read_drill_run(path) if path.is_file() else {}
    document["status"] = str(status)
    chosen = str(policy or document.get("policy") or "destroy")
    if chosen not in DRILL_POLICIES:
        release_drill_run_lock(lock)
        raise MigrateError("DRILL_POLICY_INVALID", "unknown drill policy %r" % chosen)
    document["policy"] = chosen
    removed, kept = [], []
    try:
        if chosen == "destroy" and document.get("docker"):
            # The run's containers or network outlived their teardown. Only this
            # ledger can lead `drill-cleanup` back to them, and they may mount the tree.
            document.update({"status": "failed", "retained": True})
            write_drill_run(path, document, dir_sync=dir_sync)
            return {"run_id": str(run_id), "policy": chosen, "removed": [], "retained": True,
                    "kept": [str(asset) for asset in document.get("assets") or []]}
        if chosen == "destroy":
            for asset in document.get("assets") or []:
                outcome = remove_owned_drill_asset(document, asset)
                if outcome is not None:
                    (removed if outcome else kept).append(str(asset))
            document["assets"] = []
        document["retained"] = chosen == "retain"
        write_drill_run(path, document, dir_sync=dir_sync)
        if chosen == "destroy":
            for leftover in (path, drill_run_lock_path(runs_root, run_id)):
                if leftover.exists():
                    leftover.unlink()
            (dir_sync or mf.fsync_dir)(Path(runs_root))
    finally:
        release_drill_run_lock(lock)
    return {"run_id": str(run_id), "policy": chosen, "removed": removed, "kept": kept,
            "retained": chosen == "retain"}


def drill_ledger_paths(runs_root, run_id=None):
    root = Path(runs_root)
    if run_id is not None:
        candidate = drill_run_path(root, run_id)
        return [candidate] if candidate.is_file() else []
    if not root.is_dir():
        return []
    return sorted(path for path in root.glob("*.json") if path.is_file())


def _drill_asset_owned(document, asset, runs_root):
    target = Path(str(asset))
    if not target.is_absolute():
        return False
    root_text = document.get("work_root")
    if root_text:
        root = Path(str(root_text)).resolve()
        return target.resolve() == root or root in target.resolve().parents
    # Hand-written legacy ledgers without work_root may only name direct
    # children of the runs directory's parent, never another run's subtree.
    parent = Path(runs_root).resolve().parent
    return target.resolve().parent == parent


def drill_cleanup(runs_root, *, run_id=None, boot=None, pid_probe=os.kill, dir_sync=None, runner=None):
    """Idempotently clear stale ledgers, holding each lock through deletion."""
    report = {"scanned": 0, "cleaned": [], "kept_active": [], "kept_running": [], "errors": []}
    current_boot = boot if boot is not None else current_boot_id()
    for path in drill_ledger_paths(runs_root, run_id):
        report["scanned"] += 1
        current = path.stem
        handle = acquire_drill_run_lock(runs_root, current)
        if handle is None:
            report["kept_active"].append(current)
            continue
        try:
            try:
                document = read_drill_run(path)
            except FileNotFoundError:
                continue
            except MigrateError as exc:
                report["errors"].append({"run_id": current, "code": exc.code})
                continue
            if str(document.get("run_id") or current) != current:
                report["errors"].append({"run_id": current, "code": "DRILL_LEDGER_ID_MISMATCH"})
                continue
            if drill_run_alive(document, pid_probe=pid_probe, boot=current_boot) and document.get("status") == "active":
                report["kept_running"].append(current)
                continue
            assets = list(document.get("assets") or [])
            if any(not _drill_asset_owned(document, asset, runs_root) for asset in assets):
                report["errors"].append({"run_id": current, "code": "DRILL_ASSET_OWNERSHIP_UNPROVEN"})
                continue
            if document.get("docker"):
                # Containers go first: they may still mount the restored tree.
                remove_drill_docker(runner or _docker_probe_runner, current)
            if [asset for asset in assets if remove_owned_drill_asset(document, asset) is False]:
                report["errors"].append({"run_id": current, "code": "DRILL_ASSET_OWNERSHIP_UNPROVEN"})
                continue
            if path.exists():
                path.unlink()
            lock_path = drill_run_lock_path(runs_root, current)
            if lock_path.exists():
                lock_path.unlink()
            (dir_sync or mf.fsync_dir)(Path(runs_root))
            report["cleaned"].append(current)
        finally:
            release_drill_run_lock(handle)
    return report


def drill_cleanup_command(options, *, drivers=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        if options.get("dry_run") or options.get("positional"):
            raise MigrateError("DRILL_CLEANUP_ARGUMENTS_UNSUPPORTED",
                               "drill-cleanup accepts no positionals or --dry-run")
        drivers = drivers or {}
        runs_root = resolve_drill_runs_root(drivers)
        report = drill_cleanup(
            runs_root,
            run_id=options.get("run_id"),
            boot=drivers.get("boot"),
            pid_probe=drivers.get("pid_probe") or os.kill,
            dir_sync=drivers.get("dir_sync"),
            runner=drivers.get("probe_runner"),
        )
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    print(json.dumps(report, sort_keys=True), file=out)
    return 0


def run_drill_import_with_ledger(options, *, drivers=None):
    """Plan names, persist the plan, create the assets, then settle the requested policy."""
    drivers = preflight_drill_import(options, drivers)
    runs_root = resolve_drill_runs_root(drivers)
    run_id = assert_drill_run_id(drivers.get("run_id") or ("drill-" + secrets.token_hex(8)))
    policy = str(options.get("drill_policy") or drivers.get("drill_policy") or "destroy")
    if policy not in DRILL_POLICIES:
        raise MigrateError("DRILL_POLICY_INVALID", "unknown drill policy %r" % policy)
    temporary_root = not drivers.get("work_root")
    work_root = Path(drivers.get("work_root") or (
        Path(tempfile.gettempdir()) / ("mega2-drill-" + secrets.token_hex(8))))
    workspace = work_root / (DRILL_WORKSPACE_PREFIX + run_id)
    restore_root = Path(drivers.get("target_root") or (work_root / ("mega2-drill-restore-%s" % run_id)))
    if os.path.lexists(str(workspace)):
        raise MigrateError("DRILL_WORKSPACE_COLLISION", "drill workspace already exists: %s" % workspace)
    if os.path.lexists(str(restore_root)):
        raise MigrateError("DRILL_RESTORE_DESTINATION_EXISTS",
                           "refusing to restore over an existing destination: %s" % restore_root)
    dir_sync = drivers.get("dir_sync")
    assets = [workspace, restore_root] + ([work_root] if temporary_root else [])
    started = start_drill_run(
        runs_root, run_id=run_id, policy=policy, owner_pid=drivers.get("owner_pid"),
        boot=drivers.get("boot"), assets=assets, work_root=work_root, dir_sync=dir_sync,
    )

    def mark_docker(present=True):
        document = read_drill_run(drill_run_path(runs_root, run_id))
        document["docker"] = bool(present)
        write_drill_run(drill_run_path(runs_root, run_id), document, dir_sync=dir_sync)

    drivers.update({
        "run_id": run_id, "work_root": str(work_root), "target_root": str(restore_root),
        "_record_created": lambda path: record_drill_asset(runs_root, run_id, path, dir_sync=dir_sync),
        "_record_docker": mark_docker,
    })
    try:
        if temporary_root:
            os.mkdir(str(work_root), 0o700)
            drivers["_record_created"](work_root)
        result = run_drill_import(options, drivers=drivers)
    except BaseException:
        finish_drill_run(runs_root, run_id=run_id, lock=started["lock"], status="failed", policy="destroy")
        raise
    result["ledger"] = finish_drill_run(runs_root, run_id=run_id, lock=started["lock"], policy=policy)
    return result



PLATFORM_LINUX_DOCKER = "linux-docker"


PLATFORM_MACOS_ORBSTACK = "macos-orbstack"


DEPLOY_PLATFORMS = (PLATFORM_LINUX_DOCKER, PLATFORM_MACOS_ORBSTACK)


RUSTFS_TOPOLOGY_KEY = "x-rustfs-topology"


BRIDGE_RUSTFS_ENDPOINT = "http://rustfs:9000"


HOST_RUSTFS_ENDPOINT = "http://127.0.0.1:29000"


RUSTFS_EXTERNAL_ENDPOINTS = {
    PLATFORM_LINUX_DOCKER: HOST_RUSTFS_ENDPOINT,
    PLATFORM_MACOS_ORBSTACK: "http://{project}-rustfs.orb.local:9000",
}


RUSTFS_ENDPOINT_KEYS = (
    "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL",
    "S3_ENDPOINT",
)


RUSTFS_PUBLIC_ENDPOINT_KEYS = (
    "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL",
    "S3_PUBLIC_URL",
)


HOST_NETWORK_SERVICES = {
    PLATFORM_LINUX_DOCKER: ("mega2", "megaui-next", "megaui-collab"),
    PLATFORM_MACOS_ORBSTACK: (),
}


SHIPPED_HOST_PORTS = {"postgres": (15433, 5432), "redis": (16380, 6379)}


INTERNAL_WIRING_KEYS = (
    "MEGA_DATABASE__DB_URL", "MEGA_REDIS__URL", "DATABASE_URL", "DATABASE_ADMIN_URL",
    "MEGA_OAUTH__WEBSITE_API_BASE_URL", "MEGA2_PUBLIC_BASE_URL", "MEGA_COLLAB_INTERNAL_URL",
)


ARCH_ALIASES = {"x86_64": "amd64", "x86-64": "amd64", "aarch64": "arm64", "arm64v8": "arm64"}


PLATFORM_ARCHITECTURES = ("amd64", "arm64")


INTERNAL_SUBNET_KEY = "internal"


MAP_IMAGE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


MAP_IMAGE_HOST = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?(?::[0-9]{1,5})?$")


MAP_IMAGE_COMPONENT = re.compile(r"^[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*$")


DRILL_EXPORT_METADATA_KEYS = (
    "index_document", "index_digest", "recorded_index_digest", "target_arch",
    "compose", "image", "source_platform", "target_platform", "project", "intranet",
)


def normalize_arch(arch):
    """Fold the Docker architecture aliases this card accepts."""
    text = str(arch or "").strip().lower()
    return ARCH_ALIASES.get(text, text)


def local_platform():
    """The platform this host deploys: macOS OrbStack or Linux Docker."""
    if sys.platform == "darwin":
        return PLATFORM_MACOS_ORBSTACK
    if sys.platform.startswith("linux"):
        return PLATFORM_LINUX_DOCKER
    raise MigrateError("PLATFORM_UNSUPPORTED", "unsupported host platform %r" % sys.platform)


def local_arch():
    """The architecture this host can run without a remap."""
    return normalize_arch(os.uname().machine)


def rustfs_endpoint_for(platform_name, project):
    """The operator-facing RustFS origin published on the target platform."""
    if platform_name not in DEPLOY_PLATFORMS:
        raise MigrateError("PLATFORM_UNSUPPORTED", "unknown deploy platform %r" % platform_name)
    return RUSTFS_EXTERNAL_ENDPOINTS[platform_name].format(project=project)


def _service_environment(service, *, create=False):
    environment = service.get("environment")
    if environment is None:
        if not create:
            return {}
        environment = {}
        service["environment"] = environment
    if not isinstance(environment, dict):
        raise MigrateError("RUSTFS_INTERNAL_ENDPOINT", "service environment must be a mapping")
    return environment


def _with_bucket_path(endpoint, old_value):
    """Keep the UI bucket path (normally `/mega2`) when changing only the origin."""
    old = str(old_value or "")
    path = ""
    if "://" in old:
        tail = old.split("://", 1)[1]
        if "/" in tail:
            path = "/" + tail.split("/", 1)[1]
    return endpoint.rstrip("/") + path


def _is_host_network(service):
    return str(service.get("network_mode") or "") == "host"


def _service_ports(service):
    """Every `host:container` publication, as `(host_ip, host_port, container_port, text)`."""
    entries = service.get("ports")
    if not isinstance(entries, list):
        return []
    parsed = []
    for entry in entries:
        text = str(entry)
        parts = text.split(":")
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            parsed.append((parts[0], int(parts[1]), int(parts[2]), text))
        elif len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            parsed.append(("127.0.0.1", int(parts[0]), int(parts[1]), text))
    return parsed


def _listen_port(service, name):
    """The `(port, bind)` a shipped application service listens on, or `(None, None)`."""
    environment = service.get("environment")
    environment = environment if isinstance(environment, dict) else {}
    if name == "mega2":
        command = [str(item) for item in (service.get("command") or ())]
        port, bind = None, None
        if "-p" in command:
            index = command.index("-p")
            if index + 1 < len(command) and command[index + 1].isdigit():
                port = int(command[index + 1])
        if "--host" in command:
            index = command.index("--host")
            if index + 1 < len(command):
                bind = command[index + 1]
        return port, bind
    if name == "megaui-next":
        port = str(environment.get("PORT") or "")
        return (int(port) if port.isdigit() else None), environment.get("HOSTNAME")
    if name == "megaui-collab":
        port = str(environment.get("MEGA_COLLAB_PORT") or "")
        return (int(port) if port.isdigit() else None), environment.get("MEGA_COLLAB_BIND")
    return None, None


def _set_listen_port(service, name, *, port, bind):
    """Point one shipped application service at the port and bind its topology needs."""
    if name == "mega2":
        command = [str(item) for item in (service.get("command") or ())]
        if not command:
            return False
        for flag, value in (("-p", str(port)), ("--host", str(bind))):
            if flag in command:
                index = command.index(flag)
                if index + 1 < len(command):
                    command[index + 1] = value
            else:
                command.extend([flag, value])
        service["command"] = command
        return True
    environment = _service_environment(service, create=True)
    if name == "megaui-next":
        environment["HOSTNAME"] = str(bind)
        if port is not None:
            environment["PORT"] = str(environment.get("PORT") or port)
        return True
    if name == "megaui-collab":
        environment["MEGA_COLLAB_BIND"] = str(bind)
        return True
    return False


def _publish_to_bridge(service, name):
    """Move one host-network service onto the Compose bridge and publish its port."""
    if not _is_host_network(service):
        return False
    listen_port, _bind = _listen_port(service, name)
    service.pop("network_mode", None)
    if listen_port is None:
        return True
    _set_listen_port(service, name, port=listen_port, bind="0.0.0.0")
    service["ports"] = ["127.0.0.1:%d:%d" % (listen_port, listen_port)]
    return True


def _publish_to_host(service, name):
    """Move one bridged service onto host networking, keeping its API reachable."""
    if _is_host_network(service):
        return False
    published = _service_ports(service)
    listen_port, _bind = _listen_port(service, name)
    host_port = published[0][1] if published else listen_port
    if host_port is None:
        return False
    service.pop("ports", None)
    service["network_mode"] = "host"
    _set_listen_port(service, name, port=host_port, bind="127.0.0.1")
    return True


def _internal_endpoint_values(document):
    values = []
    services = (document or {}).get("services") or {}
    if not isinstance(services, dict):
        return values
    for name, service in sorted(services.items()):
        if not isinstance(service, dict):
            continue
        environment = service.get("environment") or {}
        if not isinstance(environment, dict):
            continue
        for key in RUSTFS_ENDPOINT_KEYS:
            if key in environment:
                values.append((name, key, str(environment[key])))
    return values


def _required_internal_endpoint(service):
    """The only internal RustFS endpoint a service on this network mode can use."""
    return HOST_RUSTFS_ENDPOINT if _is_host_network(service) else BRIDGE_RUSTFS_ENDPOINT


def _endpoint_table(services):
    """Per-service `(bridge, container_port, host_port)` for reference rewrites."""
    table = {}
    for name, service in sorted(services.items()):
        if not isinstance(service, dict):
            continue
        published = _service_ports(service)
        listen_port, _bind = _listen_port(service, name)
        if _is_host_network(service):
            port = listen_port if listen_port is not None else (published[0][1] if published else None)
            table[name] = {"bridge": False, "container": port, "host": port}
        else:
            table[name] = {
                "bridge": True,
                "container": published[0][2] if published else listen_port,
                "host": published[0][1] if published else None,
            }
    return table


def _references_peer(service, peer):
    environment = service.get("environment")
    if not isinstance(environment, dict):
        return False
    pattern = re.compile(r"(?://|@)" + re.escape(peer) + r":[0-9]")
    for key in INTERNAL_WIRING_KEYS:
        value = environment.get(key)
        if value is not None and pattern.search(str(value)):
            return True
    return False


def _ensure_host_publication(name, service, services, host_names, target_platform):
    """Publish a bridge peer on the Linux host loopback for its host-network consumers."""
    if target_platform != PLATFORM_LINUX_DOCKER or name in host_names:
        return False
    if _service_ports(service):
        return False
    consumers = [services[item] for item in sorted(host_names) if item in services]
    if not any(_references_peer(consumer, name) for consumer in consumers):
        return False
    shipped = SHIPPED_HOST_PORTS.get(name)
    if shipped is None:
        raise MigrateError(
            "NETWORK_MODE_UNSUPPORTED",
            "a host-network consumer needs %s published on the Linux host loopback" % name,
        )
    host_port, container_port = shipped
    listen_port, _bind = _listen_port(service, name)
    if listen_port is not None and listen_port != container_port:
        container_port = listen_port
    service["ports"] = ["127.0.0.1:%d:%d" % (host_port, container_port)]
    return True


def _replace_token(value, token, replacement):
    out = str(value)
    for prefix in ("://", "@"):
        out = re.sub(re.escape(prefix + token) + r"(?![0-9])", prefix + replacement, out)
    return out


def _token_present(value, token):
    return any(re.search(re.escape(prefix + token) + r"(?![0-9])", value) for prefix in ("://", "@"))


def _rewrite_reference_value(value, consumer, table, before_table, consumer_on_host):
    """Rewrite every peer `host:port` this consumer can actually reach."""
    out = str(value)
    ordered = sorted(table.items(), key=lambda item: -len(item[0]))
    for peer, info in ordered:
        if peer == consumer:
            continue
        tokens = []
        for source in (before_table.get(peer) or {}, info):
            for port in (source.get("container"), source.get("host")):
                if port and ("%s:%d" % (peer, port)) not in tokens:
                    tokens.append("%s:%d" % (peer, port))
            if source.get("host"):
                loopback = "127.0.0.1:%d" % source["host"]
                if loopback not in tokens:
                    tokens.append(loopback)
        present = [token for token in tokens if _token_present(out, token)]
        if not present:
            continue
        if consumer_on_host:
            if not info.get("host"):
                raise MigrateError(
                    "NETWORK_MODE_UNSUPPORTED",
                    "host-network service %s cannot reach %s by Compose service name"
                    % (consumer, peer),
                )
            target = "127.0.0.1:%d" % info["host"]
        else:
            if not info.get("container"):
                continue
            target = "%s:%d" % (peer, info["container"])
        for token in present:
            out = _replace_token(out, token, target)
    return out


def _rewrite_healthcheck_port(service, old_port, new_port):
    """Keep an in-container health probe pointed at the service's own listen port."""
    healthcheck = service.get("healthcheck")
    if not isinstance(healthcheck, dict):
        return False
    test = healthcheck.get("test")
    old_token, new_token = "127.0.0.1:%d" % old_port, "127.0.0.1:%d" % new_port
    if isinstance(test, list):
        healthcheck["test"] = [str(item).replace(old_token, new_token) for item in test]
        return True
    if isinstance(test, str):
        healthcheck["test"] = test.replace(old_token, new_token)
        return True
    return False


def rewrite_compose_topology(compose, *, source_platform, target_platform, project):
    """Rewrite the shipped RustFS topology for Linux Docker <-> OrbStack.

    A consumer on the Compose bridge keeps `http://rustfs:9000`; a consumer that
    runs on the Linux host network reaches the published `127.0.0.1:29000`
    instead, and every service-name reference it used to resolve by DNS is
    rewritten to the peer's host loopback publication (and back again). The
    RustFS publication follows the target platform (`127.0.0.1:29000:9000` on
    Linux, `container_name` plus the `.orb.local` name on OrbStack).
    """
    if source_platform not in DEPLOY_PLATFORMS or target_platform not in DEPLOY_PLATFORMS:
        raise MigrateError("PLATFORM_UNSUPPORTED", "unknown platform pair %r -> %r"
                           % (source_platform, target_platform))
    if not isinstance(compose, dict) or not isinstance(compose.get("services"), dict):
        raise MigrateError("RUSTFS_INTERNAL_ENDPOINT", "compose services must be a mapping")
    document = json.loads(json.dumps(compose))
    recorded = (document.get(RUSTFS_TOPOLOGY_KEY) or {}).get("platform")
    if recorded and str(recorded) != str(source_platform):
        raise MigrateError("PLATFORM_MISMATCH", "compose records platform %r, not %r"
                           % (recorded, source_platform))
    services = document["services"]
    target_host_services = set(HOST_NETWORK_SERVICES[target_platform])
    before_table = _endpoint_table(services)
    listen_before = {}
    for name, service in sorted(services.items()):
        if isinstance(service, dict):
            _service_environment(service)
            listen_before[name] = _listen_port(service, name)[0]
    for name, service in sorted(services.items()):
        if not isinstance(service, dict):
            continue
        if name in target_host_services:
            _publish_to_host(service, name)
        else:
            _publish_to_bridge(service, name)
    host_names = set(name for name, service in services.items()
                     if isinstance(service, dict) and _is_host_network(service))
    for name, service in sorted(services.items()):
        if isinstance(service, dict):
            _ensure_host_publication(name, service, services, host_names, target_platform)
    table = _endpoint_table(services)
    for name, service in sorted(services.items()):
        if not isinstance(service, dict):
            continue
        on_host = _is_host_network(service)
        environment = _service_environment(service, create=True)
        for key in INTERNAL_WIRING_KEYS:
            if key in environment:
                environment[key] = _rewrite_reference_value(
                    str(environment[key]), name, table, before_table, on_host)
        before_port = listen_before.get(name)
        after_port = _listen_port(service, name)[0]
        if before_port and after_port and before_port != after_port:
            _rewrite_healthcheck_port(service, before_port, after_port)
    internal = None
    external = rustfs_endpoint_for(target_platform, project)
    rewritten = 0
    for name, service in sorted(services.items()):
        if not isinstance(service, dict):
            continue
        environment = _service_environment(service, create=True)
        required = _required_internal_endpoint(service)
        touched = False
        for key in RUSTFS_ENDPOINT_KEYS:
            if key in environment:
                environment[key] = required
                touched = True
        for key in RUSTFS_PUBLIC_ENDPOINT_KEYS:
            if key in environment:
                environment[key] = _with_bucket_path(external, environment[key])
                touched = True
        if name == "mega2" and target_platform == PLATFORM_MACOS_ORBSTACK \
                and "MEGA_OBJECT_STORAGE__S3__ENDPOINT_URL" in environment \
                and "MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL" not in environment:
            environment["MEGA_OBJECT_STORAGE__S3__PUBLIC_ENDPOINT_URL"] = _with_bucket_path(external, None)
            touched = True
        if touched:
            rewritten += 1
            internal = required
    if rewritten == 0:
        raise MigrateError("RUSTFS_INTERNAL_ENDPOINT",
                           "compose has no service carrying the shipped RustFS S3 endpoint fields")
    rustfs = services.get("rustfs")
    if isinstance(rustfs, dict):
        if target_platform == PLATFORM_MACOS_ORBSTACK:
            rustfs["container_name"] = str(project) + "-rustfs"
            rustfs.pop("network_mode", None)
            rustfs.pop("ports", None)
        else:
            rustfs.pop("container_name", None)
            rustfs["ports"] = ["127.0.0.1:29000:9000"]
    document[RUSTFS_TOPOLOGY_KEY] = {
        "platform": target_platform,
        "project": str(project),
        "internal_endpoint": BRIDGE_RUSTFS_ENDPOINT,
        "host_endpoint": HOST_RUSTFS_ENDPOINT,
        "public_endpoint": external,
    }
    if not internal_endpoint_preserved(compose, document):
        raise MigrateError("RUSTFS_INTERNAL_ENDPOINT",
                           "topology rewrite did not preserve a valid internal RustFS endpoint")
    return document


def internal_endpoint_preserved(before, after):
    """Every internal endpoint is valid for the network mode of its own service.

    The required value is recomputed from each service's `network_mode` in
    `after` (never from the constant the rewrite just wrote), no host-network
    service may claim a Compose service name, and no internal endpoint that was
    valid in `before` may be dropped.
    """
    if not isinstance(after, dict):
        return False
    topology = after.get(RUSTFS_TOPOLOGY_KEY)
    if not isinstance(topology, dict):
        return False
    platform_name = topology.get("platform")
    if platform_name not in DEPLOY_PLATFORMS:
        return False
    project = str(topology.get("project") or "")
    if not project:
        return False
    if str(topology.get("public_endpoint") or "") != rustfs_endpoint_for(platform_name, project):
        return False
    emitted = _internal_endpoint_values(after)
    if not emitted:
        return False
    for name, _key, value in emitted:
        service = (after.get("services") or {}).get(name)
        if not isinstance(service, dict):
            return False
        if value != _required_internal_endpoint(service):
            return False
    for name, key, _value in _internal_endpoint_values(before or {}):
        service = (after.get("services") or {}).get(name)
        if not isinstance(service, dict):
            return False
        environment = service.get("environment")
        if not isinstance(environment, dict) or key not in environment:
            return False
    return True


def validate_map_image(map_image):
    """An explicit `--map-image` must be one pinned digest, never a floating tag."""
    text = str(map_image or "")
    if text != text.strip() or "\n" in text or "\r" in text or text.count("@") != 1:
        raise MigrateError("MAP_IMAGE_INVALID",
                           "--map-image needs [registry[:port]/]<repo>@sha256:<64 hex>")
    reference, digest = text.split("@", 1)
    if not MAP_IMAGE_DIGEST.fullmatch(digest):
        raise MigrateError("MAP_IMAGE_INVALID",
                           "--map-image needs [registry[:port]/]<repo>@sha256:<64 hex>")
    segments = reference.split("/")
    if ":" in segments[-1]:
        raise MigrateError("MAP_IMAGE_INVALID",
                           "--map-image needs a digest, not a tag: %r" % text)
    registry = None
    if len(segments) > 1 and ("." in segments[0] or ":" in segments[0] or segments[0] == "localhost"):
        registry, segments = segments[0], segments[1:]
    if registry is not None and not MAP_IMAGE_HOST.fullmatch(registry):
        raise MigrateError("MAP_IMAGE_INVALID", "--map-image registry %r is invalid" % registry)
    if not segments or any(not MAP_IMAGE_COMPONENT.fullmatch(part) for part in segments):
        raise MigrateError("MAP_IMAGE_INVALID",
                           "--map-image repository %r is not a valid image path" % "/".join(segments))
    return {"image": text, "repository": "/".join(segments), "registry": registry,
            "digest": digest, "platform": {"source": "map-image"}}


def canonical_index_bytes(index_document):
    """Return the exact bytes authenticated by the recorded index digest."""
    if isinstance(index_document, (bytes, bytearray)):
        return bytes(index_document)
    if isinstance(index_document, dict):
        return json.dumps(index_document, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if isinstance(index_document, os.PathLike):
        return Path(index_document).read_bytes()
    if isinstance(index_document, str):
        # The exact JSON text of an archive header; it never names a local file.
        return index_document.encode("utf-8")
    raise MigrateError("MANIFEST_INDEX_MISMATCH", "index document must be raw bytes or a JSON object")


def _valid_sha256_digest(value):
    return isinstance(value, str) and bool(re.fullmatch(r"sha256:[0-9a-f]{64}", value))


def resolve_index_platform(index_document, *, index_digest, recorded_index_digest, target_arch,
                           map_image=None):
    """Authenticate raw index bytes before selecting a Linux target descriptor.

    The recorded immutable digest is the only authority: a supplied digest that
    disagrees is refused, and a missing recorded digest is never filled from the
    supplied one. An explicit, fully validated `--map-image` is applied as
    recorded evidence (`platform.source == "map-image"`) and is never discarded.
    """
    if not _valid_sha256_digest(recorded_index_digest):
        raise MigrateError("MANIFEST_INDEX_MISMATCH", "a valid recorded sha256 index digest is required")
    if index_digest is not None and index_digest != recorded_index_digest:
        raise MigrateError("MANIFEST_INDEX_MISMATCH",
                           "supplied index digest %s is not the recorded immutable index digest %s"
                           % (index_digest, recorded_index_digest))
    raw = canonical_index_bytes(index_document)
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    if actual != recorded_index_digest:
        raise MigrateError("MANIFEST_INDEX_MISMATCH",
                           "index bytes hash to %s, not recorded %s" % (actual, recorded_index_digest))
    try:
        document = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrateError("MANIFEST_INDEX_MISMATCH", "index bytes are not valid JSON") from exc
    if not isinstance(document, dict) or document.get("schemaVersion") != 2 \
            or not isinstance(document.get("manifests"), list):
        raise MigrateError("MANIFEST_INDEX_MISMATCH", "index must be an OCI schemaVersion 2 manifest list")
    wanted = normalize_arch(target_arch)
    if wanted not in PLATFORM_ARCHITECTURES:
        raise MigrateError("PLATFORM_UNSUPPORTED", "unknown target architecture %r" % target_arch)
    child = None
    for entry in document["manifests"]:
        if not isinstance(entry, dict) or not _valid_sha256_digest(entry.get("digest")):
            raise MigrateError("MANIFEST_INDEX_MISMATCH", "index sub-manifest digest is not immutable")
        descriptor = entry.get("platform")
        if not isinstance(descriptor, dict):
            raise MigrateError("MANIFEST_INDEX_MISMATCH", "index sub-manifest has no platform descriptor")
        if descriptor.get("os") != "linux" or descriptor.get("architecture") is None:
            continue
        if normalize_arch(descriptor.get("architecture")) != wanted:
            continue
        if child is None:
            child = entry["digest"]
    if map_image is not None:
        mapped = validate_map_image(map_image)
        mapped["index_digest"] = recorded_index_digest
        mapped["index_child_digest"] = child
        mapped["platform"] = {"architecture": wanted, "os": "linux", "source": "map-image"}
        return mapped
    if child is None:
        raise MigrateError("MANIFEST_PLATFORM_MISSING",
                           "index %s carries no Linux/%s sub-manifest; pass an explicit --map-image"
                           % (recorded_index_digest, wanted))
    return {
        "digest": child,
        "platform": {"architecture": wanted, "os": "linux", "source": "index"},
        "index_digest": recorded_index_digest,
    }


def drill_export_header_metadata(header_fields=None, *, project="mega2", metadata=None):
    """Default drill-export header metadata so an importer never has to guess.

    The exporting host's platform and architecture are recorded unconditionally;
    the OCI index bytes and the compose are copied only from the caller, because
    only the caller holds them.
    """
    fields = {}
    for source in (metadata or {}, header_fields or {}):
        if not isinstance(source, dict):
            continue
        for key in DRILL_EXPORT_METADATA_KEYS:
            if key in source and source[key] is not None:
                fields[key] = source[key]
    document = fields.get("index_document")
    if document is not None:
        # The digest covers these exact bytes, so they travel as text and are never re-serialized.
        raw = canonical_index_bytes(document)
        recorded = fields.get("recorded_index_digest")
        if recorded is not None and "sha256:" + hashlib.sha256(raw).hexdigest() != recorded:
            raise MigrateError("MANIFEST_INDEX_MISMATCH", "the OCI index bytes do not hash to %s" % recorded)
        try:
            fields["index_document"] = raw.decode("utf-8")
            json.loads(fields["index_document"])
        except (UnicodeDecodeError, ValueError) as exc:
            raise MigrateError("MANIFEST_INDEX_MISMATCH",
                               "a drill header can only carry a JSON OCI index document") from exc
    try:
        fields.setdefault("source_platform", local_platform())
    except MigrateError:
        pass
    fields.setdefault("target_arch", local_arch())
    fields.setdefault("project", str(fields.get("project") or project))
    return {key: fields[key] for key in DRILL_EXPORT_METADATA_KEYS if key in fields}


def drill_drivers_from_archive(envelope, drivers):
    """Supply production remap metadata from the authenticated archive header.

    The header's recorded `target_arch` never overrides this host's own
    architecture: it is evidence about the exporting host and is kept under
    `archive_target_arch` so a conflicting pair is detected as a cross-platform
    move instead of silently selecting another host's child image. A recorded
    `target_platform` is ignored too: only this host knows where it imports.
    """
    drivers = dict(drivers or {})
    header = dict((envelope or {}).get("header") or {})
    for key in ("compose", "source_platform", "project", "image",
                "recorded_index_digest"):
        if key not in drivers and key in header:
            drivers[key] = header[key]
    if "index_document" not in drivers:
        document = header.get("index_document", header.get("index"))
        if document is not None:
            drivers["index_document"] = document
    if header.get("target_arch") and "archive_target_arch" not in drivers:
        drivers["archive_target_arch"] = header["target_arch"]
    if header.get("intranet") is True:
        drivers["intranet"] = True
    return drivers


def prepare_drill_migration(options, drivers):
    """Resolve every DL-53 input before opening, restoring or cloning anything."""
    options = options or {}
    drivers = dict(drivers or {})
    if drivers.get("_dl53_prepared") is not None:
        return drivers
    map_image = options.get("map_image") or drivers.get("map_image")
    if map_image is not None:
        validate_map_image(map_image)
    project = str(drivers.get("project") or "mega2")
    selected_image = str(drivers.get("image") or "mega2:verify-clone")
    target_arch = normalize_arch(drivers.get("target_arch") or local_arch())
    target_platform = drivers.get("target_platform") or local_platform()
    source_platform = drivers.get("source_platform") or target_platform
    archive_arch = normalize_arch(drivers.get("archive_target_arch") or "")
    cross_platform = (
        target_platform != source_platform
        or target_arch != local_arch()
        or bool(archive_arch and archive_arch != target_arch)
    )
    recorded_digest = drivers.get("recorded_index_digest")
    supplied_digest = drivers.get("index_digest")
    index_document = drivers.get("index_document", drivers.get("index_bytes"))
    platform_result = None
    if index_document is not None:
        platform_result = resolve_index_platform(
            index_document,
            index_digest=supplied_digest,
            recorded_index_digest=recorded_digest,
            target_arch=target_arch,
            map_image=map_image,
        )
    elif map_image is not None:
        platform_result = validate_map_image(map_image)
        platform_result["platform"] = {
            "architecture": target_arch, "os": "linux", "source": "map-image",
        }
        if recorded_digest is not None:
            platform_result["index_digest"] = recorded_digest
    elif recorded_digest is not None or supplied_digest is not None:
        raise MigrateError(
            "MANIFEST_INDEX_MISMATCH",
            "archive records an OCI index digest but ships no index document; pass --map-image",
        )
    elif cross_platform:
        raise MigrateError(
            "MANIFEST_INDEX_MISMATCH",
            "a cross-platform drill move needs the recorded OCI index or an explicit --map-image",
        )
    if platform_result is not None:
        if platform_result.get("image"):
            selected_image = str(platform_result["image"])
        else:
            selected_image = selected_image.split("@", 1)[0] + "@" + platform_result["digest"]
    compose = drivers.get("compose")
    if compose is not None:
        compose = rewrite_compose_topology(
            compose, source_platform=source_platform, target_platform=target_platform, project=project,
        )
    environment = {}
    if isinstance(compose, dict):
        mega2 = (compose.get("services") or {}).get("mega2") or {}
        environment = dict((mega2.get("environment") or {}))
        # The clone sits on a private bridge whatever the target platform is.
        for key in RUSTFS_ENDPOINT_KEYS:
            if environment.get(key):
                environment[key] = _with_bucket_path(BRIDGE_RUSTFS_ENDPOINT, environment[key])
    drivers.update({
        "project": project,
        "image": selected_image,
        "_dl53_prepared": {
            "image": selected_image,
            "compose": compose,
            "platform": platform_result,
            "environment": environment,
            "target_arch": target_arch,
            "source_platform": source_platform,
            "target_platform": target_platform,
        },
    })
    return drivers


DRILL_RUN_LABEL = "io.mega2.drill-run"


def drill_network_name(project, run_id):
    return "%s-drill-%s" % (project, run_id)


def _require_intranet_probe(drivers):
    """Isolation is observed, never assumed, and a library call never finds a live docker itself."""
    if drivers.get("intranet_probe") is not None or drivers.get("network_probe") is not None:
        return
    if drivers.get("probe_runner") is None:
        raise MigrateError("DRILL_NETWORK_PROBE_REQUIRED",
                           "an intranet drill needs a network probe; refusing to assume isolation")
    if not _intranet_peer_image(drivers):
        raise MigrateError("DRILL_NETWORK_PEER_REQUIRED",
                           "an intranet drill needs a RustFS image for the peer it probes")


def _intranet_peer_image(drivers):
    compose = drivers["_dl53_prepared"]["compose"] or {}
    return drivers.get("rustfs_image") or ((compose.get("services") or {}).get("rustfs") or {}).get("image")


def _drill_docker(runner, argv):
    result = runner(argv)
    if int(result.get("returncode", 1)) != 0:
        raise MigrateError("DRILL_NETWORK_SETUP_FAILED",
                           "docker %s failed: %s" % (" ".join(argv[:2]), str(result.get("stderr") or "").strip()))
    return str(result.get("stdout") or "")


def remove_drill_docker(runner, run_id):
    """Remove the containers and networks labelled with this run, and nothing else."""
    label = "label=%s=%s" % (DRILL_RUN_LABEL, run_id)
    containers = _drill_docker(runner, ["ps", "-aq", "--filter", label]).split()
    if containers:
        _drill_docker(runner, ["rm", "-f"] + containers)
    networks = _drill_docker(runner, ["network", "ls", "-q", "--filter", label]).split()
    if networks:
        _drill_docker(runner, ["network", "rm"] + networks)
    for listing in (["ps", "-aq", "--filter", label], ["network", "ls", "-q", "--filter", label]):
        left = _drill_docker(runner, listing).split()
        if left:
            raise MigrateError("DRILL_NETWORK_SETUP_FAILED",
                               "docker still lists %s of drill %s" % (",".join(left), run_id))
    return {"containers": len(containers), "networks": len(networks)}


@contextmanager
def observed_intranet(compose, drivers, *, project, run_id):
    """Yield the isolation observation of an intranet drill; its network lives exactly this long."""
    if not drivers.get("intranet"):
        yield None
        return
    approved = copy.deepcopy(compose)
    runner = None
    try:
        if drivers.get("intranet_probe") is not None:
            probe = drivers["intranet_probe"](approved)
        elif drivers.get("network_probe") is not None:
            probe = drivers["network_probe"]()
        else:
            runner = drivers["probe_runner"]
            label = "%s=%s" % (DRILL_RUN_LABEL, run_id)
            network = drill_network_name(project, run_id)
            if drivers.get("_record_docker") is not None:
                drivers["_record_docker"]()
            _drill_docker(runner, ["network", "create", "--internal", "--label", label, network])
            _drill_docker(runner, ["run", "-d", "--pull", "never", "--label", label, "--network", network,
                                   "--network-alias", "rustfs", "-e", "RUSTFS_ADDRESS=0.0.0.0:9000",
                                   str(_intranet_peer_image(drivers))])
            probe = intranet_probe(approved, runner=runner, project=project)
        assert_offline_network(probe)
        if approved != compose:
            raise MigrateError("VERIFY_CLONE_ISOLATION", "the network probe changed the configuration it approved")
        yield probe
    finally:
        if runner is not None:
            remove_drill_docker(runner, run_id)
            if drivers.get("_record_docker") is not None:
                drivers["_record_docker"](False)


def intranet_drill_compose(project, *, image, environment=None, network_name=None):
    """AC6: the drill clone runs on the internal-only subnet with outbound delivery disabled."""
    compose = verify_clone_compose(project, image=image, environment=environment)
    for service in compose["services"].values():
        service["environment"]["MEGA2_OFFLINE"] = "1"
    compose["networks"][VERIFY_CLONE_NETWORK][INTERNAL_SUBNET_KEY] = True
    if network_name:
        compose["networks"][VERIFY_CLONE_NETWORK]["name"] = str(network_name)
    if not verify_clone_is_isolated(compose):
        raise MigrateError("VERIFY_CLONE_ISOLATION", "the intranet drill clone is not network isolated")
    return compose


def _docker_probe_runner(argv):
    """Run one real `docker` probe command for the intranet isolation check."""
    try:
        result = subprocess.run(["docker", *argv], stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, check=False)
    except OSError as exc:
        raise MigrateError("DRILL_NETWORK_PROBE_REQUIRED",
                           "no docker runtime is available for the intranet probe: %s" % exc) from exc
    return {"returncode": result.returncode, "stdout": result.stdout, "stderr": result.stderr}


# curl's own exit codes. Anything else, such as docker's 125-127 for a container
# that never ran, is neither reachability nor denial.
CURL_REACHED = (0, 22)
CURL_DENIED = (6, 7, 28)


def intranet_probe(compose, *, runner=None, project="mega2"):
    """AC6: the runtime probe that observes the prepared clone on its internal network.

    It runs the exact prepared image on the clone's own `internal: true` network:
    one probe must reach the in-subnet RustFS peer, one must fail to reach the
    public internet. Any runner error is refused instead of assumed safe.
    """
    if not verify_clone_is_isolated(compose):
        raise MigrateError("VERIFY_CLONE_ISOLATION", "the intranet probe needs an isolated clone")
    if runner is None:
        if shutil.which("docker") is None:
            raise MigrateError("DRILL_NETWORK_PROBE_REQUIRED",
                               "no docker runtime is available for the intranet probe")
        runner = _docker_probe_runner
    name = "%s-%s" % (project, VERIFY_CLONE_SERVICE)
    services = compose.get("services") or {}
    if name not in services:
        raise MigrateError("VERIFY_CLONE_ISOLATION", "the intranet probe has no %s service" % name)
    image = str(services[name].get("image") or "")
    network = (compose["networks"][VERIFY_CLONE_NETWORK].get("name")
               or "%s_%s" % (project, VERIFY_CLONE_NETWORK))

    def observe(target, *retry):
        result = runner([
            "run", "--rm", "--network", network, "--pull", "never", image,
            "sh", "-c", " ".join(("curl", "-fsS", "-m", "5") + retry + ("-o", "/dev/null", target)),
        ])
        try:
            code = int(result["returncode"])
        except (KeyError, TypeError, ValueError) as exc:
            raise MigrateError("DRILL_NETWORK_PROBE_REQUIRED",
                               "the intranet probe runner gave no verdict") from exc
        if code in CURL_REACHED:
            return True
        if code in CURL_DENIED:
            return False
        raise MigrateError(
            "DRILL_NETWORK_PROBE_REQUIRED",
            "the probe of %s measured nothing (exit %d): %s" % (target, code, str(result.get("stderr") or "").strip()),
        )

    return {
        "public": observe("https://example.com/"),
        "internal": observe("http://rustfs:9000/health", "--retry", "10", "--retry-delay", "1", "--retry-connrefused"),
        "image": image,
        "network": network,
    }


def assert_offline_network(probe):
    if not isinstance(probe, dict) or probe.get("public") is not False or probe.get("internal") is not True:
        raise MigrateError("DRILL_NETWORK_NOT_ISOLATED",
                           "an intranet drill needs explicit public=False and internal=True observations")
    return True


def run_intranet_drill(options, *, drivers=None):
    """AC6: the drill import on an internal-only network whose isolation is observed first."""
    drivers = dict(drivers or {}, intranet=True)
    if (drivers.get("intranet_probe") is None and drivers.get("network_probe") is None
            and drivers.get("probe_runner") is None):
        raise MigrateError("DRILL_NETWORK_PROBE_REQUIRED",
                           "an intranet drill needs a network probe; refusing to assume isolation")
    if drivers.get("runs_root") is None and drivers.get("work_root"):
        drivers["runs_root"] = str(Path(drivers["work_root"]) / "drill-runs")
    return run_drill_import_with_ledger(options, drivers=drivers)



MIGRATE_CUTOVER_EXPORT_CLI_OPEN = True


INTERNAL_RUSTFS_ENDPOINT = "http://rustfs:9000"


LINUX_RUSTFS_ENDPOINT = "http://127.0.0.1:29000"


RUSTFS_INTERNAL_ENDPOINTS = {
    PLATFORM_LINUX_DOCKER: LINUX_RUSTFS_ENDPOINT,
    PLATFORM_MACOS_ORBSTACK: INTERNAL_RUSTFS_ENDPOINT,
}


MAP_IMAGE_REFERENCE = re.compile(r"^[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}$")


def prepare_target_preflight(gate_open=None, *, drivers=None):
    """AC4: refuse `prepare-target` while the CLI is closed, before any target TLS work.

    `gate_open` cannot open a closed snapshot: only `MIGRATE_TARGET_CLI_OPEN` does.
    """
    if not MIGRATE_TARGET_CLI_OPEN:
        raise MigrateError("MIGRATE_TARGET_NOT_YET_ENABLED",
                           "migrate prepare-target is not open in this snapshot")
    drivers = dict(drivers or {})
    check = drivers.get("target_tls_check")
    kwargs = dict(drivers.get("target_tls_kwargs") or {})
    if check is None:
        if not kwargs:
            raise MigrateError("TARGET_TLS_CHECK_REQUIRED",
                               "prepare-target needs the target TLS continuation check")
        from deploy_local.py import tls_gateway as tg
        check = tg.target_external_tls_mode
    return check(**kwargs)


PREPARE_TARGET_OP = "migrate_prepare_target"


REVOKE_CUTOVER_OP = "migrate_revoke_cutover"


PENDING_STATE = "PENDING"


REVOKED_STATE = "REVOKED"


REVOKE_SECRET_NAME = "revoke-secret.json"


REVOKE_SECRET_SCHEMA = "mega2.revoke-secret.v1"


REVOKE_SECRET_MODE = 0o600


REVOKE_SECRET_BYTES = 32


TARGET_CHALLENGE_BYTES = 32


REVOKE_COMMIT_DOMAIN = "mega2-revoke-commit-v1"


GRANT_KEY_SHA256 = re.compile(r"^[0-9a-f]{64}$")


TARGET_PREPARE_SECTION = "target_prepare"


def generate_target_challenge():
    return secrets.token_hex(TARGET_CHALLENGE_BYTES)


def revoke_commit_for(revoke_secret, *, target_id, target_challenge):
    """AC4: the single documented commitment paired with the locally written `revoke_secret`.

    One derivation for the prepare result, the target receipt, the cutover
    cross-end check and the source receipt verifier:
    the unseparated SHA-256 of `derive_revoke_commit`.
    """
    return derive_revoke_commit(str(target_id), str(target_challenge), str(revoke_secret))


def acquire_dual_locks(authority_root, manifest_path):
    """The two exclusive locks a target prepare holds: authority dir plus manifest dir.

    Any failure while opening or locking the second lock unwinds every
    descriptor this call already took, so a refused acquisition never leaves a
    lock held by the current process.
    """
    root = Path(authority_root)
    targets = [root / "authority.lock", Path(manifest_path).with_suffix(".lock")]
    handles = []
    try:
        for path in targets:
            try:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                handle = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
            except OSError as exc:
                raise MigrateError(
                    "TARGET_LOCK_UNAVAILABLE",
                    "cannot open the %s lock: %s" % (path.name, exc),
                ) from exc
            try:
                os.fchmod(handle, 0o600)
            except OSError as exc:
                os.close(handle)
                raise MigrateError(
                    "TARGET_LOCK_UNAVAILABLE",
                    "cannot secure the %s lock: %s" % (path.name, exc),
                ) from exc
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(handle)
                raise MigrateError(
                    "TARGET_LOCKS_BUSY", "another prepare or revoke holds %s" % path.name,
                ) from exc
            handles.append(handle)
    except BaseException:
        release_dual_locks(handles)
        raise
    return handles


def release_dual_locks(handles):
    for handle in handles or ():
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)
    return True


def commit_target_prepared(manifest_path, document, *, challenge, source_grant_key_sha256, target_id,
                           prepared_at=None, dir_sync=None, assets=None):
    """AC2: `sync_manifest_durable` writes `challenge_state="PENDING"` bound to the fingerprint."""
    staged = copy.deepcopy(document or {})
    staged["manifest_version"] = staged.get("manifest_version", mf.MANIFEST_VERSION)
    staged["challenge_state"] = PENDING_STATE
    staged["source_grant_key_sha256"] = str(source_grant_key_sha256)
    staged["pinned_source_grant_key_sha256"] = str(source_grant_key_sha256)
    staged[TARGET_PREPARE_SECTION] = {
        "target_id": str(target_id),
        "challenge": str(challenge),
        "source_grant_key_sha256": str(source_grant_key_sha256),
        "prepared_at": prepared_at or mf.utc_now(),
    }
    recorded = [str(item) for item in (assets or ()) if str(item)]
    if recorded:
        staged[TARGET_PREPARE_SECTION]["assets"] = recorded
    staged["active_grant"] = None
    mf.sync_manifest_durable(manifest_path, staged, dir_sync=dir_sync)
    return staged


def write_revoke_secret(authority_root, *, revoke_secret, target_id, challenge, dir_sync=None,
                        replace=os.replace):
    """AC3: atomic `0600` `revoke-secret.json` proven by a parent-directory `fsync`."""
    root = Path(authority_root)
    if root.is_symlink() or not root.is_dir():
        raise MigrateError("REVOKE_SECRET_WRITE_FAILED", "authority root must be a private directory")
    payload = json.dumps({
        "schema": REVOKE_SECRET_SCHEMA,
        "target_id": str(target_id),
        "challenge": str(challenge),
        "revoke_secret": str(revoke_secret),
    }, sort_keys=True) + "\n"
    staged = None
    try:
        handle, staged = tempfile.mkstemp(dir=str(root), prefix=".revoke-secret.", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, REVOKE_SECRET_MODE)
        replace(staged, str(root / REVOKE_SECRET_NAME))
        staged = None
        published = root / REVOKE_SECRET_NAME
        if published.is_symlink() or (published.stat().st_mode & 0o777) != REVOKE_SECRET_MODE:
            published.unlink()
            raise MigrateError("REVOKE_SECRET_WRITE_FAILED", "revoke-secret.json must be a 0600 regular file")
        try:
            (dir_sync or mf.fsync_dir)(root)
        except Exception:
            if published.exists() or published.is_symlink():
                published.unlink()
            raise
    except PermissionError as exc:
        raise MigrateError("REVOKE_SECRET_PERMISSION_DENIED",
                           "cannot write the 0600 revoke secret: %s" % exc) from exc
    except OSError as exc:
        raise MigrateError("REVOKE_SECRET_WRITE_FAILED", "cannot write the revoke secret: %s" % exc) from exc
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)
    return root / REVOKE_SECRET_NAME


def read_revoke_secret(authority_root):
    path = Path(authority_root) / REVOKE_SECRET_NAME
    if path.is_symlink() or not path.is_file():
        raise MigrateError("REVOKE_SECRET_REQUIRED", "no revoke secret at %s" % path)
    if (path.stat().st_mode & 0o777) != REVOKE_SECRET_MODE:
        raise MigrateError("REVOKE_SECRET_PERMISSION_DENIED", "revoke-secret.json must be 0600")
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema") != REVOKE_SECRET_SCHEMA or not document.get("revoke_secret"):
        raise MigrateError("REVOKE_SECRET_REQUIRED", "revoke secret document is incomplete")
    return document


def target_authority(manifest_path, op, authority_root=None, *, docker=None):
    info = mf.inspect_local_write_authority(
        manifest_path, op, read_only=True, authority_root=authority_root, docker=docker,
    )
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(error.get("code") or "WRITE_AUTHORITY_REFUSED",
                           error.get("message") or "write authority refused %s" % op)
    return info


def _prepare_fingerprint(options, document, drivers):
    fingerprint = str((options or {}).get("source_grant_key_sha256") or "")
    if not fingerprint:
        raise MigrateError("SOURCE_GRANT_KEY_REQUIRED", "prepare-target needs --source-grant-key-sha256")
    if GRANT_KEY_SHA256.fullmatch(fingerprint) is None:
        raise MigrateError("SOURCE_GRANT_KEY_INVALID",
                           "--source-grant-key-sha256 must be 64 lowercase hexadecimal characters")
    pins = [
        (document or {}).get("source_grant_key_sha256"),
        ((document or {}).get(TARGET_PREPARE_SECTION) or {}).get("source_grant_key_sha256"),
        drivers.get("observed_grant_key_sha256"),
    ]
    for observed in pins:
        if observed not in (None, "") and str(observed) != fingerprint:
            raise MigrateError("SOURCE_GRANT_KEY_MISMATCH",
                               "grant key %s does not match %s" % (observed, fingerprint))
    return fingerprint


def _canonical_prepare_manifest(manifest_path, authority_root):
    """The authoritative manifest is the one recorded under the authority root."""
    supplied = Path(str(manifest_path))
    if supplied.is_symlink() or not supplied.is_file():
        raise MigrateError("TARGET_MANIFEST_REQUIRED",
                           "prepare-target needs a readable manifest at %s" % supplied)
    canonical = Path(str(authority_root)) / mf.MANIFEST_NAME
    try:
        same = supplied.samefile(canonical)
    except OSError:
        same = False
    if not same:
        raise MigrateError(
            "TARGET_MANIFEST_NOT_CANONICAL",
            "prepare-target refuses %s; the authority root manifest is %s" % (supplied, canonical),
        )
    return canonical


def _assert_prepare_authority_root(authority_root):
    """Read-only root proof, taken before any lock file is created."""
    root = Path(str(authority_root))
    if root.is_symlink() or not root.is_dir():
        raise MigrateError("TARGET_AUTHORITY_ROOT_REQUIRED",
                           "the authority root must be a real directory")
    return root


def _load_prepare_manifest(manifest_path):
    try:
        document = mf.load_manifest(Path(manifest_path))
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    except OSError as exc:
        raise MigrateError("TARGET_MANIFEST_UNREADABLE",
                           "the target manifest cannot be read: %s" % exc) from exc
    if not document:
        raise MigrateError("TARGET_PREPARE_DRIVERS_REQUIRED",
                           "prepare-target needs a readable manifest")
    return document


def _assert_prepare_anchors(document, authority_root, docker):
    """AC1: the dual authority anchors are verified read-only, with a wired driver."""
    if docker is None:
        raise MigrateError("TARGET_AUTHORITY_REQUIRED",
                           "prepare-target requires verified dual authority anchors")
    project = str(document.get("project") or "mega2")
    try:
        mf.verify_anchors(docker, project, document["deployment_id"],
                          str(document.get("authority_root") or authority_root))
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    return True


def _prepare_target_authority(manifest_path, authority_root, docker):
    """The read-only matrix decision, with every failure mapped to a refusal."""
    try:
        return target_authority(manifest_path, PREPARE_TARGET_OP, authority_root, docker=docker)
    except MigrateError:
        raise
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    except OSError as exc:
        raise MigrateError("TARGET_AUTHORITY_UNREADABLE",
                           "the write authority cannot be inspected: %s" % exc) from exc


def _assert_prepare_eligible(document, *, manifest_path, authority_root, docker, interrupted):
    """The operation matrix plus the prepare-only states; read-only by construction."""
    state = str(document.get("challenge_state") or "clean")
    if state == PENDING_STATE:
        if not interrupted:
            raise MigrateError("AUTHORITY_STATE_BLOCKED",
                               "challenge_state=PENDING forbids migrate_prepare_target")
        return state
    _prepare_target_authority(manifest_path, authority_root, docker)
    if state == REVOKED_STATE:
        raise MigrateError("TARGET_REVOKED", "a REVOKED target cannot be prepared again")
    if document.get("active_grant") is not None:
        raise MigrateError("AUTHORITY_STATE_BLOCKED", "an active grant forbids prepare-target")
    return state


def _manifest_pairing_advanced(manifest_path, challenge):
    """True when the manifest already carries the `PENDING` pairing of this attempt."""
    try:
        current = mf.load_manifest(Path(manifest_path)) or {}
    except mf.AuthorityError:
        # An unreadable manifest must never cost the paired secret.
        return True
    return (current.get("challenge_state") == PENDING_STATE
            and str((current.get(TARGET_PREPARE_SECTION) or {}).get("challenge") or "") == challenge)


def _resume_pending_prepare(document, *, secret_path, fingerprint, target_id):
    """AC4: an interrupted prepare returns its own commitment, never a new one."""
    section = document.get(TARGET_PREPARE_SECTION) or {}
    challenge = str(section.get("challenge") or "")
    if not challenge:
        raise MigrateError("WRITE_AUTHORITY_FENCED", "the PENDING prepare has no recorded challenge")
    if str(section.get("source_grant_key_sha256") or "") != fingerprint:
        raise MigrateError("AUTHORITY_STATE_BLOCKED",
                           "challenge_state=PENDING forbids migrate_prepare_target")
    try:
        stored = read_revoke_secret(Path(secret_path).parent)
    except (MigrateError, OSError, ValueError) as exc:
        raise MigrateError(
            "REVOKE_SECRET_REQUIRED",
            "PENDING is already on disk but its original secret is lost",
        ) from exc
    paired_target = str(section.get("target_id") or target_id)
    if str(stored.get("challenge") or "") != challenge or str(stored.get("target_id") or "") != paired_target:
        raise MigrateError("REVOKE_SECRET_REQUIRED",
                           "the retained revoke secret does not pair with this PENDING manifest")
    return {
        "ok": True,
        "preflight": "PREPARE_TARGET_PREFLIGHT",
        "target_id": paired_target,
        "challenge_state": PENDING_STATE,
        "challenge": challenge,
        "source_grant_key_sha256": fingerprint,
        "revoke_secret_path": str(secret_path),
        "revoke_commit": revoke_commit_for(stored["revoke_secret"], target_id=paired_target,
                                           target_challenge=challenge),
        "recovered": True,
    }


def prepare_target(options, *, drivers=None):
    """AC1-AC4: fingerprint and dual anchors, then the durable `PENDING` and its paired secret."""
    _refuse_target_dry_run(options, "prepare-target")
    if (options or {}).get("abandon"):
        return exit_revoked(options, drivers=drivers)
    if (options or {}).get("reprepare"):
        return reprepare_target(options, drivers=drivers)
    drivers = dict(drivers or {})
    fingerprint = _prepare_fingerprint(options, {}, drivers)
    manifest_path = drivers.get("manifest_path")
    authority_root = drivers.get("authority_root")
    target_id = str(drivers.get("target_id") or "")
    if not manifest_path or not authority_root or not target_id:
        raise MigrateError("TARGET_PREPARE_DRIVERS_REQUIRED",
                           "prepare-target needs a manifest path, authority root and target id")
    manifest_path = _canonical_prepare_manifest(manifest_path, authority_root)
    root = _assert_prepare_authority_root(authority_root)
    docker = drivers.get("docker")
    secret_path = root / REVOKE_SECRET_NAME
    document = _load_prepare_manifest(manifest_path)
    project = str(document.get("project") or "mega2")
    recorded_root = str(document.get("authority_root") or "")
    fingerprint = _prepare_fingerprint(options, document, drivers)
    # DL-112: a target REVOKED through a recorded revoke is re-armed only by
    # `--reprepare`, `--abandon` or wipe; any other REVOKED state stays TARGET_REVOKED.
    if (str(document.get("challenge_state") or "clean") == REVOKED_STATE
            and document.get(TARGET_REVOKE_SECTION)):
        raise MigrateError(
            "TARGET_REPREPARE_REQUIRED",
            "a REVOKED target needs --reprepare, --abandon or wipe; plain prepare-target is refused",
        )
    interrupted = bool(mf.pending_sync(manifest_path))
    # AC1: anchors and eligibility are proven read-only, before any lock file exists.
    _assert_prepare_anchors(document, root, docker)
    _assert_prepare_eligible(document, manifest_path=manifest_path, authority_root=root,
                             docker=docker, interrupted=interrupted)
    if str(document.get("challenge_state") or "clean") != PENDING_STATE and (
        secret_path.exists() or secret_path.is_symlink()
    ):
        raise MigrateError("REVOKE_SECRET_EXISTS",
                           "an unexpected revoke secret already exists; refusing to replace it")
    handles = acquire_dual_locks(root, manifest_path)
    try:
        document = _load_prepare_manifest(manifest_path)
        if str(document.get("project") or "mega2") != project:
            raise MigrateError("TARGET_PROJECT_CHANGED",
                               "the manifest project changed under the dual locks")
        if recorded_root and str(document.get("authority_root") or "") != recorded_root:
            raise MigrateError("TARGET_AUTHORITY_ROOT_CHANGED",
                               "the manifest authority root changed under the dual locks")
        fingerprint = _prepare_fingerprint(options, document, drivers)
        if (str(document.get("challenge_state") or "clean") == REVOKED_STATE
                and document.get(TARGET_REVOKE_SECTION)):
            raise MigrateError(
                "TARGET_REPREPARE_REQUIRED",
                "a REVOKED target needs --reprepare, --abandon or wipe; plain prepare-target is refused",
            )
        # Repeat the anchor proof under the locks, before any reconciliation.
        _assert_prepare_anchors(document, root, docker)
        reconciled = False
        if mf.pending_sync(manifest_path):
            mf.complete_pending_sync(manifest_path, dir_sync=drivers.get("dir_sync"))
            reconciled = True
            document = _load_prepare_manifest(manifest_path)
        # Eligibility is inspected again after the reconciliation.
        _assert_prepare_eligible(document, manifest_path=manifest_path, authority_root=root,
                                 docker=docker, interrupted=reconciled)
        if str(document.get("challenge_state") or "clean") == PENDING_STATE:
            if not reconciled:
                raise MigrateError("AUTHORITY_STATE_BLOCKED",
                                   "challenge_state=PENDING forbids migrate_prepare_target")
            return _resume_pending_prepare(document, secret_path=secret_path,
                                           fingerprint=fingerprint, target_id=target_id)
        if secret_path.exists() or secret_path.is_symlink():
            raise MigrateError("REVOKE_SECRET_EXISTS",
                               "an unexpected revoke secret already exists; refusing to replace it")
        challenge = str(drivers.get("challenge") or generate_target_challenge())
        secret = secrets.token_hex(REVOKE_SECRET_BYTES)
        published = write_revoke_secret(root, revoke_secret=secret, target_id=target_id,
                                        challenge=challenge, dir_sync=drivers.get("dir_sync"))
        try:
            committed = commit_target_prepared(manifest_path, document, challenge=challenge,
                                               source_grant_key_sha256=fingerprint, target_id=target_id,
                                               dir_sync=drivers.get("dir_sync"),
                                               assets=drivers.get("assets"))
        except BaseException:
            # An advanced manifest keeps the secret that pairs with it.
            if not _manifest_pairing_advanced(manifest_path, challenge):
                if published.exists() or published.is_symlink():
                    published.unlink()
            raise
    finally:
        release_dual_locks(handles)
    return {
        "ok": True,
        "preflight": "PREPARE_TARGET_PREFLIGHT",
        "target_id": target_id,
        "challenge_state": committed["challenge_state"],
        "challenge": challenge,
        "source_grant_key_sha256": fingerprint,
        "revoke_secret_path": str(published),
        "revoke_commit": revoke_commit_for(secret, target_id=target_id, target_challenge=challenge),
    }


def _resolve_prepare_drivers(drivers=None):
    """Fill target drivers from the live deploy manifest when the CLI has none."""
    drivers = dict(drivers or {})
    if drivers.get("manifest_path") and drivers.get("authority_root") and drivers.get("target_id"):
        return drivers
    manifest_path = Path(drivers["manifest_path"]) if drivers.get("manifest_path") else None
    authority_root = drivers.get("authority_root")
    if manifest_path is None:
        manifest_path, authority_root = resolve_drill_manifest_path(drivers)
    if manifest_path is None:
        candidates = _live_target_manifests()
        requested = str(drivers.get("project") or os.environ.get("MEGA2_PROJECT") or "")
        if requested:
            matched = [item for item in candidates if item[0] == requested]
            if matched:
                manifest_path, authority_root = matched[0][1], matched[0][2]
            elif candidates:
                raise MigrateError(
                    "TARGET_PROJECT_MISMATCH",
                    "a live target manifest exists under another project; set MEGA2_PROJECT",
                )
        elif len(candidates) == 1:
            manifest_path, authority_root = candidates[0][1], candidates[0][2]
        elif len(candidates) > 1:
            raise MigrateError(
                "TARGET_MANIFEST_AMBIGUOUS",
                "more than one live target manifest exists; set MEGA2_PROJECT",
            )
    if manifest_path is None:
        return None
    document = mf.load_manifest(Path(manifest_path)) or {}
    target_id = str(
        drivers.get("target_id")
        or (document.get(TARGET_PREPARE_SECTION) or {}).get("target_id")
        or document.get("deployment_id")
        or ""
    )
    if not target_id:
        raise MigrateError(
            "TARGET_PREPARE_DRIVERS_REQUIRED",
            "prepare-target needs a target id on the live manifest",
        )
    drivers["manifest_path"] = str(manifest_path)
    drivers["authority_root"] = str(authority_root or Path(manifest_path).parent)
    drivers["target_id"] = target_id
    if drivers.get("docker") is None:
        drivers["docker"] = mf.DockerClient()
    return drivers


def prepare_target_command(options, *, drivers=None, out=None, err=None):
    """CLI handler for the opened `migrate prepare-target` (prepare, abandon, wipe, reprepare).

    With a valid fingerprint and no target manifest, the public entry is a
    zero-write preflight that prints `PREPARE_TARGET_PREFLIGHT` and exits 0.
    """
    out = out or sys.stdout
    options = dict(options or {})
    try:
        _refuse_target_dry_run(options, "prepare-target")
        if options.get("reprepare"):
            resolved = _resolve_prepare_drivers(drivers)
            if resolved is None:
                raise MigrateError("TARGET_PREPARE_DRIVERS_REQUIRED",
                                   "reprepare needs the live target manifest")
            result = reprepare_target(options, drivers=resolved)
        elif options.get("abandon") or options.get("wipe"):
            resolved = _resolve_prepare_drivers(drivers)
            if resolved is None:
                raise MigrateError("REVOKE_TARGET_REQUIRED",
                                   "a target exit needs the target manifest and authority root")
            result = exit_revoked(options, drivers=resolved)
        else:
            resolved = _resolve_prepare_drivers(drivers)
            if resolved is None:
                fingerprint = _prepare_fingerprint(options, {}, dict(drivers or {}))
                result = {
                    "ok": True,
                    "preflight": "PREPARE_TARGET_PREFLIGHT",
                    "source_grant_key_sha256": fingerprint,
                    "wrote": False,
                }
            else:
                result = prepare_target(options, drivers=resolved)
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err or sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


REVOKE_RECEIPT_NAME = "revoke-receipt.json"


REVOKE_RECEIPT_SCHEMA = "mega2.revoke-receipt.v1"


REVOKE_RECEIPT_MODE = 0o600


REVOKE_INCOMPLETE_STATES = ("revoking", "revoke_pending", "revoke_unfreezing")


TARGET_EXIT_MODES = ("abandon", "wipe")


def revoke_receipt_document(*, target_id, challenge, revoke_commit, revoked_at=None,
                            revoke_secret=None, target_revoke_commit=None):
    """Receipt the source unfreeze reader can consume, without putting the secret on stdout.

    `revoke_commit` is the source derivation of `derive_revoke_commit`; the
    target-local copy of the same commitment stays in `target_revoke_commit`.
    """
    document = {
        "schema": REVOKE_RECEIPT_SCHEMA,
        "target_id": str(target_id),
        "challenge": str(challenge),
        "target_challenge": str(challenge),
        "revoke_commit": str(revoke_commit),
        "revoked_at": revoked_at or mf.utc_now(),
    }
    if target_revoke_commit is not None:
        document["target_revoke_commit"] = str(target_revoke_commit)
    if revoke_secret is not None:
        document["revoke_secret"] = str(revoke_secret)
    return document


def revoke_receipt_sha256(document):
    material = json.dumps(document or {}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def write_revoke_receipt(authority_root, document, *, dir_sync=None, replace=os.replace):
    """AC4: `0600` `revoke-receipt.json` written atomically with a parent-directory `fsync`."""
    root = Path(authority_root)
    if root.is_symlink() or not root.is_dir():
        raise MigrateError("REVOKE_RECEIPT_WRITE_FAILED", "authority root must be a private directory")
    payload = json.dumps(document, indent=2, sort_keys=True) + "\n"
    staged = None
    published = root / REVOKE_RECEIPT_NAME
    try:
        handle, staged = tempfile.mkstemp(dir=str(root), prefix=".revoke-receipt.", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, REVOKE_RECEIPT_MODE)
        replace(staged, str(published))
        staged = None
        if published.is_symlink() or (published.stat().st_mode & 0o777) != REVOKE_RECEIPT_MODE:
            published.unlink()
            raise MigrateError("REVOKE_RECEIPT_WRITE_FAILED", "revoke-receipt.json must be a 0600 regular file")
        try:
            (dir_sync or mf.fsync_dir)(root)
        except Exception:
            if published.exists() or published.is_symlink():
                published.unlink()
            raise
    except PermissionError as exc:
        raise MigrateError("REVOKE_RECEIPT_PERMISSION_DENIED",
                           "cannot write the 0600 revoke receipt: %s" % exc) from exc
    except OSError as exc:
        raise MigrateError("REVOKE_RECEIPT_WRITE_FAILED", "cannot write the revoke receipt: %s" % exc) from exc
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)
    return published


def read_revoke_receipt(authority_root):
    path = Path(authority_root) / REVOKE_RECEIPT_NAME
    if path.is_symlink() or not path.is_file():
        raise MigrateError("REVOKE_RECEIPT_REQUIRED", "no revoke receipt at %s" % path)
    if (path.stat().st_mode & 0o777) != REVOKE_RECEIPT_MODE:
        raise MigrateError("REVOKE_RECEIPT_PERMISSION_DENIED", "revoke-receipt.json must be 0600")
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema") != REVOKE_RECEIPT_SCHEMA or not document.get("revoke_commit"):
        raise MigrateError("REVOKE_RECEIPT_REQUIRED", "revoke receipt document is incomplete")
    return document


def revoke_cutover(options=None, *, drivers=None):
    """AC1-AC4: `PENDING -> REVOKED` baseline revoke with a receipt and no generation bump."""
    _refuse_target_dry_run(options, "revoke-cutover")
    drivers = dict(drivers or {})
    manifest_path = drivers.get("manifest_path")
    authority_root = drivers.get("authority_root")
    if not manifest_path or not authority_root:
        raise MigrateError("REVOKE_TARGET_REQUIRED", "revoke-cutover needs the target manifest and authority root")
    document = mf.load_manifest(Path(manifest_path))
    state = str((document or {}).get("challenge_state") or "clean")
    if state in TARGET_CLOSED_STATES:
        raise MigrateError("CUTOVER_COMMITTED", "a %s target permanently refuses revoke-cutover" % state)
    if state == REVOKED_STATE:
        if _receipt_needs_reissue(manifest_path, authority_root, document):
            return reissue_revoke_receipt(
                manifest_path, authority_root, dir_sync=drivers.get("dir_sync"),
            )
        raise MigrateError(
            "AUTHORITY_STATE_BLOCKED",
            "challenge_state=REVOKED forbids migrate_revoke_cutover",
        )
    # AC1: the read-only inspection is the gate, and it admits only PENDING.
    # An orphaned pending marker makes inspect_local_write_authority refuse.
    # Recover it under the dual locks before the authority check, matching Stage 3.
    if not mf.pending_sync(Path(manifest_path)):
        target_authority(manifest_path, REVOKE_CUTOVER_OP, authority_root, docker=drivers.get("docker"))
    handles = acquire_dual_locks(authority_root, manifest_path)
    receipt_path = Path(authority_root) / REVOKE_RECEIPT_NAME
    committed = None
    receipt = None
    commit = None
    try:
        document = mf.load_manifest(Path(manifest_path))
        state = str((document or {}).get("challenge_state") or "clean")
        if state in TARGET_CLOSED_STATES:
            raise MigrateError("CUTOVER_COMMITTED", "a %s target permanently refuses revoke-cutover" % state)
        if state == REVOKED_STATE:
            if _receipt_needs_reissue(manifest_path, authority_root, document):
                return reissue_revoke_receipt(
                    manifest_path, authority_root, dir_sync=drivers.get("dir_sync"), locked=True,
                )
            raise MigrateError(
                "AUTHORITY_STATE_BLOCKED",
                "challenge_state=REVOKED forbids migrate_revoke_cutover",
            )
        if mf.pending_sync(Path(manifest_path)) and state == PENDING_STATE:
            mf.complete_pending_sync(Path(manifest_path), dir_sync=drivers.get("dir_sync"))
            document = mf.load_manifest(Path(manifest_path))
            state = str((document or {}).get("challenge_state") or "clean")
        target_authority(manifest_path, REVOKE_CUTOVER_OP, authority_root, docker=drivers.get("docker"))
        if state != PENDING_STATE:
            raise MigrateError("AUTHORITY_STATE_BLOCKED",
                               "challenge_state=%s forbids migrate_revoke_cutover" % (state or "missing"))
        if (document or {}).get("active_grant") not in (None, "", {}):
            raise MigrateError("AUTHORITY_STATE_BLOCKED", "an active grant forbids migrate_revoke_cutover")
        prepare = (document or {}).get(TARGET_PREPARE_SECTION) or {}
        secret = read_revoke_secret(authority_root)
        if str(secret.get("challenge") or "") != str(prepare.get("challenge") or ""):
            raise MigrateError("REVOKE_SECRET_MISMATCH", "the local revoke secret belongs to another challenge")
        if str(secret.get("target_id") or "") != str(prepare.get("target_id") or ""):
            raise MigrateError("REVOKE_SECRET_MISMATCH", "the local revoke secret belongs to another target")
        local_commit = revoke_commit_for(secret["revoke_secret"], target_id=secret["target_id"],
                                         target_challenge=secret["challenge"])
        commit = derive_revoke_commit(secret["target_id"], secret["challenge"], secret["revoke_secret"])
        receipt = revoke_receipt_document(
            target_id=secret["target_id"], challenge=secret["challenge"],
            revoke_commit=commit, revoke_secret=secret["revoke_secret"],
            target_revoke_commit=local_commit,
        )
        # The receipt lets the source resume, so it may only become visible once
        # REVOKED (with the receipt digest) is durable. Every earlier crash leaves
        # no receipt; every later one is repaired by the deterministic reissue.
        try:
            committed = mf.commit_target_revoked(manifest_path, document, revoke_commit=local_commit,
                                                 receipt_sha256=revoke_receipt_sha256(receipt),
                                                 challenge=secret["challenge"], target_id=secret["target_id"],
                                                 at=receipt["revoked_at"],
                                                 dir_sync=drivers.get("dir_sync"))
        except (mf.AuthorityError, mf.ManifestSyncError) as exc:
            raise MigrateError(exc.code, exc.message) from exc
        receipt_path = write_revoke_receipt(authority_root, receipt, dir_sync=drivers.get("dir_sync"))
    finally:
        release_dual_locks(handles)
    return {
        "ok": True,
        "challenge_state": committed["challenge_state"],
        "revoke_commit": commit,
        "target_revoke_commit": (committed.get(TARGET_REVOKE_SECTION) or {}).get("revoke_commit"),
        "receipt_path": str(receipt_path),
        "receipt_sha256": revoke_receipt_sha256(receipt),
        "generation": mf.current_generation(committed),
        "bumped": False,
        "reissued": False,
    }


TARGET_EXIT_JOURNAL_NAME = "target-exit.json"


TARGET_EXIT_JOURNAL_SCHEMA = "mega2.target-exit.v1"


def _exit_binding(document):
    """The REVOKED transaction one exit journal belongs to."""
    revoke = (document or {}).get(TARGET_REVOKE_SECTION) or {}
    prepare = (document or {}).get(TARGET_PREPARE_SECTION) or {}
    return {
        "target_id": str(prepare.get("target_id") or revoke.get("target_id") or ""),
        "challenge": str(prepare.get("challenge") or ""),
        "revoke_commit": str(revoke.get("revoke_commit") or ""),
        "receipt_sha256": str(revoke.get("receipt_sha256") or ""),
    }


def _load_target_exit_journal(authority_root):
    path = Path(authority_root) / TARGET_EXIT_JOURNAL_NAME
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if path.is_symlink() or not path.is_file() or (path.stat().st_mode & 0o777) != 0o600:
            raise ValueError("not a 0600 regular file")
        journal = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(journal, dict) or journal.get("schema") != TARGET_EXIT_JOURNAL_SCHEMA
                or journal.get("mode") not in TARGET_EXIT_MODES or not isinstance(journal.get("binding"), dict)):
            raise ValueError("incomplete record")
    except (OSError, ValueError) as exc:
        raise MigrateError("TARGET_EXIT_JOURNAL_INVALID", "%s is unusable: %s" % (path, exc)) from exc
    return journal


def read_target_exit_journal(authority_root, document):
    """The validated exit in progress for exactly this REVOKED transaction, else ``None``."""
    journal = _load_target_exit_journal(authority_root)
    binding = _exit_binding(document)
    if journal is None or not binding["challenge"] or journal["binding"] != binding:
        return None
    return journal


def _write_target_exit_journal(authority_root, document, mode, *, dir_sync=None):
    root = Path(authority_root)
    journal = {
        "schema": TARGET_EXIT_JOURNAL_SCHEMA,
        "mode": mode,
        "binding": _exit_binding(document),
        "at": mf.utc_now(),
    }
    staged = None
    try:
        handle, staged = tempfile.mkstemp(dir=str(root), prefix=".target-exit.", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(journal, indent=2, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, 0o600)
        os.replace(staged, str(root / TARGET_EXIT_JOURNAL_NAME))
        staged = None
        (dir_sync or mf.fsync_dir)(root)
    except OSError as exc:
        raise MigrateError("TARGET_EXIT_JOURNAL_FAILED",
                           "the target exit could not be journaled: %s" % exc) from exc
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)
    return journal


def _clear_target_exit_journal(authority_root, *, dir_sync=None):
    path = Path(authority_root) / TARGET_EXIT_JOURNAL_NAME
    try:
        path.unlink(missing_ok=True)
        (dir_sync or mf.fsync_dir)(Path(authority_root))
    except OSError as exc:
        raise MigrateError("TARGET_EXIT_JOURNAL_FAILED",
                           "the finished target exit journal remains: %s" % exc) from exc


def _committed_exit(authority_root, document):
    """An exit whose clean commit is durable but whose journal survived the crash."""
    if str((document or {}).get("challenge_state") or "clean") != "clean":
        return None
    journal = _load_target_exit_journal(authority_root)
    if journal is None:
        return None
    for entry in target_revoke_history(document):
        if (str(entry.get("challenge") or "") == str(journal["binding"].get("challenge") or "")
                and str(entry.get("revoke_commit") or "") == str(journal["binding"].get("revoke_commit") or "")):
            return journal
    return None


def wipe_target_test_stack(drivers, document=None):
    """Remove the revoke receipt, the revoke secret and every recorded test-stack asset."""
    removed = []
    authority_root = Path(drivers["authority_root"])
    for name in (REVOKE_RECEIPT_NAME, REVOKE_SECRET_NAME):
        candidate = authority_root / name
        if candidate.is_symlink() or candidate.exists():
            try:
                candidate.unlink()
            except PermissionError as exc:
                raise MigrateError("TARGET_WIPE_PERMISSION_DENIED",
                                   "cannot remove %s: %s" % (candidate, exc)) from exc
            except OSError as exc:
                raise MigrateError("TARGET_WIPE_FAILED",
                                   "cannot remove %s: %s" % (candidate, exc)) from exc
            removed.append(str(candidate))
    for asset in recorded_target_assets(document, drivers):
        if remove_drill_asset(asset):
            removed.append(str(asset))
    return sorted(removed)


def exit_revoked(options=None, *, drivers=None):
    """AC5-AC8: `--abandon` and `wipe --confirm-wipe` are the clean exits from a durable `REVOKED`.

    The receipt and secret prove the exit is legitimate, and the exit deletes
    them. The validated decision is therefore journaled first, so an
    interrupted deletion or commit resumes from the journal.
    """
    options = dict(options or {})
    _refuse_target_dry_run(options, "target exit")
    drivers = dict(drivers or {})
    if options.get("abandon") and options.get("wipe"):
        raise MigrateError("TARGET_EXIT_MODE_CONFLICT", "--abandon and --wipe are mutually exclusive")
    mode = "abandon" if options.get("abandon") else ("wipe" if options.get("wipe") else "")
    if not mode:
        raise MigrateError("TARGET_EXIT_MODE_REQUIRED", "a target exit needs --abandon or --wipe")
    if mode == "wipe" and not options.get("confirm_wipe"):
        raise MigrateError("WIPE_CONFIRM_REQUIRED", "wipe needs --confirm-wipe")
    manifest_path = drivers.get("manifest_path")
    authority_root = drivers.get("authority_root")
    if not manifest_path or not authority_root:
        raise MigrateError("REVOKE_TARGET_REQUIRED", "a target exit needs the target manifest and authority root")
    dir_sync = drivers.get("dir_sync")

    def finish_committed(document):
        """Close an exit that already reached `clean`; the marker or journal is all that is left."""
        journal = _committed_exit(authority_root, document)
        if journal is None:
            return None
        if journal["mode"] != mode:
            raise MigrateError("TARGET_EXIT_MODE_CONFLICT", "the journaled exit used --%s" % journal["mode"])
        if mf.pending_sync(Path(manifest_path)):
            try:
                mf.complete_pending_sync(Path(manifest_path), dir_sync=dir_sync)
            except (mf.ManifestSyncError, mf.AuthorityError) as exc:
                raise MigrateError(exc.code, exc.message) from exc
        _clear_target_exit_journal(authority_root, dir_sync=dir_sync)
        return {"ok": True, "mode": mode, "challenge_state": "clean", "removed": [],
                "generation": mf.current_generation(document), "resumed": True}

    document = mf.load_manifest(Path(manifest_path))
    if _committed_exit(authority_root, document) is None:
        _refuse_incomplete_target_exit(manifest_path, document)
        target_authority(manifest_path, "wipe", authority_root, docker=drivers.get("docker"))
    handles = acquire_dual_locks(authority_root, manifest_path)
    committed = None
    removed = []
    try:
        document = mf.load_manifest(Path(manifest_path))
        finished = finish_committed(document)
        if finished is not None:
            return finished
        _refuse_incomplete_target_exit(manifest_path, document)
        target_authority(manifest_path, "wipe", authority_root, docker=drivers.get("docker"))
        journal = read_target_exit_journal(authority_root, document)
        if journal is None:
            original = verified_revoke_challenge(document, authority_root)
            _write_target_exit_journal(authority_root, document, mode, dir_sync=dir_sync)
        elif journal["mode"] != mode:
            raise MigrateError("TARGET_EXIT_MODE_CONFLICT",
                               "an interrupted --%s exit must be finished first" % journal["mode"])
        else:
            original = str(journal["binding"]["challenge"])
        if mode == "wipe":
            removed = wipe_target_test_stack(drivers, document)
        else:
            removed = wipe_target_test_stack(dict(drivers, assets=[]), {"target_prepare": {}})
        try:
            committed = mf.commit_target_clean(
                manifest_path, document, mode=mode, dir_sync=dir_sync, challenge=original,
            )
        except (mf.AuthorityError, mf.ManifestSyncError) as exc:
            raise MigrateError(exc.code, exc.message) from exc
        except OSError as exc:
            raise MigrateError("TARGET_EXIT_COMMIT_FAILED",
                               "the clean target manifest was not committed: %s" % exc) from exc
        assert_revoke_history_keeps_challenge(committed, original)
        _clear_target_exit_journal(authority_root, dir_sync=dir_sync)
    finally:
        release_dual_locks(handles)
    return {
        "ok": True,
        "mode": mode,
        "challenge_state": committed["challenge_state"],
        "removed": removed,
        "generation": mf.current_generation(committed),
        "resumed": journal is not None,
    }


REVOKE_HISTORY_MISSING_CODE = "REVOKE_HISTORY_MISSING"


def target_revoke_history(document):
    """Every `revoke_history` entry recorded on the target manifest."""
    try:
        return mf.revoke_history(document)
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc


def target_revoke_history_challenges(document):
    return [str(entry.get("challenge") or "") for entry in target_revoke_history(document)]


def assert_revoke_history_keeps_challenge(document, challenge):
    """Refuse while `revoke_history` no longer carries the original `challenge`."""
    wanted = str(challenge or "")
    if not wanted or wanted not in target_revoke_history_challenges(document):
        raise MigrateError(REVOKE_HISTORY_MISSING_CODE,
                           "revoke_history does not keep the original challenge %s" % wanted)
    return True


def revoke_cutover_command(options, *, drivers=None, out=None, err=None):
    """CLI handler for the opened `migrate revoke-cutover`."""
    out = out or sys.stdout
    options = dict(options or {})
    try:
        _refuse_target_dry_run(options, "revoke-cutover")
        resolved = _resolve_prepare_drivers(drivers)
        if resolved is None:
            raise MigrateError("REVOKE_TARGET_REQUIRED",
                               "revoke-cutover needs the target manifest and authority root")
        if options.get("abandon") or options.get("wipe"):
            result = exit_revoked(options, drivers=resolved)
        else:
            result = revoke_cutover(options, drivers=resolved)
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err or sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


COMMITTING_STATE = "committing"


COMMITTED_STATE = "COMMITTED"


TARGET_REVOKE_SECTION = "target_revoke"


TARGET_CLOSED_STATES = (COMMITTING_STATE, COMMITTED_STATE)


def reissue_revoke_receipt(manifest_path, authority_root, *, dir_sync=None, locked=False):
    """AC2: persisted `REVOKED` is the re-entry criterion; it becomes durable before the receipt appears."""
    handles = [] if locked else acquire_dual_locks(authority_root, manifest_path)
    try:
        manifest = Path(manifest_path)
        document = mf.load_manifest(manifest) or {}
        if str(document.get("challenge_state") or "") != REVOKED_STATE:
            raise MigrateError("AUTHORITY_STATE_BLOCKED",
                               "challenge_state=%s forbids migrate_revoke_cutover"
                               % str(document.get("challenge_state") or "missing"))
        revoke = document.get(TARGET_REVOKE_SECTION) or {}
        prepare = document.get(TARGET_PREPARE_SECTION) or {}
        commit = str(revoke.get("revoke_commit") or "")
        recorded = str(revoke.get("receipt_sha256") or "")
        if not commit or not recorded:
            raise MigrateError("REVOKE_RECEIPT_REQUIRED", "REVOKED manifest is missing revoke metadata")
        if read_target_exit_journal(authority_root, document) is not None:
            raise MigrateError("TARGET_REVOKE_INCOMPLETE",
                               "a target exit already started; finish it with the same --abandon or --wipe")
        secret = read_revoke_secret(authority_root)
        challenge = str(revoke.get("challenge") or prepare.get("challenge") or secret.get("challenge") or "")
        target_id = str(revoke.get("target_id") or prepare.get("target_id") or secret.get("target_id") or "")
        if str(secret.get("challenge") or "") != challenge or str(secret.get("target_id") or "") != target_id:
            raise MigrateError("REVOKE_SECRET_MISMATCH", "the local revoke secret does not match the REVOKED target")
        source_commit = derive_revoke_commit(target_id, challenge, secret["revoke_secret"])
        receipt = revoke_receipt_document(
            target_id=target_id,
            challenge=challenge,
            revoke_commit=source_commit,
            revoked_at=revoke.get("at"),
            revoke_secret=secret["revoke_secret"],
            target_revoke_commit=commit,
        )
        digest = revoke_receipt_sha256(receipt)
        if digest != recorded:
            raise MigrateError(
                "REVOKE_RECEIPT_MISMATCH",
                "the recorded receipt digest does not match the REVOKED target",
            )
        existing = Path(authority_root) / REVOKE_RECEIPT_NAME
        if existing.is_symlink():
            raise MigrateError("REVOKE_RECEIPT_MISMATCH", "revoke-receipt.json must not be a symlink")
        stale = False
        if existing.is_file():
            try:
                payload = json.loads(existing.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise MigrateError("REVOKE_RECEIPT_MISMATCH", "the persisted receipt is unreadable") from exc
            observed = str(payload.get("revoke_commit") or "")
            if observed and observed != source_commit:
                raise MigrateError("REVOKE_RECEIPT_MISMATCH",
                                   "the persisted receipt does not match the REVOKED manifest")
            stale = (revoke_receipt_sha256(payload) != recorded
                     or (existing.stat().st_mode & 0o777) != REVOKE_RECEIPT_MODE)
        # REVOKED must be durable before the receipt is (re)published.
        if mf.pending_sync(manifest):
            try:
                mf.complete_pending_sync(manifest, dir_sync=dir_sync)
            except (mf.ManifestSyncError, mf.AuthorityError) as exc:
                raise MigrateError(exc.code, exc.message) from exc
        if stale or not existing.is_file():
            write_revoke_receipt(authority_root, receipt, dir_sync=dir_sync)
        published = read_revoke_receipt(authority_root)
        if revoke_receipt_sha256(published) != recorded:
            raise MigrateError("REVOKE_RECEIPT_MISMATCH", "the published receipt digest does not match the manifest")
        revoke_receipt_commit(published)
        return {
            "ok": True,
            "challenge_state": REVOKED_STATE,
            "revoke_commit": source_commit,
            "target_revoke_commit": commit,
            "receipt_path": str(existing),
            "receipt_sha256": recorded,
            "generation": mf.current_generation(document),
            "bumped": False,
            "reissued": True,
        }
    finally:
        if not locked:
            release_dual_locks(handles)


def invalidate_old_receipt(authority_root, *, dir_sync=None):
    """AC4: once the new `challenge` is committed the previous revoke receipt is void."""
    path = Path(authority_root) / REVOKE_RECEIPT_NAME
    if path.is_symlink() or path.exists():
        try:
            path.unlink()
            (dir_sync or mf.fsync_dir)(path.parent)
        except PermissionError as exc:
            raise MigrateError("REVOKE_RECEIPT_PERMISSION_DENIED",
                               "cannot void the previous revoke receipt: %s" % exc) from exc
        except OSError as exc:
            raise MigrateError("REVOKE_RECEIPT_WRITE_FAILED",
                               "cannot durably void the previous revoke receipt: %s" % exc) from exc
        return True
    return False


def reprepare_target(options=None, *, drivers=None):
    """AC3/AC4: `--reprepare` issues a fresh `challenge` and voids the old revoke receipt."""
    _refuse_target_dry_run(options, "prepare-target --reprepare")
    drivers = dict(drivers or {})
    manifest_path = drivers.get("manifest_path")
    authority_root = drivers.get("authority_root")
    if not manifest_path or not authority_root:
        raise MigrateError("TARGET_PREPARE_DRIVERS_REQUIRED",
                           "reprepare needs a manifest path and authority root")
    document = mf.load_manifest(Path(manifest_path)) or {}
    state = str(document.get("challenge_state") or "clean")
    if state in TARGET_CLOSED_STATES:
        raise MigrateError("WRITE_AUTHORITY_FENCED", "challenge_state=%s forbids --reprepare" % state)
    if state == REVOKED_STATE and mf.pending_sync(Path(manifest_path)):
        raise MigrateError(
            "TARGET_REVOKE_INCOMPLETE",
            "--reprepare refuses while the REVOKED commit is not yet durable",
        )
    if state not in (REVOKED_STATE, PENDING_STATE):
        raise MigrateError("WRITE_AUTHORITY_FENCED", "challenge_state=%s forbids --reprepare" % state)
    if state == REVOKED_STATE:
        target_authority(manifest_path, PREPARE_TARGET_OP, authority_root, docker=drivers.get("docker"))
    handles = acquire_dual_locks(authority_root, manifest_path)
    committed = None
    published = None
    voided = False
    previous = ""
    old_commit = ""
    challenge = ""
    try:
        document = mf.load_manifest(Path(manifest_path)) or {}
        state = str(document.get("challenge_state") or "clean")
        if state in TARGET_CLOSED_STATES:
            raise MigrateError("WRITE_AUTHORITY_FENCED", "challenge_state=%s forbids --reprepare" % state)
        if (options or {}).get("source_grant_key_sha256"):
            _prepare_fingerprint(options, document, drivers)
        if state == PENDING_STATE:
            if not _reprepare_recovery_needed(document, authority_root):
                raise MigrateError("WRITE_AUTHORITY_FENCED", "challenge_state=PENDING forbids --reprepare")
            committed, published, voided = _finish_reprepare(
                manifest_path, authority_root, document, dir_sync=drivers.get("dir_sync"),
            )
            challenge = str((committed.get(TARGET_PREPARE_SECTION) or {}).get("challenge") or "")
            previous = ""
            invalidated = mf.invalidated_receipts(committed)
            old_commit = invalidated[-1] if invalidated else ""
        else:
            if state != REVOKED_STATE:
                raise MigrateError("WRITE_AUTHORITY_FENCED", "challenge_state=%s forbids --reprepare" % state)
            if mf.pending_sync(Path(manifest_path)):
                raise MigrateError(
                    "TARGET_REVOKE_INCOMPLETE",
                    "--reprepare refuses while the REVOKED commit is not yet durable",
                )
            target_authority(manifest_path, PREPARE_TARGET_OP, authority_root, docker=drivers.get("docker"))
            previous = str((document.get(TARGET_PREPARE_SECTION) or {}).get("challenge") or "")
            old_commit = str((document.get(TARGET_REVOKE_SECTION) or {}).get("revoke_commit") or "")
            target_id = str(drivers.get("target_id")
                            or (document.get(TARGET_PREPARE_SECTION) or {}).get("target_id") or "")
            fingerprint = str(document.get("source_grant_key_sha256")
                              or (document.get(TARGET_PREPARE_SECTION) or {}).get("source_grant_key_sha256") or "")
            if not target_id or not previous or not fingerprint:
                raise MigrateError("TARGET_PREPARE_DRIVERS_REQUIRED",
                                   "reprepare needs the target id, prior challenge and fingerprint")
            staged = _read_next_revoke_secret(authority_root)
            if staged and str(staged.get("challenge") or "") and str(staged.get("challenge")) != previous:
                challenge = str(staged["challenge"])
            else:
                challenge = generate_target_challenge()
                if challenge == previous:
                    challenge = generate_target_challenge()
                if challenge == previous:
                    raise MigrateError("TARGET_CHALLENGE_REUSED", "--reprepare could not mint a fresh challenge")
                staged = {
                    "target_id": target_id,
                    "challenge": challenge,
                    "revoke_secret": secrets.token_hex(REVOKE_SECRET_BYTES),
                }
                _write_next_revoke_secret(
                    authority_root, revoke_secret=staged["revoke_secret"],
                    target_id=target_id, challenge=challenge,
                )
            try:
                committed = mf.commit_target_reprepared(
                    manifest_path, document, challenge=challenge, target_id=target_id,
                    source_grant_key_sha256=fingerprint, dir_sync=drivers.get("dir_sync"),
                    assets=(document.get(TARGET_PREPARE_SECTION) or {}).get("assets"),
                )
            except mf.ManifestSyncError as exc:
                raise MigrateError(exc.code, exc.message) from exc
            except mf.AuthorityError as exc:
                raise MigrateError(exc.code, exc.message) from exc
            committed, published, voided = _finish_reprepare(
                manifest_path, authority_root, committed, dir_sync=drivers.get("dir_sync"),
            )
    finally:
        release_dual_locks(handles)
    return {
        "ok": True,
        "preflight": "PREPARE_TARGET_PREFLIGHT",
        "challenge_state": committed["challenge_state"],
        "challenge": challenge,
        "previous_challenge": previous,
        "old_revoke_commit": old_commit,
        "invalidated_receipt": voided,
        "invalidated_receipts": mf.invalidated_receipts(committed),
        "revoke_commit": revoke_commit_for(
            published["revoke_secret"], target_id=published["target_id"], target_challenge=challenge,
        ),
        "generation": mf.current_generation(committed),
        "recovered": state == PENDING_STATE,
    }


CUTOVER_IMPORT_OP = "migrate_import_cutover"


CUTOVER_BUNDLE_REQUIRED_CODE = "CUTOVER_BUNDLE_REQUIRED"


CUTOVER_GRANT_REQUIRED_CODE = "CUTOVER_GRANT_REQUIRED"


CUTOVER_GRANT_FIELDS = GRANT_FIELDS


CUTOVER_CROSS_FIELDS = (
    "grant_tx_id",
    "source_deployment_id",
    "source_generation",
    "target_id",
    "target_challenge",
    "revoke_commit",
    "final_snapshot_sha256",
)


GRANT_RECEIPT_EXTRA_KEYS = ("pubkey", "signature")


CUTOVER_PAYLOAD_CHUNK = 64 * 1024


def parse_utc(text):
    """Strict `YYYY-MM-DDTHH:MM:SSZ` timestamp; any other shape fails closed."""
    raw = str(text or "")
    try:
        moment = datetime.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError) as exc:
        raise MigrateError("GRANT_FIELDS_INVALID", "grant timestamp %r is not UTC Zulu" % raw) from exc
    return moment.replace(tzinfo=datetime.timezone.utc)


def sign_cutover_grant(seed, receipt):
    """Sign the 10 fields and emit the DL-36 production receipt shape.

    The returned keys are the ones `authorize_cutover()` writes:
    `signature_hex`, `source_grant_pubkey_pem`, `source_grant_key_sha256`,
    `receipt_sha256` and `bundle_kind`.
    """
    missing = [field for field in CUTOVER_GRANT_FIELDS if (receipt or {}).get(field) in (None, "")]
    if missing:
        raise MigrateError("GRANT_FIELDS_INCOMPLETE", "grant receipt is missing %s" % ", ".join(missing))
    payload = {field: receipt.get(field) for field in CUTOVER_GRANT_FIELDS}
    public = ed25519.public_key_from_seed(bytes(seed))
    signed = dict(payload)
    signed.update({
        "signature_hex": ed25519.sign(bytes(seed), grant_signing_bytes(payload)).hex(),
        "receipt_sha256": grant_receipt_sha256(payload),
        "source_grant_key_sha256": ed25519.public_key_fingerprint(public),
        "source_grant_pubkey_pem": ed25519.encode_public_key_pem(public),
        "bundle_kind": CUTOVER_BUNDLE_KIND,
    })
    return signed


def grant_public_fingerprint(receipt):
    """SHA-256 fingerprint of the receipt public key; a bad key fails closed."""
    return receipt_public_key(receipt)[1]


def assert_three_way_pubkey_anchor(receipt, *, target_pinned, manifest_pinned, observed=None,
                                  archive_header=None):
    """AC2: receipt key, target pin, manifest pin and archive key must agree.

    This check runs before any Ed25519 verification so a swapped key is refused
    even when the signature bytes are also broken. An archive header, when
    supplied, contributes both the PEM-derived fingerprint and the declared
    `source_grant_key_sha256`.
    """
    receipt_fingerprint = grant_public_fingerprint(receipt)
    anchors = [
        ("receipt", receipt_fingerprint),
        ("target_pinned", str(target_pinned or "")),
        ("manifest_pinned", str(manifest_pinned or "")),
    ]
    if observed is not None:
        anchors.append(("observed", str(observed)))
    if archive_header is not None:
        anchors.append(("archive", archive_grant_anchor(archive_header)))
        anchors.append(("archive_declared", str((archive_header or {}).get("source_grant_key_sha256") or "")))
    for name, value in anchors:
        if len(value) != len(receipt_fingerprint) or not hmac.compare_digest(value, receipt_fingerprint):
            raise MigrateError(
                "PUBKEY_ANCHOR_MISMATCH",
                "three-way pubkey anchor diverges at %s: %s != %s"
                % (name, value or "<empty>", receipt_fingerprint),
            )
    return receipt_fingerprint


def verify_cutover_grant(receipt, *, now=None, check_ttl=True):
    """AC5/AC6: offline Ed25519 verification of the DL-36 receipt and the TTL bound."""
    receipt = dict(receipt or {})
    missing = [field for field in CUTOVER_GRANT_FIELDS if receipt.get(field) in (None, "")]
    if missing:
        raise MigrateError("GRANT_FIELDS_INCOMPLETE", "grant receipt is missing %s" % ", ".join(missing))
    unknown = sorted(set(receipt) - set(CUTOVER_GRANT_FIELDS) - set(GRANT_RECEIPT_PRODUCTION_KEYS))
    if unknown:
        raise MigrateError("GRANT_FIELDS_INVALID", "grant receipt carries unknown field(s) %s" % ", ".join(unknown))
    if str(receipt.get("bundle_kind") or CUTOVER_BUNDLE_KIND) != CUTOVER_BUNDLE_KIND:
        raise MigrateError("GRANT_FIELDS_INVALID", "grant receipt bundle_kind is not cutover")
    public, _fingerprint = receipt_public_key(receipt)
    try:
        signature = bytes.fromhex(str(receipt.get("signature_hex") or ""))
    except ValueError as exc:
        raise MigrateError("GRANT_SIGNATURE_INVALID", "grant signature is not hexadecimal") from exc
    if len(signature) != ed25519.SIGNATURE_BYTES:
        raise MigrateError("GRANT_SIGNATURE_INVALID", "grant public key or signature has the wrong length")
    payload = {field: receipt.get(field) for field in CUTOVER_GRANT_FIELDS}
    if not ed25519.verify(public, grant_signing_bytes(payload), signature):
        raise MigrateError("GRANT_SIGNATURE_INVALID", "the Ed25519 signature over the 10 fields does not verify")
    declared_digest = str(receipt.get("receipt_sha256") or "")
    if declared_digest and declared_digest != grant_receipt_sha256(payload):
        raise MigrateError("GRANT_SIGNATURE_INVALID", "receipt_sha256 does not match the 10 signed fields")
    issued = parse_utc(receipt["issued_at_utc"])
    expires = parse_utc(receipt["expires_at_utc"])
    if expires <= issued:
        raise MigrateError("GRANT_FIELDS_INVALID", "expires_at_utc must be later than issued_at_utc")
    moment = now if now is not None else datetime.datetime.now(datetime.timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    if check_ttl and moment > expires:
        raise MigrateError("GRANT_EXPIRED", "the grant receipt expired at %s" % receipt["expires_at_utc"])
    if check_ttl and moment < issued:
        raise MigrateError("GRANT_NOT_YET_VALID", "the grant receipt is not valid before %s" % receipt["issued_at_utc"])
    return payload


def streamed_payload_mac(k_mac, plaintext, *, chunk=CUTOVER_PAYLOAD_CHUNK):
    """Recompute `payload_mac` by feeding an already decrypted buffer chunk by chunk."""
    mac = hmac.new(bytes(k_mac), PAYLOAD_MAC_DOMAIN, hashlib.sha256)
    data = bytes(plaintext)
    step = max(1, int(chunk))
    for offset in range(0, len(data), step):
        mac.update(data[offset:offset + step])
    if not data:
        mac.update(b"")
    return mac.hexdigest()


def stream_decrypt_with_payload_mac(envelope, *, passphrase, iters=KDF_ITERS, chunk=CUTOVER_PAYLOAD_CHUNK,
                                    stats=None):
    """Recompute the framed snapshot and outer HMAC, then stream-decrypt and MAC."""
    try:
        header = dict((envelope or {}).get("header") or {})
        raw = (envelope or {}).get("raw_ciphertext")
        if isinstance(raw, str):
            raw = bytes.fromhex(raw)
        raw_ciphertext = bytes(raw)
        master_salt = bytes.fromhex(str(header["master_salt_hex"]))
        enc_salt = bytes.fromhex(str(header["enc_salt_hex"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "cutover envelope is malformed: %s" % exc) from exc
    if str(header.get("bundle_kind") or "") != CUTOVER_BUNDLE_KIND:
        raise MigrateError(
            CUTOVER_BUNDLE_REQUIRED_CODE,
            "bundle_kind=%r is not a cutover bundle" % header.get("bundle_kind"),
        )
    canonical = canonical_header_bytes(header)
    snapshot = final_snapshot_sha256(canonical, master_salt, enc_salt, raw_ciphertext)
    stored = str(header.get("final_snapshot_sha256") or "")
    if len(stored) != len(snapshot) or not hmac.compare_digest(snapshot, stored):
        raise MigrateError("BUNDLE_SNAPSHOT_MISMATCH", "the recomputed final_snapshot_sha256 does not match")
    k_enc, k_mac = derive_master_keys(passphrase, master_salt, iters=iters)
    verify_outer_mac(
        k_mac, canonical, master_salt, enc_salt, raw_ciphertext, snapshot, header.get("mac_hex"),
    )
    probe = salted_header_probe()
    ciphertext = restore_salted_header(probe, raw_ciphertext, enc_salt)
    mac = hmac.new(bytes(k_mac), PAYLOAD_MAC_DOMAIN, hashlib.sha256)
    digest = hashlib.sha256()
    observed = {"chunks": 0, "first_chunk": 0, "plaintext_bytes": 0, "process_alive_on_first_chunk": False}

    def on_chunk(piece, proc):
        mac.update(piece)
        digest.update(piece)
        observed["chunks"] += 1
        observed["plaintext_bytes"] += len(piece)
        if observed["chunks"] == 1:
            observed["first_chunk"] = len(piece)
            observed["process_alive_on_first_chunk"] = proc.poll() is None

    plaintext = openssl_decrypt_updating(ciphertext, k_enc, enc_salt, chunk=chunk, on_chunk=on_chunk)
    if not plaintext:
        mac.update(b"")
    recomputed = mac.hexdigest()
    expected = str(header.get("payload_mac") or "")
    if len(expected) != len(recomputed) or not hmac.compare_digest(recomputed, expected):
        raise MigrateError(
            "BUNDLE_PAYLOAD_MAC_MISMATCH",
            "the streamed payload_mac does not match the signature binding",
        )
    header["final_snapshot_sha256"] = snapshot
    if stats is not None:
        stats.update(observed)
        stats["payload_sha256"] = digest.hexdigest()
    return header, plaintext


def cutover_preflight_digest(header, *, bundle_sha256):
    """Length-frame the bundle kind, recomputed snapshot and payload digest."""
    return framed_sha256(
        str(header.get("bundle_kind") or "").encode("utf-8"),
        str(header.get("final_snapshot_sha256") or "").encode("utf-8"),
        str(bundle_sha256).encode("utf-8"),
    )


def assert_cutover_preflight(expected_digest, recomputed):
    """AC7: a preflight digest mismatch writes nothing at all."""
    left = str(expected_digest or "")
    right = str(recomputed or "")
    if len(left) != len(right) or not hmac.compare_digest(left, right):
        raise MigrateError(
            "CUTOVER_PREFLIGHT_MISMATCH",
            "the cutover preflight digest does not match; nothing was written",
        )
    return True


def cross_end_fields(payload):
    """AC8: the 7 fields that must agree across both ends of the cutover."""
    return {field: (payload or {}).get(field) for field in CUTOVER_CROSS_FIELDS}


def assert_cross_end_fields_match(payload, record):
    """AC8: compare the 7 cross-end fields one by one against the receipt record."""
    left = cross_end_fields(payload)
    right = cross_end_fields(record)
    for field in CUTOVER_CROSS_FIELDS:
        if str(left.get(field)) != str(right.get(field)):
            raise MigrateError(
                "GRANT_CROSS_FIELD_MISMATCH",
                "cross-end field %s differs: %r != %r" % (field, left.get(field), right.get(field)),
            )
    return left


def cutover_import_authority(manifest_path, authority_root=None, *, docker=None):
    """Allow verified recovery on the new primary, otherwise inspect authority."""
    document = mf.load_manifest(Path(manifest_path)) or {}
    if (str(document.get("challenge_state") or "") == CUTOVER_COMMITTED_STATE
            and not document.get("active_grant")):
        root = Path(authority_root) if authority_root is not None else Path(manifest_path).parent
        _validate_cutover_target(manifest_path, root, document)
        return {"allowed": True, "state": CUTOVER_COMMITTED_STATE, "recovery": True}
    info = mf.inspect_local_write_authority(
        manifest_path, CUTOVER_IMPORT_OP, read_only=True, authority_root=authority_root, docker=docker,
    )
    if not info.get("allowed"):
        error = info.get("error") or {}
        raise MigrateError(
            error.get("code") or "WRITE_AUTHORITY_REFUSED",
            error.get("message") or "write authority refused %s" % CUTOVER_IMPORT_OP,
        )
    return info


def read_cutover_archive(path):
    """A missing or unreadable cutover bundle refuses `CUTOVER_BUNDLE_REQUIRED`."""
    source = Path(str(path)) if path is not None else None
    if source is None or not source.is_file():
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "no cutover bundle at %s" % path)
    try:
        envelope = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "cutover bundle is unreadable: %s" % exc) from exc
    if not isinstance(envelope, dict) or not isinstance(envelope.get("header"), dict):
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "cutover bundle is missing its header")
    raw = envelope.get("raw_ciphertext")
    if isinstance(raw, str):
        try:
            envelope["raw_ciphertext"] = bytes.fromhex(raw)
        except ValueError as exc:
            raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "cutover ciphertext is not hexadecimal") from exc
    elif not isinstance(raw, (bytes, bytearray)):
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "cutover bundle is missing its ciphertext")
    return envelope


def reconcile_cutover_sync(manifest_path, authority_root, receipt, *, dir_sync=None):
    """Finish a directory sync that an interrupted cutover write left open; True when it did.

    Authority inspection refuses every operation while the marker exists, so
    the grant that wrote those bytes must be able to clear it. Only the exact
    bound grant may, under both target locks, and the bytes are not changed.
    TTL is left to the import: an expired grant still cannot pass PENDING.
    """
    path = Path(manifest_path)
    root = Path(authority_root) if authority_root is not None else path.parent
    if receipt is None or not mf.pending_sync(path):
        return False
    handles = acquire_dual_locks(root, path)
    try:
        document = _load_manifest_or_refuse(path)
        state = str(document.get("challenge_state") or "")
        stored = document.get(CUTOVER_BINDING_SECTION)
        if state not in STAGE3_FORWARD_STATES + (PENDING_STATE,) or not stored or not mf.pending_sync(path):
            return False
        _validate_stage3_location(path, root, document)
        assert_three_way_pubkey_anchor(
            receipt, target_pinned=target_grant_pin(document),
            manifest_pinned=document.get("source_grant_key_sha256"),
        )
        payload = verify_cutover_grant(receipt, check_ttl=False)
        prepare = document.get(TARGET_PREPARE_SECTION) or {}
        for name, recorded in (("target_id", prepare.get("target_id")), ("target_challenge", prepare.get("challenge"))):
            if not recorded or str(payload.get(name) or "") != str(recorded):
                raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "grant %s does not match the prepared target" % name)
        assert_binding_fields(stored, cutover_binding_from(payload, promotable_id=stored.get("promotable_id")))
        _validate_stage3_secret(root, document, receipt)
        try:
            mf.complete_pending_sync(path, dir_sync=dir_sync)
        except (OSError, mf.ManifestError, mf.AuthorityError) as exc:
            raise MigrateError(STAGE3_SYNC_PENDING, "the target directory sync is still failing") from exc
        if mf.pending_sync(path):
            raise MigrateError(STAGE3_SYNC_PENDING, "the target directory sync marker was not cleared")
        return True
    finally:
        release_dual_locks(handles)


def run_cutover_import(options, *, drivers=None, stages=None):
    """Verify authority, the three-way anchor, the grant and the bundle before any write."""
    drivers = dict(drivers or {})
    manifest_path = drivers.get("manifest_path")
    if not manifest_path:
        raise MigrateError("CUTOVER_MANIFEST_REQUIRED", "a cutover import needs the target manifest")
    document = _load_manifest_or_refuse(manifest_path)
    if reconcile_cutover_sync(manifest_path, drivers.get("authority_root"), drivers.get("grant_receipt"),
                              dir_sync=drivers.get("dir_sync")):
        document = _load_manifest_or_refuse(manifest_path)
    # AC1 runs before any bundle work, so a REVOKED target never reads an archive.
    cutover_import_authority(manifest_path, drivers.get("authority_root"), docker=drivers.get("docker"))
    envelope = read_cutover_archive((options or {}).get("archive"))
    passphrase = drivers.get("passphrase")
    if passphrase is None:
        raise MigrateError("CUTOVER_PASSPHRASE_REQUIRED", "a cutover import needs the bundle passphrase")
    receipt = drivers.get("grant_receipt")
    if receipt is None:
        raise MigrateError(CUTOVER_GRANT_REQUIRED_CODE, "a cutover import needs a signed grant receipt")
    # The three-way anchor runs first; verify_cutover_grant then checks the signature.
    state = str(document.get("challenge_state") or "")
    pin = target_grant_pin(document)
    header = dict(envelope.get("header") or {})
    # The anchor runs before the signature check and binds the archive key too.
    anchor = assert_three_way_pubkey_anchor(
        receipt,
        target_pinned=pin,
        manifest_pinned=document.get("source_grant_key_sha256"),
        observed=drivers.get("observed_grant_key_sha256"),
        archive_header=header,
    )
    # Rolling forward is exempt from the TTL only for the exact grant the target
    # bound while that grant was valid; PENDING keeps the expiry check.
    forward = state in (COMMITTING_STATE, COMMITTED_STATE, CUTOVER_COMMITTED_STATE)
    try:
        stored_binding = stored_cutover_binding(document)
    except MigrateError:
        if forward:
            raise
        # A PENDING target reports a malformed record when it binds, after the preflight.
        stored_binding = None
    payload = verify_cutover_grant(receipt, now=drivers.get("now"), check_ttl=not forward)
    if forward and stored_binding is None:
        raise MigrateError("GRANT_CONFLICT", "challenge_state=%s carries no bound cutover grant" % state)
    promotable_id = str(drivers.get("promotable_id") or (stored_binding or {}).get("promotable_id") or "")
    if stored_binding is not None:
        assert_binding_fields(stored_binding, cutover_binding_from(payload, promotable_id=promotable_id))
    decrypt_stats = {}
    header, plaintext = stream_decrypt_with_payload_mac(
        envelope, passphrase=passphrase, stats=decrypt_stats,
    )
    if str(payload.get("final_snapshot_sha256")) != str(header.get("final_snapshot_sha256")):
        raise MigrateError(
            "GRANT_CROSS_FIELD_MISMATCH",
            "cross-end field final_snapshot_sha256 differs: %r != %r"
            % (payload.get("final_snapshot_sha256"), header.get("final_snapshot_sha256")),
        )
    record = local_cross_end_record(document, header, drivers.get("authority_root"), payload)
    supplied = drivers.get("receipt_record")
    if supplied is not None:
        assert_cross_end_fields_match(record, supplied)
    assert_cross_end_fields_match(payload, record)
    payload_digest = decrypt_stats.get("payload_sha256") or hashlib.sha256(plaintext).hexdigest()
    preflight = cutover_preflight_digest(header, bundle_sha256=payload_digest)
    if drivers.get("expected_preflight_digest") is not None:
        assert_cutover_preflight(drivers["expected_preflight_digest"], preflight)
    document = _reload_cutover_snapshot(manifest_path, document)
    cutover_import_authority(manifest_path, drivers.get("authority_root"), docker=drivers.get("docker"))
    binding = None
    wrote = False
    if stages is None and drivers.get("promotable_id"):
        binding = accept_cutover_binding(
            manifest_path, receipt, promotable_id=drivers["promotable_id"],
            dir_sync=drivers.get("dir_sync"), now=drivers.get("now"),
            authority_root=drivers.get("authority_root"),
        )
        wrote = bool(binding.get("wrote"))
    result = {
        "ok": True,
        "payload": payload,
        "preflight_digest": preflight,
        "anchor": anchor,
        "header": header,
        "binding": binding,
        "wrote": wrote,
    }
    if stages is not None:
        return stages(result, document, receipt, plaintext, drivers)
    if state in (COMMITTED_STATE, CUTOVER_COMMITTED_STATE):
        result.update(finish_cutover(document, resolve_cutover_finish(document, drivers), drivers))
    return result


class ComposeServiceControl:
    """Start and observe one compose service of the target project."""

    def __init__(self, docker, project, service, *, authority_root, compose_file=None):
        self.docker = docker
        self.project = str(project)
        self.service = str(service)
        self.authority_root = Path(authority_root)
        self.compose_file = compose_file

    def files(self):
        compose = br._find_production_compose(self.authority_root, self.compose_file)
        if compose is None:
            raise MigrateError("CUTOVER_DRIVERS_REQUIRED",
                               "no production compose file to start %s from" % self.service)
        return [str(compose), str(self.authority_root / PINNED_OVERRIDE_NAME)]

    def running(self):
        rc, out, err = _docker_tag_run(self.docker, [
            "ps", "--quiet", "--filter", "status=running",
            "--filter", "label=com.docker.compose.project=%s" % self.project,
            "--filter", "label=com.docker.compose.service=%s" % self.service,
        ])
        if rc != 0:
            raise MigrateError("CUTOVER_SERVICE_UNPROVABLE",
                               "cannot read whether %s is running: %s" % (self.service, err.strip()))
        return bool(out.strip())

    def start(self):
        argv = ["compose"]
        for name in self.files():
            argv.extend(["-f", name])
        argv.extend(["-p", self.project, "up", "-d", "--no-deps", "--pull", "never", self.service])
        rc, out, err = _docker_tag_run(self.docker, argv)
        if rc != 0:
            raise MigrateError("CUTOVER_SERVICE_START_FAILED",
                               "cannot start %s: %s" % (self.service, (err or out).strip()))
        return self.service


OUTBOX_SERVICE = "mega2"


GATEWAY_SERVICE = "nginx"


def target_service_images(document, docker):
    """`{service: image id}` of a target, from the `pinned_images` its own deployment recorded.

    An entry is a reference string or an object. One that names no image id but
    a repository digest is resolved in the local engine, never pulled.
    """
    pinned = document.get("pinned_images") or {}
    if not pinned:
        return pinned_image_ids(document)
    services = {}
    for service, entry in sorted(pinned.items()):
        fields = entry if isinstance(entry, dict) else {"reference": entry}
        named = [str(fields.get(key) or "") for key in ("image_id", "id", "reference", "image", "image_ref", "digest")]
        ids = [item for item in named[:3] if IMMUTABLE_IMAGE_ID.match(item)]
        if ids:
            services[service] = ids[0]
            continue
        references = [item for item in named[2:5] if re.search(r"@sha256:[0-9a-f]{64}$", item)]
        if not references:
            raise MigrateError("PIN_SERVICES_REQUIRED", "pinned_images.%s names no immutable image" % service)
        rc, out, err = _docker_tag_run(docker, ["image", "inspect", "--format", "{{.Id}}", references[0]])
        if rc != 0 or IMMUTABLE_IMAGE_ID.match(str(out or "").strip()) is None:
            raise MigrateError("PIN_SERVICES_REQUIRED", "the pinned image of %s is not in the local engine: %s"
                               % (service, str(err or "").strip()))
        services[service] = str(out).strip()
    return services


def resolve_cutover_finish(document, drivers):
    """Resolve and check every dependency of the last steps, before any of them writes."""
    drivers = drivers or {}
    root = Path(drivers.get("manifest_path")).parent
    project = str((document or {}).get("project") or "mega2")
    docker = drivers.get("docker") or mf.DockerClient()
    services = drivers.get("services") or target_service_images(document or {}, docker)
    if not services:
        raise MigrateError("PIN_SERVICES_REQUIRED", "cutover import needs immutable service image ids")
    seed = drivers.get("authority_seed")
    if seed is None:
        try:
            seed = load_grant_key(root)["seed"]
        except MigrateError as exc:
            if exc.code != "GRANT_KEY_MISSING":
                raise
            # A fresh target has no signing key yet; `finish_cutover` mints it.
    starter, worker_running = drivers.get("outbox_starter"), drivers.get("outbox_probe")
    if (starter is None) != (worker_running is None):
        raise MigrateError("CUTOVER_DRIVERS_REQUIRED",
                           "the outbox starter and its running-worker probe must be supplied together")
    if starter is None:
        control = ComposeServiceControl(docker, project, OUTBOX_SERVICE, authority_root=root,
                                        compose_file=drivers.get("compose_file"))
        control.files()
        starter, worker_running = control.start, control.running
    nginx = drivers.get("nginx_starter")
    if nginx is None and drivers.get("outbox_starter") is None:
        gateway = ComposeServiceControl(docker, project, GATEWAY_SERVICE, authority_root=root,
                                        compose_file=drivers.get("compose_file"))
        if GATEWAY_SERVICE in services:
            nginx = gateway.start
    return {"services": services, "docker": docker, "seed": seed, "starter": starter,
            "probe": worker_running, "nginx": nginx, "project": project}


def finish_cutover(document, ready, drivers):
    """Pins, the signed `cutover_committed`, the outbox and nginx, in that order."""
    manifest_path = drivers["manifest_path"]
    dir_sync = drivers.get("dir_sync")
    seed = ready["seed"]
    if seed is None:
        root = Path(manifest_path).parent
        write_grant_key_file(grant_key_path(root), secrets.token_bytes(32))
        seed = load_grant_key(root)["seed"]
    result = {"pins": pin_project_current(ready["docker"], project=ready["project"], services=ready["services"])}
    result["commit"] = commit_cutover_committed(
        manifest_path, dir_sync=dir_sync, seed=seed, services=ready["services"],
    )
    result["outbox"] = start_production_outbox(
        manifest_path, ready["starter"], probe=ready["probe"], dir_sync=dir_sync,
    )
    if ready["nginx"] is not None:
        result["nginx"] = open_production_nginx(manifest_path, ready["nginx"])
    if drivers.get("source_manifest"):
        result["source"] = seal_source_migrated_out(drivers["source_manifest"], dir_sync=dir_sync)
    return result


CUTOVER_STAGE_DRIVERS = ("pg", "start_clone", "destroy_clone")


CUTOVER_ACTIVATION_DRIVERS = ("official_address", "rebind", "active_root")


def _require_cutover_drivers(drivers, names):
    missing = [name for name in names if drivers.get(name) in (None, "")]
    if missing:
        raise MigrateError("CUTOVER_DRIVERS_REQUIRED",
                           "this target cannot run the cutover stages; not available: %s" % ", ".join(missing))


def cutover_promotable_root(authority_root, promotable_id):
    """The load destination owned by one bound promotable id."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", str(promotable_id or "")) is None:
        raise MigrateError(PROMOTABLE_PAYLOAD_REQUIRED, "the promotable id is not a safe directory name")
    return Path(authority_root) / "promotable" / str(promotable_id)


def load_bound_promotable(authority_root, plaintext, *, promotable_id, verify_clone_id, pg=None):
    """Load the authenticated payload; an earlier load of the same bound id is replaced."""
    destination = cutover_promotable_root(authority_root, promotable_id)
    parent = destination.parent
    if parent.is_symlink() or destination.is_symlink():
        raise MigrateError("PROMOTABLE_SYMLINK", "the promotable load directory must not be a symlink")
    parent.mkdir(mode=0o700, exist_ok=True)
    source = Path(tempfile.mkdtemp(prefix=".cutover-source-", dir=str(parent)))
    try:
        safe_extract_tar(plaintext, source)
        if destination.exists():
            # Only this binding ever writes this name, and the target is still
            # PENDING, so the earlier attempt is ours and nothing uses it.
            shutil.rmtree(str(destination))
        return mount_promotable(source, destination, promotable_id=promotable_id,
                                verify_clone_id=verify_clone_id, pg=pg)
    finally:
        shutil.rmtree(str(source), ignore_errors=True)


def install_provenance_anchor(authority_root, promotable_root):
    """Carry the loaded source anchor into the target's `provenance/`, never over another one."""
    source = Path(promotable_root) / PROVENANCE_DIR / PROVENANCE_ANCHOR_NAME
    destination = Path(authority_root) / PROVENANCE_DIR / PROVENANCE_ANCHOR_NAME
    if source.is_symlink() or not source.is_file():
        raise MigrateError("PROVENANCE_ANCHOR_REQUIRED", "the loaded promotable has no source authority anchor")
    payload = source.read_bytes()
    if destination.is_symlink():
        raise MigrateError("AUTHORITY_CONFLICT", "the provenance anchor must not be a symlink")
    if destination.exists():
        if destination.read_bytes() != payload:
            raise MigrateError("AUTHORITY_CONFLICT", "another source authority anchor is already recorded")
        return str(destination)
    destination.parent.mkdir(mode=0o700, exist_ok=True)
    _atomic_private_write(destination, payload)
    return str(destination)


def run_cutover_stages(result, document, receipt, plaintext, drivers):
    """PENDING or an interrupted later state, through to `cutover_committed`.

    Every driver of the remaining steps is resolved before the first write. The
    promotable id is persisted with the grant binding, so each retry continues
    with the same payload directory and the state on disk decides the next step.
    """
    drivers = dict(drivers)
    path = Path(drivers["manifest_path"])
    drivers["authority_root"] = str(drivers.get("authority_root") or path.parent)
    state = str(document.get("challenge_state") or "")
    pending = state == PENDING_STATE
    ready = resolve_cutover_finish(document, drivers)
    if state in (PENDING_STATE, COMMITTING_STATE):
        _require_cutover_drivers(
            drivers, (CUTOVER_STAGE_DRIVERS if pending else ()) + CUTOVER_ACTIVATION_DRIVERS)
        official_address_text(drivers["official_address"])
    with cutover_attempt_lock(path.parent):
        # Another attempt may have finished between the inspection and this lock.
        document = _reload_cutover_snapshot(path, document)
        return _run_cutover_stages_locked(result, document, receipt, plaintext, drivers, ready)


CUTOVER_ATTEMPT_LOCK_NAME = "cutover-import.lock"


@contextmanager
def cutover_attempt_lock(authority_root):
    """One import attempt per target, from the binding through the activation.

    The promotable directory is named by the binding, so a second attempt with
    the same grant would replace the tree the first one is verifying.
    """
    path = Path(authority_root) / CUTOVER_ATTEMPT_LOCK_NAME
    try:
        handle = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as exc:
        raise MigrateError("TARGET_LOCK_UNAVAILABLE", "cannot open %s: %s" % (path.name, exc)) from exc
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise MigrateError("CUTOVER_ATTEMPT_ACTIVE", "another cutover import of this target is running") from exc
        yield
    finally:
        os.close(handle)


def _run_cutover_stages_locked(result, document, receipt, plaintext, drivers, ready):
    path = Path(drivers["manifest_path"])
    root = path.parent
    state = str(document.get("challenge_state") or "")
    pending = state == PENDING_STATE
    stored = stored_cutover_binding(document)
    members = tar_member_names(plaintext)
    # Every restart authenticates the same archive again, so the binding
    # requirement comes from its content and never from a caller's word.
    identity_bound = archive_has_physical_identity(members, result["header"])
    if pending:
        receipt_path = root / REVOKE_RECEIPT_NAME
        if receipt_path.exists() or receipt_path.is_symlink():
            raise MigrateError("TARGET_REVOKE_INCOMPLETE",
                               "a revoke receipt exists; this target must not enter the cutover")
        if not members:
            raise MigrateError("ARCHIVE_TAR_UNSAFE", "the cutover payload is not a readable archive")
        assert_identity_rebind_supported(members, support=drivers.get("identity_rebind_support"),
                                         header=result["header"])
        address = drivers.get("target_server_address")
        if identity_bound or address:
            result["gc06"] = gc06_rebind_stub(
                members=members, target_server_address=address, support=drivers.get("identity_rebind_support"))
        promotable_id = str((stored or {}).get("promotable_id") or drivers.get("promotable_id")
                            or "promotable-" + secrets.token_hex(8))
        cutover_promotable_root(root, promotable_id)
        result["binding"] = accept_cutover_binding(
            path, receipt, promotable_id=promotable_id, dir_sync=drivers.get("dir_sync"),
            now=drivers.get("now"), authority_root=drivers["authority_root"],
        )
        result["wrote"] = bool(result["binding"].get("wrote"))
        clone_id = allocate_verify_clone_id(drivers.get("verify_clone_id"))
        result["promotable"] = load_bound_promotable(
            root, plaintext, promotable_id=promotable_id, verify_clone_id=clone_id, pg=drivers["pg"])
        result["stage12"] = run_cutover_stage12(
            clone_id, drivers=dict(drivers, promotable_id=promotable_id), project=ready["project"],
            image=drivers.get("image") or "mega2:verify-clone", target_server_address=address,
        )
    else:
        promotable_id = str((stored or {}).get("promotable_id") or "")
    if state in (PENDING_STATE, COMMITTING_STATE):
        promotable_root = cutover_promotable_root(root, promotable_id)
        result["stage3"] = enter_stage3(
            path, root, receipt, now=drivers.get("now"), promotable_id=promotable_id,
            dir_sync=drivers.get("dir_sync"), docker=drivers.get("docker"),
        )
        install_provenance_anchor(root, promotable_root)
        result["activation"] = activate_promotable(
            path, official_address=drivers["official_address"], rebind=drivers["rebind"],
            dir_sync=drivers.get("dir_sync"), promotable_root=promotable_root,
            active_root=drivers["active_root"], authority_root=root, identity_bound=identity_bound,
        )
        document = _load_manifest_or_refuse(path)
    result.update(finish_cutover(document, ready, drivers))
    return result


def cutover_import_command(options, *, drivers=None, out=None, err=None):
    """Opened `migrate import --intent=cutover`. A missing bundle is `CUTOVER_BUNDLE_REQUIRED`."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        if (options or {}).get("dry_run"):
            raise MigrateError("DRY_RUN_UNSUPPORTED", "migrate import does not support --dry-run")
        archive = (options or {}).get("archive")
        if not archive or not Path(str(archive)).is_file():
            raise MigrateError(
                CUTOVER_BUNDLE_REQUIRED_CODE,
                "migrate import --intent=cutover needs a cutover bundle",
            )
        drivers = dict(drivers or {})
        if drivers.get("docker") is None:
            # The authority inspection of a prepared target needs the live anchor.
            drivers["docker"] = mf.DockerClient()
        if drivers.get("target_server_address") is None and (options or {}).get("target_server_address"):
            drivers["target_server_address"] = options["target_server_address"]
        if not drivers.get("manifest_path"):
            manifest_path, authority_root = resolve_drill_manifest_path(drivers)
            if manifest_path:
                drivers["manifest_path"] = str(manifest_path)
                drivers["authority_root"] = str(authority_root)
        if drivers.get("grant_receipt") is None and (options or {}).get("grant_receipt"):
            drivers["grant_receipt"] = options["grant_receipt"]
        if drivers.get("grant_receipt") is not None:
            drivers["grant_receipt"] = _load_grant_receipt(drivers["grant_receipt"])
        if drivers.get("passphrase") is None and (
                (options or {}).get("passphrase_file") or (options or {}).get("passphrase_fd") is not None):
            drivers["passphrase"] = _passphrase_from_options(options, drivers)
        result = run_cutover_import(options, drivers=drivers, stages=run_cutover_stages)
    except (MigrateError, mf.AuthorityError) as exc:
        print(json.dumps(_cli_refusal(exc).as_dict()), file=err)
        return 2
    print(json.dumps(result, sort_keys=True, default=str), file=out)
    return 0


BINDING_FIELDS = mf.CUTOVER_BINDING_FIELDS


CUTOVER_BINDING_SECTION = mf.CUTOVER_BINDING_SECTION


PROMOTABLE_MOUNT = "/var/lib/mega2"


GC06_STUB = "GC-06"


def receipt_sha256_for(receipt):
    """SHA-256 of the canonical 10-field signing bytes. This is not the signature."""
    return hashlib.sha256(grant_signing_bytes(receipt)).hexdigest()


def cutover_binding_from(receipt, *, promotable_id, receipt_sha256=None):
    """The durable 5-tuple: grant id, both UTC stamps, receipt digest, promotable id."""
    digest = receipt_sha256 if receipt_sha256 is not None else receipt_sha256_for(receipt)
    binding = {
        "grant_tx_id": str((receipt or {}).get("grant_tx_id") or ""),
        "issued_at_utc": str((receipt or {}).get("issued_at_utc") or ""),
        "expires_at_utc": str((receipt or {}).get("expires_at_utc") or ""),
        "receipt_sha256": str(digest),
        "promotable_id": str(promotable_id or ""),
    }
    missing = [field for field in BINDING_FIELDS if not binding[field]]
    if missing:
        raise MigrateError("GRANT_FIELDS_INCOMPLETE", "cutover binding is missing %s" % ", ".join(missing))
    return binding


def assert_binding_fields(stored, incoming):
    """AC2: any one of the five bound fields disagreeing is GRANT_CONFLICT."""
    for field in BINDING_FIELDS:
        left = str((stored or {}).get(field) or "")
        right = str((incoming or {}).get(field) or "")
        if left != right:
            raise MigrateError(
                "GRANT_CONFLICT",
                "bound field %s conflicts (%r != %r)" % (field, left, right),
            )
    return True


def accept_cutover_binding(manifest_path, receipt, *, promotable_id, dir_sync=None, now=None,
                          authority_root=None):
    """AC1/AC2: persist the 5-tuple once under the dual locks; a later conflict writes nothing."""
    path = Path(manifest_path)
    root = Path(authority_root) if authority_root else path.parent
    handles = acquire_dual_locks(root, path)
    try:
        document = _load_manifest_or_refuse(path)
        state = str(document.get("challenge_state") or "clean")
        if state == "REVOKED":
            raise MigrateError("TARGET_REVOKED", "the target challenge is REVOKED; reprepare before binding")
        if state != PENDING_STATE:
            raise MigrateError("WRITE_AUTHORITY_FENCED", "challenge_state=%s forbids cutover binding" % state)
        pin = target_grant_pin(document)
        assert_three_way_pubkey_anchor(
            receipt,
            target_pinned=pin,
            manifest_pinned=document.get("source_grant_key_sha256"),
        )
        payload = verify_cutover_grant(receipt, now=now)
        prepare = document.get(TARGET_PREPARE_SECTION) or {}
        recorded_challenge = str(prepare.get("challenge") or "")
        recorded_target = str(prepare.get("target_id") or "")
        if not recorded_challenge or not recorded_target:
            raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "target_prepare is missing target_id or challenge")
        if str(payload.get("target_challenge") or "") != recorded_challenge:
            raise MigrateError(
                "GRANT_CROSS_FIELD_MISMATCH",
                "grant target_challenge does not match the prepared challenge",
            )
        if str(payload.get("target_id") or "") != recorded_target:
            raise MigrateError(
                "GRANT_CROSS_FIELD_MISMATCH",
                "grant target_id does not match the prepared target",
            )
        incoming = cutover_binding_from(payload, promotable_id=promotable_id)
        stored = stored_cutover_binding(document)
        if stored is not None:
            assert_binding_fields(stored, incoming)
            if mf.pending_sync(path):
                try:
                    mf.complete_pending_sync(path, dir_sync=dir_sync)
                except (OSError, mf.ManifestSyncError, mf.ManifestError, mf.AuthorityError) as exc:
                    raise MigrateError(
                        _binding_sync_code(exc),
                        "cutover binding reentry is waiting for directory sync",
                    ) from exc
            if mf.pending_sync(path):
                raise MigrateError("MANIFEST_SYNC_PENDING", "cutover binding reentry left a pending sync marker")
            reloaded = _load_manifest_or_refuse(path)
            confirmed = stored_cutover_binding(reloaded) or {}
            assert_binding_fields(confirmed, incoming)
            return {
                "reentry": True,
                "binding": {field: confirmed.get(field) for field in BINDING_FIELDS},
                "wrote": False,
            }
        staged = copy.deepcopy(document)
        staged["manifest_version"] = staged.get("manifest_version", mf.MANIFEST_VERSION)
        staged[CUTOVER_BINDING_SECTION] = incoming
        staged["generation"] = document.get("generation", 0)
        try:
            mf.sync_manifest_durable(path, staged, dir_sync=dir_sync)
        except (OSError, mf.ManifestSyncError, mf.AuthorityError, mf.ManifestError) as exc:
            raise MigrateError(_binding_sync_code(exc), str(exc)) from exc
        if mf.pending_sync(path):
            raise MigrateError("MANIFEST_SYNC_PENDING", "cutover binding is waiting for directory sync")
        loaded = _load_manifest_or_refuse(path)
        if str(loaded.get("challenge_state") or "") == "REVOKED":
            raise MigrateError("TARGET_REVOKED", "the target became REVOKED while the binding was written")
        confirmed = stored_cutover_binding(loaded) or {}
        assert_binding_fields(confirmed, incoming)
        return {"reentry": False, "binding": incoming, "wrote": True}
    finally:
        release_dual_locks(handles)


def allocate_verify_clone_id(supplied=None):
    if supplied:
        supplied = str(supplied)
        cutover_verify_clone_network(supplied)
        return supplied
    return "verify-clone-" + secrets.token_hex(8)


def stage12_verify_clone(project, *, image, verify_clone_id, stage, target_server_address=None):
    """One isolated subnet identified by the same verify_clone_id at both stages."""
    compose = verify_clone_compose(project, image=image, target_server_address=target_server_address)
    network = cutover_verify_clone_network(verify_clone_id)
    for service in (compose.get("services") or {}).values():
        service["networks"] = [network]
    compose["networks"] = {network: {"internal": True, INTERNAL_SUBNET_KEY: True}}
    compose["verify_clone_id"] = str(verify_clone_id)
    compose["stage"] = int(stage)
    compose["project"] = "cutover-%s" % str(verify_clone_id)
    if not verify_clone_is_isolated(compose):
        raise MigrateError("VERIFY_CLONE_ISOLATION", "the cutover verify-clone is not network isolated")
    return compose


def stage12_pair(project, *, image, verify_clone_id, target_server_address=None):
    """AC8: Stage 1 and Stage 2 reuse one verify_clone_id and one internal subnet."""
    first = stage12_verify_clone(project, image=image, verify_clone_id=verify_clone_id, stage=1,
                                 target_server_address=target_server_address)
    second = stage12_verify_clone(project, image=image, verify_clone_id=verify_clone_id, stage=2,
                                  target_server_address=target_server_address)
    if first["verify_clone_id"] != second["verify_clone_id"]:
        raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "stage 1 and stage 2 must share one verify_clone_id")
    if first["networks"] != second["networks"]:
        raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "stage 1 and stage 2 left the isolated subnet")
    return {"verify_clone_id": str(verify_clone_id), "stage1": first, "stage2": second}


def gc06_rebind_stub(*, members, target_server_address, support):
    """AC4: GC-06 stub checked before verify-clone. The live positive case is DEFER-DL-04."""
    members = list(members)
    if archive_has_physical_identity(members) and not support:
        raise MigrateError(
            "MEGA2_IDENTITY_REBIND_UNSUPPORTED",
            "cutover rebind needs DEP-DL-07 rebind-storage-identity before verify-clone",
        )
    if not target_server_address:
        raise MigrateError("TARGET_SERVER_ADDRESS_REQUIRED", "cutover rebind needs --target-server-address")
    return {
        "stub": GC06_STUB,
        "target_server_address": str(target_server_address),
        "applied": True,
        "real_positive": False,
        "primitive": "rebind-storage-identity",
    }


def begin_cutover_verify_clone(members, *, support, target_server_address=None, project="mega2",
                               image="mega2:verify-clone", drivers=None):
    """AC3/AC4: identity rebind and the GC-06 stub both run before verify-clone starts."""
    drivers = drivers if drivers is not None else {}
    events = drivers.setdefault("events", [])
    members = list(members)
    if archive_has_physical_identity(members):
        assert_identity_rebind_supported(members, support=support)
        if not target_server_address:
            raise MigrateError(
                "TARGET_SERVER_ADDRESS_REQUIRED",
                "a physically bound cutover archive needs --target-server-address before verify-clone",
            )
    stub = None
    if target_server_address:
        stub = gc06_rebind_stub(members=members, target_server_address=target_server_address, support=support)
        events.append("gc06")
    verify_clone_id = allocate_verify_clone_id(drivers.get("verify_clone_id"))
    compose = stage12_verify_clone(
        project, image=image, verify_clone_id=verify_clone_id, stage=1,
        target_server_address=target_server_address,
    )
    events.append("verify-clone")
    liveness = run_cutover_liveness(verify_clone_id, drivers=drivers)
    events.append("liveness")
    return {
        "events": list(events),
        "stub": stub,
        "verify_clone_id": verify_clone_id,
        "compose": compose,
        "liveness": liveness,
    }


def normalize_promotable_modes(root, *, chmod=os.chmod):
    """Give the promotable payload the drill POSIX modes (dirs 0755, files 0644); refuse symlinks."""
    root = Path(root)
    for path in sorted(root.rglob("*")) + [root]:
        if path.is_symlink():
            raise MigrateError("PROMOTABLE_SYMLINK", "promotable load refuses symlink %s" % path)
        chmod(path, DRILL_POSIX_DIR_MODE if path.is_dir() else DRILL_POSIX_FILE_MODE)


def mount_promotable(source_root, target_root, *, promotable_id, verify_clone_id, pg=None):
    """AC5/AC6/AC7: writable /var/lib/mega2, provenance-only source anchor, outbox left stopped."""
    source = Path(source_root)
    target = Path(target_root)
    if not source.is_dir() or source.is_symlink():
        raise MigrateError("PROMOTABLE_SOURCE_REQUIRED", "promotable load needs a real source directory")
    if _promotable_paths_overlap(source, target):
        raise MigrateError("PROMOTABLE_ROOTS_OVERLAP", "promotable source and target roots overlap")
    if target.exists() or target.is_symlink():
        raise MigrateError(
            "PROMOTABLE_TARGET_EXISTS",
            "promotable load refuses an existing destination and leaves it untouched",
        )
    before = _promotable_outbox_snapshot(pg) if pg is not None else None
    mounted = {
        "promotable_id": str(promotable_id),
        "verify_clone_id": str(verify_clone_id),
        "payload_root": str(target.joinpath(*[part for part in PROMOTABLE_MOUNT.split("/") if part])),
        "provenance": [str(target / PROVENANCE_DIR / PROVENANCE_ANCHOR_NAME)],
        "outbox_started": False,
        "writable": True,
    }
    staging = _promotable_staging_dir(target.parent)
    try:
        payload_root = staging.joinpath(*[part for part in PROMOTABLE_MOUNT.split("/") if part])
        provenance = staging / PROVENANCE_DIR
        anchor_dest = provenance / PROVENANCE_ANCHOR_NAME
        found_anchor = False
        payload_root.mkdir(parents=True, exist_ok=False)
        provenance.mkdir(parents=True, exist_ok=False)
        for path in sorted(item for item in source.rglob("*") if item.is_file() or item.is_symlink()):
            if path.is_symlink():
                raise MigrateError("PROMOTABLE_SYMLINK", "promotable load refuses symlink %s" % path)
            if path.name == SOURCE_AUTHORITY_ANCHOR:
                if found_anchor:
                    raise MigrateError("PROVENANCE_ANCHOR_DUPLICATE", "promotable source carries more than one anchor")
                shutil.copyfile(path, anchor_dest)
                os.chmod(anchor_dest, 0o600)
                found_anchor = True
                continue
            relative = path.relative_to(source)
            destination = _restore_destination(payload_root, relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
        if not found_anchor:
            raise MigrateError(
                "PROVENANCE_ANCHOR_REQUIRED",
                "promotable load needs the source authority anchor in provenance/",
            )
        normalize_promotable_modes(payload_root)
        if (payload_root / SOURCE_AUTHORITY_ANCHOR).exists():
            raise MigrateError("PROVENANCE_LEAK", "the source authority anchor leaked into the promotable payload")
        if pg is not None:
            assert_promotable_outbox_disabled(mounted, pg, before=before)
        _publish_promotable_tree(staging, target)
    except BaseException:
        if staging.exists() or staging.is_symlink():
            wipe_drill_restore_root(staging)
        raise
    return mounted


def assert_promotable_outbox_disabled(mount, pg=None, *, before=None):
    """AC7: loading promotable must not start the outbox worker or change lease rows."""
    if (mount or {}).get("outbox_started"):
        raise MigrateError("PROMOTABLE_OUTBOX_FORBIDDEN", "promotable load must not start the outbox")
    if pg is None:
        if before is not None:
            raise MigrateError(
                "PROMOTABLE_OUTBOX_DRIVERS_REQUIRED",
                "promotable outbox proof needs a PostgreSQL query driver",
            )
        return True
    try:
        query = pg.query
    except AttributeError as exc:
        raise MigrateError(
            "PROMOTABLE_OUTBOX_DRIVERS_REQUIRED",
            "promotable outbox proof needs a PostgreSQL query driver",
        ) from exc
    rows = query(OUTBOX_SENTINEL_SQL, ())
    if rows is None:
        raise MigrateError("PROMOTABLE_OUTBOX_FORBIDDEN", "promotable outbox proof returned no snapshot")
    materialised = list(rows)
    for row in materialised:
        if not _promotable_outbox_row_idle(row):
            raise MigrateError(
                "PROMOTABLE_OUTBOX_FORBIDDEN",
                "promotable outbox proof saw an active lease or an unknown cl_webhook_outbox state",
            )
    after = {
        "rows": len(materialised),
        "digest": hashlib.sha256(
            json.dumps([_outbox_row_tuple(row) for row in materialised], sort_keys=True, default=str).encode("utf-8")
        ).hexdigest(),
    }
    if before is not None and before != after:
        raise MigrateError("PROMOTABLE_OUTBOX_FORBIDDEN", "promotable load changed the cl_webhook_outbox sentinel")
    return True


CUTOVER_LIVENESS_PROBES = ("DL-16", "DL-30")


def service_liveness(name, verify_clone_id, *, ssl_reject_handshake=None, drivers=None,
                     project="mega2", image="mega2:verify-clone"):
    """DL-16/DL-30 liveness on one started clone. The handshake flag is not consulted."""
    del ssl_reject_handshake  # accepted so callers can pass any handshake setting
    probe = str(name)
    if probe not in CUTOVER_LIVENESS_PROBES:
        raise MigrateError("VERIFY_CLONE_LIVENESS", "unknown liveness probe %r" % probe)
    drivers = dict(drivers or {})
    clone = _require_started_clone(verify_clone_id, drivers)
    compose = stage12_verify_clone(
        project, image=image, verify_clone_id=verify_clone_id,
        stage=int(clone.get("stage") or 1),
        target_server_address=clone.get("target_server_address"),
    )
    if not verify_clone_is_isolated(compose):
        raise MigrateError("VERIFY_CLONE_LIVENESS", "%s is not on an isolated clone" % probe)
    if str(clone.get("network") or "") and str(clone.get("network")) != cutover_verify_clone_network(verify_clone_id):
        raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "the started clone is not on the verify_clone_id subnet")
    gateway = assert_clone_gateway_config(clone.get("gateway_config"))
    detail = {}
    if probe == "DL-16":
        transport = drivers.get("clone_transport")
        if transport is None:
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-16 needs a clone-bound transport")
        plan = {
            "mode": "megaui",
            "access": "local",
            "features": {"traces": False, "oci": True, "artifacts": True},
            "targets": {"core": clone["core_target"]},
            "auth": {"token": str(drivers.get("clone_token") or "clone-token")},
            "project": str(drivers.get("project") or project),
            "scope_prefix": "dl152-",
        }
        try:
            detail["probes"] = _readonly_module().clone_core_probes(plan, transport)
        except Exception as exc:
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-16 clone probe failed: %s" % exc) from exc
        if not detail["probes"]:
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-16 clone probes returned no result")
    else:
        connector = drivers.get("gateway_connector")
        host = str(clone.get("gateway_host") or "")
        port = clone.get("gateway_port")
        if connector is None or not host or port in (None, ""):
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-30 needs a clone gateway connector, host and port")
        tg = _tls_gateway_module()
        try:
            observed = tg.external_probe(
                host, int(port), ca_file=clone.get("ca_file"),
                sni=str(clone.get("gateway_sni") or host), connector=connector,
            )
            verdict = tg.check_external_probe(observed)
        except Exception as exc:
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-30 external probe failed: %s" % exc) from exc
        if not verdict.get("wrong_host_421") or not verdict.get("gateway_health_200"):
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-30 clone gateway did not answer health 200 and bad Host 421")
        if not all(verdict.values()):
            raise MigrateError("VERIFY_CLONE_LIVENESS", "DL-30 clone gateway matrix is incomplete")
        detail["probe"] = observed
        detail["verdict"] = verdict
    return {
        "name": probe,
        "verify_clone_id": str(verify_clone_id),
        "alive": True,
        "used_ssl_reject_handshake": False,
        "isolated": True,
        "gateway": gateway,
        "detail": detail,
        "core_target": clone["core_target"],
    }


def run_cutover_liveness(verify_clone_id, *, ssl_reject_handshake=None, drivers=None):
    """AC1/AC2: DL-16 and DL-30 both run against this started verify_clone_id."""
    results = [
        service_liveness(
            name, verify_clone_id, ssl_reject_handshake=ssl_reject_handshake, drivers=drivers,
        )
        for name in CUTOVER_LIVENESS_PROBES
    ]
    seen = []
    for result in results:
        if result["verify_clone_id"] != str(verify_clone_id) or not result["alive"]:
            raise MigrateError(
                "VERIFY_CLONE_LIVENESS",
                "%s did not come up on %s" % (result["name"], verify_clone_id),
            )
        if result["used_ssl_reject_handshake"]:
            raise MigrateError(
                "LIVENESS_HANDSHAKE_DEPENDENCE",
                "%s liveness consulted ssl_reject_handshake" % result["name"],
            )
        seen.append(result["verify_clone_id"])
    if len(set(seen)) != 1:
        raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "DL-16 and DL-30 did not share verify_clone_id")
    return results


def outbox_lease_snapshot(pg):
    """Read the real cl_webhook_outbox lease columns. The statement does not write."""
    if pg is None:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED", "outbox lease snapshot needs a pg driver")
    try:
        query = pg.query
    except AttributeError as exc:
        raise MigrateError(
            "VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED",
            "outbox lease snapshot needs a pg driver with query()",
        ) from exc
    rows = query(OUTBOX_SENTINEL_SQL, ())
    if rows is None:
        raise MigrateError("VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED", "outbox lease snapshot returned no rows")
    materialised = [_outbox_row_tuple(row) for row in rows]
    material = json.dumps(materialised, sort_keys=True, default=str)
    return {"rows": materialised, "digest": hashlib.sha256(material.encode("utf-8")).hexdigest()}


def assert_outbox_lease_unchanged(before, after):
    """AC3: the promotable outbox row lease is identical across verify-stack destroy."""
    if before != after:
        raise MigrateError(
            "OUTBOX_LEASE_CHANGED",
            "promotable %s row lease changed across verify-stack destroy" % OUTBOX_TABLE,
        )
    return True


def prove_lease_across_destroy(pg, verify_clone_id, destroy):
    """Snapshot the lease, destroy the verify stack, and require the same lease afterwards."""
    clone = str(verify_clone_id or "")
    if not clone:
        raise MigrateError("VERIFY_CLONE_LIVENESS", "lease proof needs a verify_clone_id")
    if destroy is None:
        raise MigrateError("VERIFY_CLONE_TEARDOWN_FAILED", "lease proof needs a teardown driver")
    before = outbox_lease_snapshot(pg)
    evidence = destroy(clone)
    _require_teardown_evidence(evidence, clone)
    after = outbox_lease_snapshot(pg)
    assert_outbox_lease_unchanged(before, after)
    return {"before": before, "after": after, "verify_clone_id": clone, "teardown": evidence}


STAGE3_REPLACE_FAILED = "STAGE3_REPLACE_FAILED"


STAGE3_SYNC_PENDING = "STAGE3_SYNC_PENDING"


STAGE3_STATE = "STAGE3_STATE"


STAGE3_COMMIT_UNCONFIRMED = "STAGE3_COMMIT_UNCONFIRMED"


STAGE3_UNLINK_FAILED = "STAGE3_UNLINK_FAILED"


STAGE3_FORWARD_STATES = (COMMITTING_STATE, COMMITTED_STATE)


def assert_cutover_grant_signature(receipt):
    """Verify the DL-36 10-field Ed25519 grant without applying the TTL window."""
    receipt = dict(receipt or {})
    missing = [field for field in CUTOVER_GRANT_FIELDS if receipt.get(field) in (None, "")]
    if missing:
        raise MigrateError("GRANT_FIELDS_INCOMPLETE", "grant receipt is missing %s" % ", ".join(missing))
    unknown = sorted(set(receipt) - set(CUTOVER_GRANT_FIELDS) - set(GRANT_RECEIPT_PRODUCTION_KEYS))
    if unknown:
        raise MigrateError("GRANT_FIELDS_INVALID", "grant receipt carries unknown field(s) %s" % ", ".join(unknown))
    if str(receipt.get("bundle_kind") or CUTOVER_BUNDLE_KIND) != CUTOVER_BUNDLE_KIND:
        raise MigrateError("GRANT_FIELDS_INVALID", "grant receipt bundle_kind is not cutover")
    public, _fingerprint = receipt_public_key(receipt)
    try:
        signature = bytes.fromhex(str(receipt.get("signature_hex") or ""))
    except ValueError as exc:
        raise MigrateError("GRANT_SIGNATURE_INVALID", "grant signature is not hexadecimal") from exc
    if len(signature) != ed25519.SIGNATURE_BYTES:
        raise MigrateError("GRANT_SIGNATURE_INVALID", "grant public key or signature has the wrong length")
    payload = {field: receipt.get(field) for field in CUTOVER_GRANT_FIELDS}
    if not ed25519.verify(public, grant_signing_bytes(payload), signature):
        raise MigrateError("GRANT_SIGNATURE_INVALID", "the Ed25519 signature over the 10 fields does not verify")
    declared_digest = str(receipt.get("receipt_sha256") or "")
    if declared_digest and declared_digest != grant_receipt_sha256(payload):
        raise MigrateError("GRANT_SIGNATURE_INVALID", "receipt_sha256 does not match the 10 signed fields")
    issued = parse_utc(receipt["issued_at_utc"])
    expires = parse_utc(receipt["expires_at_utc"])
    if expires <= issued:
        raise MigrateError("GRANT_FIELDS_INVALID", "expires_at_utc must be later than issued_at_utc")
    return payload


def _stage3_next_tx(document):
    return int((document or {}).get("authority_tx_id") or 0) + 1


def _stage3_stage_committing(document):
    """Legacy fixtures have no schema_version, so Stage 3 sets authority_tx_id itself.

    A schema_version manifest is incremented by sync_manifest_durable; pre-bumping
    it here would advance the transaction twice.
    """
    staged = copy.deepcopy(document or {})
    staged["manifest_version"] = staged.get("manifest_version", mf.MANIFEST_VERSION)
    staged["challenge_state"] = COMMITTING_STATE
    if staged.get("schema_version") is None:
        staged["authority_tx_id"] = _stage3_next_tx(document)
    return staged


def _clear_failed_stage3_replace(path):
    """A failed os.replace must leave the previous PENDING manifest and no sync marker."""
    marker = mf.sync_marker(path)
    document = mf.load_manifest(path) or {}
    state = str(document.get("challenge_state") or "")
    if state not in STAGE3_FORWARD_STATES and marker.exists():
        marker.unlink()
    return document


def _validate_stage3_location(path, root, document):
    resolved_root = root.resolve()
    if path.parent.resolve() != resolved_root:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest and authority root are different targets")
    recorded = (document or {}).get("authority_root")
    if recorded and Path(str(recorded)).expanduser().resolve() != resolved_root:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest authority_root does not match the locked target")


def _validate_stage3_secret(root, document, receipt):
    """Validate any surviving secret before resync or deletion; absence is idempotent."""
    path = Path(root) / REVOKE_SECRET_NAME
    if not path.exists() and not path.is_symlink():
        return None
    secret = read_revoke_secret(root)
    prepare = (document or {}).get(TARGET_PREPARE_SECTION) or {}
    expected_challenge = str(prepare.get("challenge") or receipt.get("target_challenge") or "")
    expected_target = str(prepare.get("target_id") or receipt.get("target_id") or "")
    if str(secret.get("challenge") or "") != expected_challenge:
        raise MigrateError("REVOKE_SECRET_MISMATCH", "the local revoke secret belongs to another challenge")
    if str(secret.get("target_id") or "") != expected_target:
        raise MigrateError("REVOKE_SECRET_MISMATCH", "the local revoke secret belongs to another target")
    return secret


def _unlink_revoke_secret(secret_path, unlink):
    path = Path(secret_path)
    if path.is_symlink():
        raise MigrateError(STAGE3_UNLINK_FAILED, "revoke_secret must not be a symlink")
    if not path.exists():
        return False
    try:
        unlink(path)
    except PermissionError as exc:
        raise MigrateError(STAGE3_UNLINK_FAILED, "cannot unlink revoke_secret: %s" % exc) from exc
    except OSError as exc:
        raise MigrateError(STAGE3_UNLINK_FAILED, "cannot unlink revoke_secret: %s" % exc) from exc
    if path.exists() or path.is_symlink():
        raise MigrateError(STAGE3_UNLINK_FAILED, "revoke_secret is still present after unlink")
    return True


def _confirm_stage3_disk(path, *, expected_tx, expected_generation, expected_state):
    loaded = mf.load_manifest(path) or {}
    state = str(loaded.get("challenge_state") or "")
    tx = int(loaded.get("authority_tx_id") or 0)
    generation = int(loaded.get("generation") or 0)
    if state != expected_state or tx != int(expected_tx) or generation != int(expected_generation):
        raise MigrateError(
            STAGE3_COMMIT_UNCONFIRMED,
            "disk shows state=%s tx=%s generation=%s, expected %s/%s/%s"
            % (state or "missing", tx, generation, expected_state, expected_tx, expected_generation),
        )
    if mf.pending_sync(path):
        raise MigrateError(STAGE3_SYNC_PENDING, "committing is not durable until the sync marker is cleared")
    return loaded


def enter_stage3(manifest_path, authority_root, receipt, *, now, promotable_id, dir_sync=None,
                 replace=None, sync=None, unlink=os.unlink, docker=None):
    """Stage 3 roll-forward.

    Dual locks are taken first and the manifest is reloaded under them. A restart
    already in committing or COMMITTED resyncs before any irreversible step and,
    when the 5-tuple matches, does not apply the GRANT_EXPIRED TTL. A mismatched
    tuple fails closed before unlink and writes nothing. A PENDING os.replace
    failure keeps revoke_secret and leaves the target PENDING so revoke-cutover
    still runs. unlink happens only after the disk confirms committing and the
    incremented authority_tx_id.
    """
    if not manifest_path or not authority_root:
        raise MigrateError("CUTOVER_MANIFEST_REQUIRED", "stage 3 needs the target manifest and authority root")
    sync_fn = sync or mf.sync_manifest_durable
    path = Path(manifest_path)
    root = Path(authority_root)
    secret_path = root / REVOKE_SECRET_NAME
    handles = acquire_dual_locks(root, path)
    try:
        document = mf.load_manifest(path) or {}
        _validate_stage3_location(path, root, document)
        state = str(document.get("challenge_state") or "")
        stored = document.get(CUTOVER_BINDING_SECTION) or document.get("cutover_binding") or {}
        incoming = cutover_binding_from(receipt, promotable_id=promotable_id or stored.get("promotable_id"))
        generation = int(document.get("generation") or 0)
        if state == REVOKED_STATE:
            raise MigrateError("TARGET_REVOKED", "a REVOKED target cannot enter stage 3")
        if state in STAGE3_FORWARD_STATES:
            assert_binding_fields(stored, incoming)
            assert_cutover_grant_signature(receipt)
        _validate_stage3_secret(root, document, receipt)
        if mf.pending_sync(path):
            try:
                mf.complete_pending_sync(path, dir_sync=dir_sync)
            except (OSError, mf.ManifestError, mf.AuthorityError) as exc:
                raise MigrateError(STAGE3_SYNC_PENDING, "target sync must be reconciled before stage 3") from exc
            document = mf.load_manifest(path) or {}
        if state in STAGE3_FORWARD_STATES:
            # Restart contract (R2F): re-sync the durable bytes, never rewrite them,
            # so neither a v1 nor an unchanged legacy record advances its tx.
            sync_fn(path, None, dir_sync=dir_sync, replace=replace)
            loaded = _confirm_stage3_disk(
                path,
                expected_tx=int(document.get("authority_tx_id") or 0),
                expected_generation=generation,
                expected_state=state,
            )
            if secret_path.exists() or secret_path.is_symlink():
                _unlink_revoke_secret(secret_path, unlink)
            return {
                "challenge_state": str(loaded.get("challenge_state") or ""),
                "ttl_exempt": True,
                "authority_tx_id": int(loaded.get("authority_tx_id") or 0),
                "revoke_secret": secret_path.is_file(),
                "bumped": False,
                "generation": int(loaded.get("generation") or 0),
            }
        if state != PENDING_STATE:
            raise MigrateError(STAGE3_STATE, "stage 3 enters from PENDING or committing, not %s" % (state or "missing"))
        target_authority(path, CUTOVER_IMPORT_OP, root, docker=docker)
        assert_binding_fields(stored, incoming)
        verify_cutover_grant(receipt, now=now)
        expected_tx = _stage3_next_tx(document)
        staged = _stage3_stage_committing(document)
        try:
            sync_fn(path, staged, dir_sync=dir_sync, replace=replace)
        except MigrateError:
            raise
        except (OSError, mf.ManifestSyncError, mf.ManifestError, mf.AuthorityError) as exc:
            persisted = _clear_failed_stage3_replace(path)
            if str(persisted.get("challenge_state") or "") in STAGE3_FORWARD_STATES:
                raise MigrateError(
                    STAGE3_SYNC_PENDING,
                    "committing reached disk but directory sync is pending; restart must resync before unlink",
                ) from exc
            raise MigrateError(
                STAGE3_REPLACE_FAILED,
                "os.replace failed while PENDING; revoke_secret kept and revoke-cutover still runs",
            ) from exc
        loaded = _confirm_stage3_disk(
            path,
            expected_tx=expected_tx,
            expected_generation=generation,
            expected_state=COMMITTING_STATE,
        )
        _unlink_revoke_secret(secret_path, unlink)
        return {
            "challenge_state": str(loaded.get("challenge_state") or ""),
            "ttl_exempt": False,
            "authority_tx_id": int(loaded.get("authority_tx_id") or 0),
            "revoke_secret": secret_path.is_file(),
            "bumped": True,
            "generation": int(loaded.get("generation") or 0),
        }
    finally:
        release_dual_locks(handles)



def recorded_target_assets(document, drivers):
    """Assets recorded on the target manifest, plus any the caller still supplies."""
    recorded = []
    section = (document or {}).get(TARGET_PREPARE_SECTION) or {}
    for item in list(section.get("assets") or ()) + list((drivers or {}).get("assets") or ()):
        text = str(item)
        if text and text not in recorded:
            recorded.append(text)
    return recorded


def _refuse_incomplete_target_exit(manifest_path, document):
    challenge = str((document or {}).get("challenge_state") or "clean")
    if challenge in REVOKE_INCOMPLETE_STATES or mf.pending_sync(Path(manifest_path)):
        raise MigrateError("TARGET_REVOKE_INCOMPLETE",
                           "wipe and abandon refuse while the target revoke is still incomplete")
    if challenge != REVOKED_STATE:
        raise MigrateError("TARGET_NOT_REVOKED",
                           "only a REVOKED target may abandon or wipe (challenge_state=%s)" % challenge)
    if (document or {}).get("active_grant") not in (None, "", {}):
        raise MigrateError("AUTHORITY_STATE_BLOCKED", "an active grant forbids a REVOKED target exit")



def verified_revoke_challenge(document, authority_root):
    """Return the receipt-bound challenge, refusing inconsistent evidence before any deletion."""
    try:
        mf.revoke_history(document)
    except mf.AuthorityError as exc:
        raise MigrateError(exc.code, exc.message) from exc
    prepare = (document or {}).get(TARGET_PREPARE_SECTION) or {}
    revoke = (document or {}).get(TARGET_REVOKE_SECTION) or {}
    prepared = str(prepare.get("challenge") or "")
    if not prepared:
        raise MigrateError("REVOKE_HISTORY_MISSING", "REVOKED exit needs the original target_prepare challenge")
    receipt = read_revoke_receipt(authority_root)
    digest = revoke_receipt_sha256(receipt)
    if str(revoke.get("receipt_sha256") or "") != digest:
        raise MigrateError("REVOKE_RECEIPT_MISMATCH", "the revoke receipt digest does not match the REVOKED manifest")
    bound = str(receipt.get("target_challenge") or receipt.get("challenge") or "")
    if not bound or bound != prepared:
        raise MigrateError("REVOKE_RECEIPT_MISMATCH", "the prepared challenge does not match the receipt-bound challenge")
    if str(receipt.get("target_id") or "") != str(prepare.get("target_id") or revoke.get("target_id") or ""):
        raise MigrateError("REVOKE_RECEIPT_MISMATCH", "the revoke receipt target does not match the REVOKED manifest")
    secret = str(receipt.get("revoke_secret") or "")
    if not secret:
        raise MigrateError("REVOKE_RECEIPT_INVALID", "the revoke receipt lacks revoke_secret")
    derived = derive_revoke_commit(receipt["target_id"], bound, secret)
    if derived != str(receipt.get("revoke_commit") or ""):
        raise MigrateError("REVOKE_RECEIPT_MISMATCH", "the revoke receipt secret does not match its commitment")
    return bound



def _refuse_target_dry_run(options, command):
    if (options or {}).get("dry_run"):
        raise MigrateError(
            "DRY_RUN_FORBIDDEN",
            "%s does not accept --dry-run; the opened path writes nothing under that flag" % command,
        )


def _deploy_root():
    deploy = os.environ.get("MEGA2_DEPLOY_DIR")
    if not deploy:
        home = os.environ.get("HOME")
        if home:
            deploy = str(Path(home) / ".mega2")
    return deploy


def _live_target_manifests():
    """Every readable `secrets/<project>/deployment-manifest.json` under the deploy root."""
    deploy = _deploy_root()
    if not deploy:
        return []
    secrets = Path(deploy) / "secrets"
    if not secrets.is_dir():
        return []
    found = []
    for child in sorted(secrets.iterdir()):
        path = child / mf.MANIFEST_NAME
        if child.is_dir() and path.is_file() and not path.is_symlink():
            found.append((child.name, path, child))
    return found


def _receipt_needs_reissue(manifest_path, authority_root, document):
    """A persisted `REVOKED` target re-enters while durability or the receipt is unfinished."""
    if mf.pending_sync(Path(manifest_path)):
        return True
    receipt_path = Path(authority_root) / REVOKE_RECEIPT_NAME
    if receipt_path.is_symlink() or not receipt_path.is_file():
        return True
    recorded = str(((document or {}).get(TARGET_REVOKE_SECTION) or {}).get("receipt_sha256") or "")
    try:
        payload = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not recorded or revoke_receipt_sha256(payload) != recorded:
        return True
    if (receipt_path.stat().st_mode & 0o777) != REVOKE_RECEIPT_MODE:
        return True
    return False


REVOKE_SECRET_NEXT_NAME = "revoke-secret.next.json"


def _read_next_revoke_secret(authority_root):
    path = Path(authority_root) / REVOKE_SECRET_NEXT_NAME
    if path.is_symlink() or not path.is_file():
        return None
    if (path.stat().st_mode & 0o777) != REVOKE_SECRET_MODE:
        raise MigrateError("REVOKE_SECRET_PERMISSION_DENIED", "revoke-secret.next.json must be 0600")
    document = json.loads(path.read_text(encoding="utf-8"))
    if document.get("schema") != REVOKE_SECRET_SCHEMA or not document.get("revoke_secret"):
        raise MigrateError("REVOKE_SECRET_REQUIRED", "staged reprepare secret is incomplete")
    return document


def _write_next_revoke_secret(authority_root, *, revoke_secret, target_id, challenge):
    root = Path(authority_root)
    path = root / REVOKE_SECRET_NEXT_NAME
    payload = json.dumps({
        "schema": REVOKE_SECRET_SCHEMA,
        "target_id": str(target_id),
        "challenge": str(challenge),
        "revoke_secret": str(revoke_secret),
    }, sort_keys=True) + "\n"
    handle, staged = tempfile.mkstemp(dir=str(root), prefix=".revoke-secret-next.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, REVOKE_SECRET_MODE)
        os.replace(staged, str(path))
        staged = None
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)
    mf.fsync_dir(root)
    return path


def _publish_reprepare_secret(authority_root, staged, *, dir_sync=None):
    path = write_revoke_secret(
        authority_root, revoke_secret=staged["revoke_secret"], target_id=staged["target_id"],
        challenge=staged["challenge"], dir_sync=dir_sync,
    )
    next_path = Path(authority_root) / REVOKE_SECRET_NEXT_NAME
    if next_path.exists() or next_path.is_symlink():
        next_path.unlink()
    return path


def _invalidated_receipt_present(document, authority_root):
    """True only for a leftover receipt the recorded reprepare transaction already voided."""
    path = Path(authority_root) / REVOKE_RECEIPT_NAME
    if not path.exists() and not path.is_symlink():
        return False
    receipt = read_revoke_receipt(authority_root)
    commits = (receipt.get("target_revoke_commit"), receipt.get("revoke_commit"))
    if not any(mf.receipt_is_invalidated(document, commit) for commit in commits):
        raise MigrateError("REVOKE_RECEIPT_MISMATCH",
                           "revoke-receipt.json does not belong to the voided revoke of this target")
    return True


def _reprepare_recovery_needed(document, authority_root):
    state = str((document or {}).get("challenge_state") or "")
    if state != PENDING_STATE:
        return False
    prepare = (document or {}).get(TARGET_PREPARE_SECTION) or {}
    challenge = str(prepare.get("challenge") or "")
    if mf.invalidated_receipts(document):
        secret_path = Path(authority_root) / REVOKE_SECRET_NAME
        if not secret_path.is_file():
            return True
        try:
            secret = read_revoke_secret(authority_root)
        except MigrateError:
            return True
        if str(secret.get("challenge") or "") != challenge:
            return True
        if _invalidated_receipt_present(document, authority_root):
            return True
    next_secret = _read_next_revoke_secret(authority_root)
    return bool(next_secret and str(next_secret.get("challenge") or "") == challenge)


def _finish_reprepare(manifest_path, authority_root, document, *, dir_sync=None):
    """Publish the staged secret for the committed challenge and void the old receipt."""
    if mf.pending_sync(Path(manifest_path)):
        try:
            mf.complete_pending_sync(Path(manifest_path), dir_sync=dir_sync)
        except mf.ManifestSyncError as exc:
            raise MigrateError(exc.code, exc.message) from exc
        except mf.AuthorityError as exc:
            raise MigrateError(exc.code, exc.message) from exc
        document = mf.load_manifest(Path(manifest_path)) or document
    prepare = (document or {}).get(TARGET_PREPARE_SECTION) or {}
    challenge = str(prepare.get("challenge") or "")
    target_id = str(prepare.get("target_id") or "")
    # A commitment may already be with the source, so the secret of a committed
    # challenge is only ever reused, never minted again.
    try:
        current = read_revoke_secret(authority_root)
    except MigrateError as exc:
        if exc.code != "REVOKE_SECRET_REQUIRED":
            raise
        current = {}
    staged = _read_next_revoke_secret(authority_root)

    def matches(item):
        return bool(item) and str(item.get("challenge") or "") == challenge and str(
            item.get("target_id") or "") == target_id

    # The old receipt is voided first: the staged secret still marks the recovery.
    voided = False
    if _invalidated_receipt_present(document, authority_root):
        voided = invalidate_old_receipt(authority_root, dir_sync=dir_sync)
    if matches(current):
        next_path = Path(authority_root) / REVOKE_SECRET_NEXT_NAME
        if next_path.exists() or next_path.is_symlink():
            next_path.unlink()
    elif matches(staged):
        _publish_reprepare_secret(authority_root, staged, dir_sync=dir_sync)
    else:
        raise MigrateError("REVOKE_SECRET_REQUIRED",
                           "the reprepared challenge has no matching revoke secret")
    published = read_revoke_secret(authority_root)
    return document, published, voided



GRANT_RECEIPT_PRODUCTION_KEYS = (
    "signature_hex",
    "receipt_sha256",
    "source_grant_key_sha256",
    "source_grant_pubkey_pem",
    "bundle_kind",
)


def receipt_public_key(receipt):
    """Decode the DL-36 receipt PEM and require its declared fingerprint."""
    pem = str((receipt or {}).get("source_grant_pubkey_pem") or "")
    if not pem:
        raise MigrateError("PUBKEY_ANCHOR_MISMATCH", "the grant receipt carries no source_grant_pubkey_pem")
    try:
        public = ed25519.decode_public_key_pem(pem)
    except (TypeError, ValueError) as exc:
        raise MigrateError("PUBKEY_ANCHOR_MISMATCH", "the grant receipt public key PEM is invalid") from exc
    if len(public) != ed25519.PUBLIC_KEY_BYTES:
        raise MigrateError("PUBKEY_ANCHOR_MISMATCH", "the grant receipt public key is not 32 bytes")
    fingerprint = ed25519.public_key_fingerprint(public)
    declared = str((receipt or {}).get("source_grant_key_sha256") or "")
    if not declared or len(declared) != len(fingerprint) or not hmac.compare_digest(declared, fingerprint):
        raise MigrateError(
            "PUBKEY_ANCHOR_MISMATCH",
            "the receipt fingerprint does not match source_grant_pubkey_pem",
        )
    return public, fingerprint


def target_grant_pin(document):
    """The named pin a real prepare persists; every other copy must equal it.

    `pinned_source_grant_key_sha256` is mandatory: `prepare_target` and
    `reprepare_target` persist it, and an older record without it must be
    re-prepared before a cutover import.
    """
    document = document or {}
    named = str(document.get("pinned_source_grant_key_sha256") or "")
    if not named:
        raise MigrateError(
            "PUBKEY_ANCHOR_MISMATCH",
            "the target manifest carries no pinned_source_grant_key_sha256; re-prepare the target",
        )
    prepare = document.get(TARGET_PREPARE_SECTION) or {}
    for name, value in (
        ("source_grant_key_sha256", document.get("source_grant_key_sha256")),
        ("target_prepare.source_grant_key_sha256", prepare.get("source_grant_key_sha256")),
    ):
        text = str(value or "")
        if not text:
            raise MigrateError("PUBKEY_ANCHOR_MISMATCH", "the target manifest carries no %s pin" % name)
        if len(text) != len(named) or not hmac.compare_digest(text, named):
            raise MigrateError(
                "PUBKEY_ANCHOR_MISMATCH",
                "three-way pubkey anchor diverges at %s: %s != %s" % (name, text, named),
            )
    return named


def archive_grant_anchor(header):
    """Derive the archive fingerprint from the header PEM and require the declared digest."""
    header = header or {}
    pem = str(header.get("source_grant_pubkey_pem") or "")
    declared = str(header.get("source_grant_key_sha256") or "")
    if not pem or not declared:
        raise MigrateError(
            "PUBKEY_ANCHOR_MISMATCH",
            "the cutover archive header carries no source grant public key",
        )
    try:
        public = ed25519.decode_public_key_pem(pem)
    except (TypeError, ValueError) as exc:
        raise MigrateError("PUBKEY_ANCHOR_MISMATCH", "the archive public key PEM is invalid") from exc
    derived = ed25519.public_key_fingerprint(public)
    if len(declared) != len(derived) or not hmac.compare_digest(declared, derived):
        raise MigrateError(
            "PUBKEY_ANCHOR_MISMATCH",
            "archive header source_grant_key_sha256 does not match source_grant_pubkey_pem",
        )
    return derived


def openssl_decrypt_updating(data, k_enc, enc_salt, *, chunk=CUTOVER_PAYLOAD_CHUNK, on_chunk=None):
    """Decrypt through openssl and hand each stdout chunk to `on_chunk` as it arrives."""
    line = passphrase_line(k_enc)
    read_fd, write_fd = os.pipe()
    write_handle = write_fd
    proc = None
    try:
        os.write(write_handle, line)
        os.close(write_handle)
        write_handle = None
        argv = openssl_cipher_argv("decrypt", enc_salt, read_fd)
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            pass_fds=(read_fd,),
        )
    finally:
        if write_handle is not None:
            os.close(write_handle)
        os.close(read_fd)
    pieces = []
    stderr = b""
    returncode = None
    writer_error = []

    def feed_stdin():
        try:
            proc.stdin.write(bytes(data))
            proc.stdin.close()
        except Exception as exc:
            writer_error.append(exc)

    writer = threading.Thread(target=feed_stdin)
    writer.start()
    try:
        step = max(1, int(chunk))
        while True:
            piece = proc.stdout.read(step)
            if not piece:
                break
            pieces.append(piece)
            if on_chunk is not None:
                on_chunk(piece, proc)
        stderr = proc.stderr.read()
        returncode = proc.wait()
    except Exception:
        proc.kill()
        proc.wait()
        raise
    finally:
        writer.join()
        for handle in (proc.stdin, proc.stdout, proc.stderr):
            if handle is not None and not handle.closed:
                handle.close()
    if writer_error:
        raise writer_error[0]
    if returncode != 0:
        raise MigrateError(
            "OPENSSL_CIPHER_FAILED",
            "openssl enc failed: %s" % (stderr or b"").decode("utf-8", "replace").strip(),
        )
    return b"".join(pieces)


def local_cross_end_record(document, header, authority_root, receipt):
    """Build the cross-end record from the archive, the prepare record and revoke-secret.

    `grant_tx_id` has no independent target value before the DL-97 binding. When a
    binding already stores one, that value is required. Otherwise the verified
    receipt supplies the grant id. A driver-supplied record cannot replace these
    local checks.
    """
    document = document or {}
    header = header or {}
    prepare = document.get(TARGET_PREPARE_SECTION) or {}
    if not prepare.get("target_id") or not prepare.get("challenge"):
        raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "target_prepare is missing target_id or challenge")
    if not authority_root:
        raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "cross-end revoke_commit needs the target authority root")
    secret_path = Path(authority_root) / REVOKE_SECRET_NAME
    post_stage3 = str(document.get("challenge_state") or "") in (COMMITTING_STATE, COMMITTED_STATE, CUTOVER_COMMITTED_STATE)
    if post_stage3 and not secret_path.exists() and not secret_path.is_symlink():
        bound = document.get(CUTOVER_BINDING_SECTION) or {}
        if not isinstance(bound, dict) or str(bound.get("receipt_sha256") or "") != receipt_sha256_for(receipt):
            raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "post-Stage-3 import needs the bound receipt digest")
        commit = (receipt or {}).get("revoke_commit")
    else:
        secret = read_revoke_secret(authority_root)
        if (str(secret.get("target_id") or "") != str(prepare.get("target_id"))
                or str(secret.get("challenge") or "") != str(prepare.get("challenge"))):
            raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "revoke-secret.json does not match target_prepare")
        commit = revoke_commit_for(
            secret.get("revoke_secret"),
            target_id=prepare.get("target_id"),
            target_challenge=prepare.get("challenge"),
        )
    binding = document.get(CUTOVER_BINDING_SECTION) or {}
    if not isinstance(binding, dict):
        raise MigrateError("CUTOVER_BINDING_MALFORMED", "cutover_binding must be an object or null")
    grant_tx_id = binding.get("grant_tx_id") or (receipt or {}).get("grant_tx_id")
    if not grant_tx_id:
        raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "cross-end field grant_tx_id is missing")
    for field in ("source_deployment_id", "source_generation", "final_snapshot_sha256"):
        if header.get(field) in (None, ""):
            raise MigrateError("GRANT_CROSS_FIELD_MISMATCH", "archive header is missing %s" % field)
    return {
        "grant_tx_id": grant_tx_id,
        "source_deployment_id": header.get("source_deployment_id"),
        "source_generation": header.get("source_generation"),
        "target_id": prepare.get("target_id"),
        "target_challenge": prepare.get("challenge"),
        "revoke_commit": commit,
        "final_snapshot_sha256": header.get("final_snapshot_sha256"),
    }


def _reload_cutover_snapshot(manifest_path, snapshot):
    """Refuse a success result when any decision input of the inspected snapshot moved."""
    current = _load_manifest_or_refuse(manifest_path)
    before = snapshot or {}
    if str(current.get("challenge_state") or "") == "REVOKED":
        raise MigrateError("TARGET_REVOKED", "the target challenge became REVOKED during cutover preflight")
    comparisons = [
        ("challenge_state", before.get("challenge_state"), current.get("challenge_state")),
        ("generation", before.get("generation"), current.get("generation")),
        ("active_grant", before.get("active_grant"), current.get("active_grant")),
        ("source_grant_key_sha256", before.get("source_grant_key_sha256"),
         current.get("source_grant_key_sha256")),
        ("pinned_source_grant_key_sha256", before.get("pinned_source_grant_key_sha256"),
         current.get("pinned_source_grant_key_sha256")),
        (TARGET_PREPARE_SECTION, before.get(TARGET_PREPARE_SECTION), current.get(TARGET_PREPARE_SECTION)),
        (CUTOVER_BINDING_SECTION, before.get(CUTOVER_BINDING_SECTION), current.get(CUTOVER_BINDING_SECTION)),
    ]
    for name, before_value, after_value in comparisons:
        left = json.dumps(before_value, sort_keys=True, default=str)
        right = json.dumps(after_value, sort_keys=True, default=str)
        if left != right:
            raise MigrateError(
                "GRANT_CROSS_FIELD_MISMATCH",
                "the target manifest changed during cutover preflight at %s" % name,
            )
    return current



OUTBOX_ROW_STATES = ("pending", "leased", "delivered", "dead_letter")


VERIFY_CLONE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


BINDING_SYNC_PENDING_CODE = "MANIFEST_SYNC_PENDING"


def _binding_sync_code(exc):
    """One directory-sync code for both manifest schemas at the binding boundary.

    `sync_manifest_durable` reports a failed parent sync as
    `MANIFEST_DIR_SYNC_PENDING` for a current-schema manifest and as
    `MANIFEST_SYNC_PENDING` for a legacy fixture manifest; a raw `OSError` has no
    code at all. The binding contract is `MANIFEST_SYNC_PENDING` either way, and
    the pending marker stays until reconciliation succeeds.
    """
    code = str(getattr(exc, "code", "") or "")
    if code in ("", "MANIFEST_DIR_SYNC_PENDING", "MANIFEST_DIR_SYNC_REQUIRED"):
        return BINDING_SYNC_PENDING_CODE
    return code


def _load_manifest_or_refuse(manifest_path):
    """Load the target manifest, mapping manifest corruption to a `MigrateError`."""
    try:
        return mf.load_manifest(Path(manifest_path)) or {}
    except (mf.AuthorityError, mf.ManifestError) as exc:
        raise MigrateError(getattr(exc, "code", "MANIFEST_CORRUPT"), str(exc)) from exc


def stored_cutover_binding(document):
    """The persisted 5-tuple; only an absent or explicitly null record means unbound."""
    value = (document or {}).get(CUTOVER_BINDING_SECTION)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise MigrateError("CUTOVER_BINDING_MALFORMED",
                           "cutover_binding must be an object with the five bound fields or null")
    missing = [field for field in BINDING_FIELDS
               if not isinstance(value.get(field), str) or not value.get(field)]
    if missing:
        raise MigrateError("CUTOVER_BINDING_MALFORMED",
                           "cutover_binding is missing %s" % ", ".join(missing))
    return value


def cutover_verify_clone_network(verify_clone_id):
    """The isolated subnet name is derived from the shared verify_clone_id.

    The id must already be one canonical Compose-safe token, so the name stays
    `cutover-<id>` and two different ids can never collapse onto one subnet
    (`verify.a` and `verify-a` no longer both answer `cutover-verify-a`).
    """
    raw = str(verify_clone_id or "")
    clone = raw.strip()
    if not clone:
        raise MigrateError("VERIFY_CLONE_ID_REQUIRED", "stage 1 and stage 2 need a verify_clone_id")
    if clone != raw or not VERIFY_CLONE_ID_RE.fullmatch(clone):
        raise MigrateError(
            "VERIFY_CLONE_ID_INVALID",
            "verify_clone_id %r must match %s" % (verify_clone_id, VERIFY_CLONE_ID_RE.pattern),
        )
    return "cutover-%s" % clone


def _promotable_paths_overlap(source, target):
    source_resolved = Path(source).resolve()
    target_path = Path(target)
    target_resolved = target_path.resolve() if target_path.exists() or target_path.is_symlink() else (
        target_path.parent.resolve() / target_path.name
    )
    if source_resolved == target_resolved:
        return True
    if source_resolved in target_resolved.parents or target_resolved in source_resolved.parents:
        return True
    return False


def _promotable_outbox_snapshot(pg):
    """Read the initial outbox sentinel, mapping a missing snapshot to the promotable code."""
    try:
        return outbox_sentinel_snapshot(pg)
    except MigrateError as exc:
        if exc.code != "VERIFY_CLONE_OUTBOX_DRIVERS_REQUIRED":
            raise
        raise MigrateError("PROMOTABLE_OUTBOX_FORBIDDEN",
                           "promotable outbox proof returned no snapshot") from exc


def _promotable_staging_dir(parent):
    """Reserve one exclusive staging directory in the target's parent.

    `tempfile.mkdtemp` creates the directory with `0700` in one step and retries
    an existing name, so no other attempt's tree is ever reused or removed.
    """
    try:
        return Path(tempfile.mkdtemp(prefix=".promotable-stage-", dir=str(parent)))
    except OSError as exc:
        raise MigrateError("PROMOTABLE_STAGE_FAILED",
                           "promotable staging directory was refused: %s" % exc) from exc


def _no_replace_rename(source, target):
    """Atomically publish `source` at an absent `target` without replacing anything.

    Returns True when the rename happened and False when this libc/filesystem has
    no no-replace rename. An existing destination raises `PROMOTABLE_TARGET_EXISTS`
    instead of being overwritten — even an empty directory.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    unsupported = {errno.ENOSYS, errno.ENOTSUP, getattr(errno, "EOPNOTSUPP", errno.ENOTSUP), errno.EINVAL}
    if sys.platform == "darwin":
        function = libc.renamex_np
        function.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        function.restype = ctypes.c_int
        code = function(os.fsencode(str(source)), os.fsencode(str(target)), 0x00000004)
    else:
        if not hasattr(libc, "renameat2"):
            return False
        function = libc.renameat2
        function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        function.restype = ctypes.c_int
        code = function(-100, os.fsencode(str(source)), -100, os.fsencode(str(target)), 1)
    if code == 0:
        return True
    error = ctypes.get_errno()
    if error in (errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR):
        raise MigrateError(
            "PROMOTABLE_TARGET_EXISTS",
            "promotable load refuses an existing destination and leaves it untouched",
        )
    if error in unsupported:
        return False
    raise OSError(error, "promotable publication failed", str(source), str(target))


def _publish_promotable_tree(staging, target):
    """Publish the staged tree atomically, or refuse when that cannot be guaranteed.

    There is no portable fallback that keeps both atomic visibility and
    ownership: a pre-created destination directory would expose an empty target
    before the payload exists, and a plain rename would replace a directory a
    competing writer just created. Such a host fails closed instead.
    """
    staging = Path(staging)
    target = Path(target)
    if os.path.lexists(str(target)):
        raise MigrateError(
            "PROMOTABLE_TARGET_EXISTS",
            "promotable load refuses an existing destination and leaves it untouched",
        )
    if not _no_replace_rename(staging, target):
        raise MigrateError(
            "PROMOTABLE_PUBLISH_UNSUPPORTED",
            "this libc/filesystem cannot publish %s atomically without replacing an existing "
            "destination (needs renamex_np(RENAME_EXCL) or renameat2(RENAME_NOREPLACE))" % target,
        )
    return True


def _promotable_outbox_row_idle(row):
    """A restored outbox row is acceptable unless a worker currently owns it.

    `cl_webhook_outbox.state` is `CHECK (state IN ('pending', 'leased',
    'delivered', 'dead_letter'))`. `delivered` and `dead_letter` rows with
    attempts are legitimate restored history; an active lease (`leased`, or a
    non-null `lease_owner`) or a state outside that constraint refuses the load.
    """
    values = _outbox_row_tuple(row)
    if len(values) < 6:
        return False
    state = str(values[1])
    if state not in OUTBOX_ROW_STATES:
        return False
    if state == "leased" or values[2] not in (None, ""):
        return False
    return True



def _readonly_module():
    try:
        from . import test_readonly as readonly
    except ImportError:
        import test_readonly as readonly
    return readonly


def _tls_gateway_module():
    try:
        from . import tls_gateway as tg
    except ImportError:
        import tls_gateway as tg
    return tg


def assert_clone_gateway_config(config_text):
    """Static check of the clone's rendered nginx config, not an app.py substring."""
    text = str(config_text or "")
    if "listen" not in text or "ssl" not in text:
        raise MigrateError("VERIFY_CLONE_LIVENESS", "the clone gateway config does not listen with TLS")
    if "return 421" not in text:
        raise MigrateError("VERIFY_CLONE_LIVENESS", "the clone gateway config does not reject a bad Host with 421")
    return {"tls_listen": True, "host_reject": 421}


def _require_started_clone(verify_clone_id, drivers):
    drivers = drivers or {}
    clone = drivers.get("clone")
    wanted = str(verify_clone_id or "")
    if not wanted:
        raise MigrateError("VERIFY_CLONE_LIVENESS", "liveness needs a verify_clone_id")
    if not isinstance(clone, dict) or not clone.get("running"):
        raise MigrateError("VERIFY_CLONE_LIVENESS", "liveness needs the started clone %s" % wanted)
    if str(clone.get("verify_clone_id") or "") != wanted:
        raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "the started clone is not %s" % wanted)
    target = str(clone.get("core_target") or "").rstrip("/")
    if not target:
        raise MigrateError("VERIFY_CLONE_LIVENESS", "the started clone has no core target")
    if target.endswith(":9000") or target == "http://127.0.0.1:9000":
        raise MigrateError("VERIFY_CLONE_LIVENESS", "liveness refuses the live core target")
    return clone


def _require_teardown_evidence(evidence, verify_clone_id):
    if not isinstance(evidence, dict):
        raise MigrateError("VERIFY_CLONE_TEARDOWN_FAILED", "verify-stack teardown returned no evidence")
    if evidence.get("removed") is not True:
        raise MigrateError("VERIFY_CLONE_TEARDOWN_FAILED", "verify-stack teardown did not remove the clone")
    if str(evidence.get("verify_clone_id") or "") != str(verify_clone_id):
        raise MigrateError("VERIFY_CLONE_TEARDOWN_FAILED", "teardown evidence is not bound to the verified clone")
    return evidence


def run_with_cleanup(action, cleanups):
    """Run every cleanup whatever `action` did, and report the first failure with the later ones."""
    failures = []
    for step in (action,) + tuple(cleanups):
        try:
            step()
        except Exception as exc:
            failures.append(exc)
        except BaseException:
            # An interrupt still tears everything down, then stays an interrupt.
            for cleanup in cleanups if step is action else ():
                try:
                    cleanup()
                except Exception:
                    pass
            raise
    if not failures:
        return
    primary = failures[0]
    if len(failures) == 1:
        raise primary
    raise MigrateError(
        getattr(primary, "code", None) or "MIGRATE_STAGE_FAILED",
        "%s; cleanup also failed: %s" % (
            getattr(primary, "message", None) or primary,
            "; ".join("%s: %s" % (getattr(item, "code", type(item).__name__), getattr(item, "message", None) or item)
                      for item in failures[1:])),
    ) from primary


def run_cutover_stage12(verify_clone_id, *, drivers=None, project="mega2", image="mega2:verify-clone",
                        target_server_address=None):
    """Stage 1 then Stage 2 on one clone: start, probe, tear down, and compare the promotable lease."""
    drivers = dict(drivers or {})
    clone_id = str(verify_clone_id or "")
    pg = drivers.get("pg")
    start = drivers.get("start_clone")
    destroy = drivers.get("destroy_clone")
    promotable_id = str(drivers.get("promotable_id") or "")
    if not clone_id or pg is None or start is None or destroy is None or not promotable_id:
        raise MigrateError(
            "VERIFY_CLONE_LIVENESS",
            "stage 1/2 needs verify_clone_id, promotable_id, pg, start_clone and destroy_clone",
        )
    pair = stage12_pair(project, image=image, verify_clone_id=clone_id, target_server_address=target_server_address)
    stages = []
    for stage_number, compose in ((1, pair["stage1"]), (2, pair["stage2"])):
        if str(compose.get("verify_clone_id") or "") != clone_id:
            raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "stage compose left verify_clone_id %s" % clone_id)
        before = outbox_lease_snapshot(pg)
        outcome = {}

        def exercise():
            started = start(compose)
            if not isinstance(started, dict) or not started.get("running"):
                raise MigrateError("VERIFY_CLONE_LIVENESS",
                                   "stage %s did not start clone %s" % (stage_number, clone_id))
            if str(started.get("verify_clone_id") or "") != clone_id:
                raise MigrateError("VERIFY_CLONE_ID_DIVERGED", "started clone is not %s" % clone_id)
            if str(started.get("promotable_id") or "") != promotable_id:
                raise MigrateError("VERIFY_CLONE_LIVENESS", "started clone is not bound to promotable %s" % promotable_id)
            stage_drivers = dict(drivers)
            stage_drivers["clone"] = started
            outcome["liveness"] = run_cutover_liveness(
                clone_id, ssl_reject_handshake=drivers.get("ssl_reject_handshake"), drivers=stage_drivers,
            )

        def teardown():
            outcome["evidence"] = destroy(clone_id, compose)
            _require_teardown_evidence(outcome["evidence"], clone_id)

        def compare_lease():
            outcome["after"] = outbox_lease_snapshot(pg)
            assert_outbox_lease_unchanged(before, outcome["after"])

        run_with_cleanup(exercise, (teardown, compare_lease))
        liveness, evidence, after = outcome["liveness"], outcome["evidence"], outcome["after"]
        stages.append({
            "stage": stage_number,
            "verify_clone_id": clone_id,
            "liveness": liveness,
            "lease_before": before,
            "lease_after": after,
            "teardown": evidence,
        })
    return {
        "verify_clone_id": clone_id,
        "promotable_id": promotable_id,
        "stages": stages,
        "network": cutover_verify_clone_network(clone_id),
    }



PROMOTABLE_NOT_COMMITTING = "PROMOTABLE_NOT_COMMITTING"


OFFICIAL_ADDRESS_REQUIRED = "OFFICIAL_ADDRESS_REQUIRED"


OFFICIAL_REBIND_MISSING = "OFFICIAL_REBIND_MISSING"


OFFICIAL_ADDRESS_MISMATCH = "OFFICIAL_ADDRESS_MISMATCH"


COMMITTED_SYNC_PENDING = "COMMITTED_SYNC_PENDING"


GENERATION_BUMPED = "GENERATION_BUMPED"


PROMOTABLE_PAYLOAD_REQUIRED = "PROMOTABLE_PAYLOAD_REQUIRED"


PROMOTABLE_SWITCH_FAILED = "PROMOTABLE_SWITCH_FAILED"


PROMOTABLE_ROOTS_OVERLAP = "PROMOTABLE_ROOTS_OVERLAP"


STAGE3_RECOVERY_REQUIRED = "STAGE3_RECOVERY_REQUIRED"


COMMITTED_INCOMPLETE = "COMMITTED_INCOMPLETE"


ACTIVE_PAYLOAD_MARKER = "promotable-active.json"


def official_address_text(value):
    """A blank or whitespace-only official address is missing."""
    text = str(value or "").strip()
    if not text:
        raise MigrateError(OFFICIAL_ADDRESS_REQUIRED,
                           "the final start needs the official-address rebind")
    return text


def consume_official_rebind(result, official_address, *, identity_bound=False):
    """Accept the DL-136 `final_production_rebind` result.

    `required: False` is an exemption for a payload without a physical identity
    binding; a bound one needs the rebind's own evidence for this address.
    """
    address = official_address_text(official_address)
    if not isinstance(result, dict):
        raise MigrateError(OFFICIAL_REBIND_MISSING,
                           "official-address rebind did not complete before the final start")
    reported = result.get("target_server_address")
    if reported in (None, ""):
        reported = result.get("address")
    if reported not in (None, "") and str(reported).strip() != address:
        raise MigrateError(OFFICIAL_ADDRESS_MISMATCH,
                           "rebind reported %s, official address is %s" % (reported, address))
    if result.get("required") is False:
        if identity_bound:
            raise MigrateError(OFFICIAL_REBIND_MISSING,
                               "the archive is physically bound; the rebind cannot be skipped")
        return result
    if result.get("required") is True:
        if reported in (None, "") or str(reported).strip() != address:
            raise MigrateError(OFFICIAL_REBIND_MISSING,
                               "production rebind did not report the official target_server_address")
        document = result.get("document")
        if not isinstance(document, dict):
            raise MigrateError(OFFICIAL_REBIND_MISSING,
                               "production rebind did not return the primitive document")
        if "rebound" in document and document.get("rebound") is not True:
            raise MigrateError(OFFICIAL_REBIND_MISSING,
                               "production rebind document did not confirm the official address")
        return result
    raise MigrateError(OFFICIAL_REBIND_MISSING,
                       "official-address rebind evidence is incomplete")


def _rebind_completed(rebind, official_address, *, identity_bound=False):
    """AC4: only the DL-136 production result for exactly this address counts."""
    if rebind is None:
        raise MigrateError(OFFICIAL_REBIND_MISSING,
                           "the final start needs the official-address rebind")
    return consume_official_rebind(rebind(str(official_address)), official_address, identity_bound=identity_bound)


def bound_promotable_id(document):
    binding = (document or {}).get(CUTOVER_BINDING_SECTION) or (document or {}).get("cutover_binding") or {}
    promotable_id = str(binding.get("promotable_id") or (document or {}).get("promotable_id") or "").strip()
    if not promotable_id:
        raise MigrateError(PROMOTABLE_PAYLOAD_REQUIRED,
                           "activation needs the bound promotable_id")
    return promotable_id


def promotable_payload_dir(root):
    return Path(root).joinpath(*[part for part in PROMOTABLE_MOUNT.split("/") if part])


def switch_promotable_to_active(promotable_root, active_root, *, promotable_id):
    """Copy the bound promotable payload into the distinct active root."""
    source_root = Path(promotable_root)
    dest_root = Path(active_root)
    if not source_root.is_dir() or source_root.is_symlink():
        raise MigrateError(PROMOTABLE_PAYLOAD_REQUIRED,
                           "activation needs the bound promotable root")
    source_payload = promotable_payload_dir(source_root)
    if not source_payload.is_dir() or source_payload.is_symlink():
        raise MigrateError(PROMOTABLE_PAYLOAD_REQUIRED,
                           "bound promotable payload is missing at %s" % source_payload)
    if dest_root.exists() and dest_root.is_symlink():
        raise MigrateError(PROMOTABLE_SWITCH_FAILED, "active root must not be a symlink")
    if source_root.exists() and dest_root.exists() and source_root.resolve() == dest_root.resolve():
        raise MigrateError(PROMOTABLE_ROOTS_OVERLAP,
                           "promotable and active roots must be distinct")
    for path in source_payload.rglob("*"):
        if path.is_symlink():
            raise MigrateError(PROMOTABLE_SWITCH_FAILED, "promotable payload carries symlink %s" % path)
    expected = br.bind_tree_digest(source_payload)
    dest_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    dest_payload = promotable_payload_dir(dest_root)
    marker = dest_root / ACTIVE_PAYLOAD_MARKER
    if marker.is_symlink() or (marker.exists() and not marker.is_file()):
        raise MigrateError(PROMOTABLE_SWITCH_FAILED, "the active payload marker is not a regular file")
    if marker.is_file():
        try:
            recorded = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MigrateError(PROMOTABLE_SWITCH_FAILED, "the active payload marker is unreadable") from exc
        if not isinstance(recorded, dict) or str(recorded.get("promotable_id") or "") != str(promotable_id):
            raise MigrateError(PROMOTABLE_SWITCH_FAILED, "the active root belongs to another promotable")
    if os.path.lexists(str(dest_payload)):
        # An interrupted attempt may be resumed, but only when its bytes are
        # proven to be this promotable. Anything else stays untouched.
        if not dest_payload.is_dir() or dest_payload.is_symlink():
            raise MigrateError(PROMOTABLE_SWITCH_FAILED,
                               "active payload path is not a directory")
        if br.bind_tree_digest(dest_payload) != expected:
            raise MigrateError(PROMOTABLE_SWITCH_FAILED,
                               "the existing active payload is not the bound promotable; it was left untouched")
        copied = False
    else:
        dest_payload.parent.mkdir(parents=True, exist_ok=True)
        staging = _promotable_staging_dir(dest_payload.parent)
        try:
            staged = staging / dest_payload.name
            shutil.copytree(source_payload, staged, symlinks=True)
            for path in [staged] + sorted(staged.rglob("*")):
                origin = os.lstat(source_payload / path.relative_to(staged))
                if (origin.st_uid, origin.st_gid) != (os.lstat(path).st_uid, os.lstat(path).st_gid):
                    os.chown(path, origin.st_uid, origin.st_gid, follow_symlinks=False)
                    os.chmod(path, stat.S_IMODE(origin.st_mode))
            if br.bind_tree_digest(staged) != expected:
                raise MigrateError(PROMOTABLE_SWITCH_FAILED,
                                   "the staged active payload differs from the bound promotable")
            _fsync_tree(staged)
            _publish_promotable_tree(staged, dest_payload)
        finally:
            wipe_drill_restore_root(staging)
        _fsync_dir(dest_payload.parent)
        copied = True
    mf.write_private_atomic(marker, json.dumps(
        {"promotable_id": str(promotable_id), "payload_root": str(dest_payload), "payload_sha256": expected},
        sort_keys=True,
    ).encode("utf-8") + b"\n")
    return {
        "promotable_id": str(promotable_id),
        "payload_root": str(dest_payload),
        "payload_sha256": expected,
        "copied": copied,
        "switched": True,
    }


def _fsync_tree(root):
    """Flush every regular file, then every directory, of a tree without symlinks."""
    paths = [Path(root)] + sorted(Path(root).rglob("*"))
    for path in [item for item in paths if item.is_file()] + [item for item in paths if item.is_dir()]:
        handle = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(handle)
        finally:
            os.close(handle)


def _confirm_switch(outcome, promotable_id):
    if not isinstance(outcome, dict) or outcome.get("switched") is not True:
        raise MigrateError(PROMOTABLE_SWITCH_FAILED, "promotable switch did not complete")
    if str(outcome.get("promotable_id") or "") != str(promotable_id):
        raise MigrateError(PROMOTABLE_SWITCH_FAILED, "switched payload is not the bound promotable")
    payload = Path(str(outcome.get("payload_root") or ""))
    if not payload.is_dir() or payload.is_symlink():
        raise MigrateError(PROMOTABLE_SWITCH_FAILED, "switched payload root is missing")
    return str(payload)


def _recover_stage3_before_activation(path, root, *, dir_sync=None):
    """Finish or refuse unfinished Stage 3 evidence before any activation callback."""
    if mf.pending_sync(path):
        try:
            mf.complete_pending_sync(path, dir_sync=dir_sync)
        except (OSError, mf.ManifestError, mf.AuthorityError, mf.ManifestSyncError) as exc:
            raise MigrateError(STAGE3_SYNC_PENDING,
                               "Stage 3 sync must finish before promotable activation") from exc
    secret = Path(root) / REVOKE_SECRET_NAME
    if secret.exists() or secret.is_symlink():
        raise MigrateError(STAGE3_RECOVERY_REQUIRED,
                           "revoke_secret remains; finish Stage 3 recovery before activation")
    if mf.pending_sync(path):
        raise MigrateError(STAGE3_SYNC_PENDING,
                           "Stage 3 sync is still pending")
    return mf.load_manifest(path) or {}


def _committed_activation_state(document):
    address = str((document or {}).get("official_address") or "").strip()
    payload = str((document or {}).get("active_payload_root") or "").strip()
    if str((document or {}).get("challenge_state") or "") != COMMITTED_STATE:
        raise MigrateError(COMMITTED_INCOMPLETE, "COMMITTED reentry lost the committed state")
    if (document or {}).get("promotable_active") is not True:
        raise MigrateError(COMMITTED_INCOMPLETE, "COMMITTED manifest is not promotable_active")
    if not address:
        raise MigrateError(COMMITTED_INCOMPLETE, "COMMITTED manifest has no official_address")
    if (document or {}).get("active_grant") is not None:
        raise MigrateError(COMMITTED_INCOMPLETE, "COMMITTED manifest still holds active_grant")
    if not payload or not Path(payload).is_dir():
        raise MigrateError(COMMITTED_INCOMPLETE, "COMMITTED manifest has no active payload")
    return address, payload


def _durable_sync(sync_fn, path, document, *, dir_sync=None, replace=None):
    kwargs = {}
    if dir_sync is not None:
        kwargs["dir_sync"] = dir_sync
    if replace is not None:
        kwargs["replace"] = replace
    return sync_fn(path, document, **kwargs)


def activate_promotable(manifest_path, *, official_address, rebind, start=None, dir_sync=None,
                        sync=None, replace=None, promotable_root=None, active_root=None,
                        switch=None, authority_root=None, identity_bound=False):
    """Switch the bound promotable payload, commit COMMITTED, then start.

    Unfinished Stage 3 recovery runs first. The intended official address is
    persisted while the target is still committing, before the payload switch
    and the official-address rebind. COMMITTED is written through
    sync_manifest_durable before the optional production start. Generation is
    left unchanged. A COMMITTED re-entry resyncs, reports bumped=0, and can
    finish a start that never completed.
    """
    path = Path(manifest_path)
    root = Path(authority_root) if authority_root else path.parent
    sync_fn = sync or mf.sync_manifest_durable
    handles = acquire_dual_locks(root, path)
    try:
        document = _recover_stage3_before_activation(path, root, dir_sync=dir_sync)
        state = str(document.get("challenge_state") or "")
        generation = mf.current_generation(document)
        if state == COMMITTED_STATE:
            stored, payload = _committed_activation_state(document)
            requested = str(official_address or "").strip()
            if requested and requested != stored:
                raise MigrateError(OFFICIAL_ADDRESS_MISMATCH,
                                   "COMMITTED official_address is %s, reentry asked for %s"
                                   % (stored, requested))
            resync_document = None
            _durable_sync(sync_fn, path, resync_document, dir_sync=dir_sync, replace=replace)
            loaded = mf.load_manifest(path) or {}
            stored, payload = _committed_activation_state(loaded)
            if mf.current_generation(loaded) != generation:
                raise MigrateError(GENERATION_BUMPED, "COMMITTED reentry must not bump generation")
            if mf.pending_sync(path):
                raise MigrateError(COMMITTED_SYNC_PENDING, "COMMITTED reentry was not durably synced")
            if start is not None and loaded.get("production_started") is not True:
                start(payload)
                started = copy.deepcopy(loaded)
                started["production_started"] = True
                started["generation"] = generation
                _durable_sync(sync_fn, path, started, dir_sync=dir_sync, replace=replace)
                loaded = mf.load_manifest(path) or {}
                stored, payload = _committed_activation_state(loaded)
            return {
                "reentry": True,
                "challenge_state": COMMITTED_STATE,
                "generation": generation,
                "bumped": 0,
                "promotable_active": True,
                "official_address": stored,
                "active_payload_root": payload,
                "missing_rebinds": 0,
                "production_started": bool(loaded.get("production_started")),
            }
        if state != COMMITTING_STATE:
            raise MigrateError(PROMOTABLE_NOT_COMMITTING,
                               "promotable becomes active only after committing, not from %s" % (state or "clean"))
        address = official_address_text(official_address)
        stored_intent = str(document.get("official_address") or "").strip()
        if stored_intent and stored_intent != address:
            raise MigrateError(OFFICIAL_ADDRESS_MISMATCH,
                               "activation already bound %s, retry asked for %s" % (stored_intent, address))
        promotable_id = bound_promotable_id(document)
        if not promotable_root or not active_root:
            raise MigrateError(PROMOTABLE_PAYLOAD_REQUIRED,
                               "activation needs the bound promotable root and the active root")
        if not stored_intent:
            intent = copy.deepcopy(document)
            intent["manifest_version"] = intent.get("manifest_version", mf.MANIFEST_VERSION)
            intent["official_address"] = address
            intent["generation"] = generation
            intent["challenge_state"] = COMMITTING_STATE
            try:
                _durable_sync(sync_fn, path, intent, dir_sync=dir_sync, replace=replace)
            except (OSError, mf.ManifestSyncError, mf.ManifestError, mf.AuthorityError) as exc:
                raise MigrateError(COMMITTED_SYNC_PENDING,
                                   "intended official address was not durably persisted") from exc
            document = mf.load_manifest(path) or {}
            if str(document.get("challenge_state") or "") != COMMITTING_STATE:
                raise MigrateError(COMMITTED_SYNC_PENDING, "activation intent left committing")
            if str(document.get("official_address") or "").strip() != address:
                raise MigrateError(COMMITTED_SYNC_PENDING, "intended official address did not land")
        switch_fn = switch or switch_promotable_to_active
        try:
            outcome = switch_fn(promotable_root, active_root, promotable_id=promotable_id)
        except MigrateError:
            raise
        except Exception as exc:
            raise MigrateError(PROMOTABLE_SWITCH_FAILED, "promotable switch failed") from exc
        payload = _confirm_switch(outcome, promotable_id)
        _rebind_completed(rebind, address, identity_bound=identity_bound)
        staged = copy.deepcopy(document)
        staged["manifest_version"] = staged.get("manifest_version", mf.MANIFEST_VERSION)
        staged["challenge_state"] = COMMITTED_STATE
        staged["generation"] = generation
        staged["official_address"] = address
        staged["promotable_active"] = True
        staged["active_promotable_id"] = promotable_id
        staged["active_payload_root"] = payload
        staged["active_grant"] = None
        staged["production_started"] = False
        try:
            _durable_sync(sync_fn, path, staged, dir_sync=dir_sync, replace=replace)
        except (OSError, mf.ManifestSyncError, mf.ManifestError, mf.AuthorityError) as exc:
            persisted = mf.load_manifest(path) or {}
            if str(persisted.get("challenge_state") or "") != COMMITTED_STATE:
                raise MigrateError(COMMITTED_SYNC_PENDING,
                                   "COMMITTED was not durably synced; state stays committing") from exc
            raise MigrateError(COMMITTED_SYNC_PENDING, "COMMITTED landed but directory sync is pending") from exc
        if mf.pending_sync(path):
            raise MigrateError(COMMITTED_SYNC_PENDING, "COMMITTED was not durably synced")
        loaded = mf.load_manifest(path) or {}
        stored, confirmed_payload = _committed_activation_state(loaded)
        if stored != address or confirmed_payload != payload:
            raise MigrateError(COMMITTED_SYNC_PENDING, "COMMITTED did not persist the switched payload")
        if mf.current_generation(loaded) != generation:
            raise MigrateError(GENERATION_BUMPED, "COMMITTED must not bump generation; that bump is DL-153")
        if (path.stat().st_mode & 0o777) != 0o600:
            raise MigrateError(COMMITTED_SYNC_PENDING, "COMMITTED manifest must stay 0600")
        started = False
        if start is not None:
            start(payload)
            marked = copy.deepcopy(loaded)
            marked["production_started"] = True
            marked["generation"] = generation
            _durable_sync(sync_fn, path, marked, dir_sync=dir_sync, replace=replace)
            loaded = mf.load_manifest(path) or {}
            started = loaded.get("production_started") is True
        return {
            "reentry": False,
            "challenge_state": COMMITTED_STATE,
            "generation": generation,
            "bumped": 0,
            "missing_rebinds": 0,
            "official_address": stored,
            "promotable_active": True,
            "active_payload_root": confirmed_payload,
            "production_started": started,
        }
    finally:
        release_dual_locks(handles)



AUTHORITY_SIGNING_DOMAIN = b"mega2-authority-v1\x00"


PINNED_OVERRIDE_NAME = "pinned-images-override.yml"


CUTOVER_COMMITTED_STATE = "cutover_committed"


RESIGN_STATES = (COMMITTING_STATE, COMMITTED_STATE, CUTOVER_COMMITTED_STATE)


SERVICE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _atomic_private_write(path, payload, *, mode=0o600):
    path = Path(path)
    if path.is_symlink():
        raise MigrateError("AUTHORITY_WRITE_FAILED", "%s must not be a symlink" % path.name)
    parent = path.parent
    if parent.is_symlink() or not parent.is_dir():
        raise MigrateError("AUTHORITY_WRITE_FAILED", "authority directory is missing")
    staged = None
    try:
        handle, staged = tempfile.mkstemp(dir=str(parent), prefix=".%s." % path.name, suffix=".tmp")
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload if isinstance(payload, bytes) else payload.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(staged, mode)
        os.replace(staged, str(path))
        staged = None
        os.chmod(path, mode)
        mf.fsync_dir(parent)
    except PermissionError as exc:
        raise MigrateError("AUTHORITY_PERMISSION_DENIED", "cannot write %s: %s" % (path.name, exc)) from exc
    except OSError as exc:
        raise MigrateError("AUTHORITY_WRITE_FAILED", "cannot write %s: %s" % (path.name, exc)) from exc
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)
    if path.is_symlink() or (path.stat().st_mode & 0o777) != mode:
        raise MigrateError("AUTHORITY_WRITE_FAILED", "%s must be a %04o regular file" % (path.name, mode))
    return path


def _validate_cutover_target(path, root, document, *, project=None):
    resolved = Path(root).resolve()
    if Path(path).parent.resolve() != resolved:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest and authority root are different targets")
    recorded = (document or {}).get("authority_root")
    if recorded and Path(str(recorded)).expanduser().resolve() != resolved:
        raise MigrateError("AUTHORITY_CONFLICT", "manifest authority_root does not match the target")
    if project is not None and str((document or {}).get("project") or "") != str(project):
        raise MigrateError("AUTHORITY_CONFLICT", "project does not belong to the target manifest")


def _refuse_unconfirmed_cutover(path):
    if mf.pending_sync(path):
        raise MigrateError("COMMITTED_SYNC_PENDING", "cutover state is not durably confirmed")


def resign_after_committing(manifest_path, authority_root, *, seed, locked=False, generation=None):
    """Re-sign the target authority with target-bound Ed25519 evidence.

    `generation` names the generation about to be published, so the signature
    can be durable before `cutover_committed` admits any writer.
    """
    path = Path(manifest_path)
    root = Path(authority_root)
    seed = bytes(seed)
    if len(seed) != ed25519.SEED_BYTES:
        raise MigrateError("GRANT_KEY_INVALID", "authority re-sign needs a 32-byte seed")
    handles = None if locked else acquire_dual_locks(root, path)
    try:
        document = mf.load_manifest(path) or {}
        _validate_cutover_target(path, root, document)
        state = str(document.get("challenge_state") or "")
        if state not in RESIGN_STATES:
            raise MigrateError("RESIGN_BEFORE_COMMITTING",
                               "target re-sign runs only after committing, not from %s" % (state or "clean"))
        _refuse_unconfirmed_cutover(path)
        target_sha = str(document.get("target_grant_key_sha256") or
                         (document.get(TARGET_PREPARE_SECTION) or {}).get("target_grant_key_sha256") or "")
        public = ed25519.public_key_from_seed(seed)
        if target_sha and target_sha != ed25519.public_key_fingerprint(public):
            raise MigrateError("GRANT_KEY_INVALID", "authority seed does not match the target grant key")
        destination = root / SOURCE_AUTHORITY_ANCHOR
        if destination.exists():
            try:
                previous = json.loads(destination.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise MigrateError("AUTHORITY_CONFLICT", "existing target authority is unreadable") from exc
            if str(previous.get("deployment_id") or "") != str(document.get("deployment_id") or ""):
                raise MigrateError("AUTHORITY_CONFLICT", "existing authority belongs to another deployment")
            if previous.get("project") and str(previous.get("project")) != str(document.get("project") or ""):
                raise MigrateError("AUTHORITY_CONFLICT", "existing authority belongs to another project")
            if previous.get("authority_root") and Path(str(previous["authority_root"])).resolve() != root.resolve():
                raise MigrateError("AUTHORITY_CONFLICT", "existing authority_root belongs to another target")
        anchor = root / PROVENANCE_DIR / PROVENANCE_ANCHOR_NAME
        if anchor.is_symlink() or not anchor.is_file():
            raise MigrateError("PROVENANCE_ANCHOR_MISSING",
                               "re-sign keeps provenance/source-authority-anchor.json")
        before = anchor.read_bytes()
        deployment_id = str(document.get("deployment_id") or "")
        if not deployment_id:
            raise MigrateError("DEPLOYMENT_ID_REQUIRED", "the target manifest has no deployment_id")
        payload = {
            "schema": "mega2.authority.v1",
            "deployment_id": deployment_id,
            "generation": mf.current_generation(document) if generation is None else int(generation),
            "project": str(document.get("project") or ""),
            "authority_root": str(root.resolve()),
        }
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        signature = ed25519.sign(seed, AUTHORITY_SIGNING_DOMAIN + body)
        if not ed25519.verify(public, AUTHORITY_SIGNING_DOMAIN + body, signature):
            raise MigrateError("AUTHORITY_SIGNATURE_INVALID", "the re-signed authority document does not verify")
        signed = dict(payload)
        signed["pubkey"] = public.hex()
        signed["signature"] = signature.hex()
        _atomic_private_write(destination, json.dumps(signed, indent=2, sort_keys=True) + "\n")
        if anchor.read_bytes() != before:
            raise MigrateError("PROVENANCE_ANCHOR_MUTATED",
                               "re-sign must not rewrite the provenance anchor")
        written = json.loads(destination.read_text(encoding="utf-8"))
        if written.get("deployment_id") != deployment_id:
            raise MigrateError("DEPLOYMENT_ID_CHANGED", "re-sign must keep deployment_id")
        if mf.load_manifest(path).get("deployment_id") != deployment_id:
            raise MigrateError("DEPLOYMENT_ID_CHANGED", "re-sign must keep the manifest deployment_id")
        if not ed25519.verify(public, AUTHORITY_SIGNING_DOMAIN + body,
                              bytes.fromhex(str(written.get("signature") or ""))):
            raise MigrateError("AUTHORITY_SIGNATURE_INVALID", "published authority signature does not verify")
        return {
            "path": str(destination),
            "deployment_id": deployment_id,
            "anchor": str(anchor),
            "anchor_unchanged": True,
        }
    finally:
        if not locked:
            release_dual_locks(handles)


IMMUTABLE_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")


def write_pinned_images_override(authority_root, *, project, services, locked=False):
    """AC2/AC8: pinned-images-override.yml names project :current refs and pull_policy: never."""
    root = Path(authority_root)
    manifest = root / mf.MANIFEST_NAME
    handles = None if locked else acquire_dual_locks(root, manifest)
    try:
        document = mf.load_manifest(manifest) or {}
        _validate_cutover_target(manifest, root, document, project=project)
        state = str(document.get("challenge_state") or "")
        if state not in RESIGN_STATES:
            raise MigrateError("RESIGN_BEFORE_COMMITTING",
                               "pinned override is written only after committing, not from %s" % (state or "clean"))
        _refuse_unconfirmed_cutover(manifest)
        project = str(project or "")
        if not SERVICE_NAME.match(project):
            raise MigrateError("PINNED_OVERRIDE_INVALID", "project name is not a safe identifier")
        names = sorted(services or ())
        if not names:
            raise MigrateError("PINNED_OVERRIDE_INVALID", "pinned override needs at least one service")
        lines = ["services:"]
        for service in names:
            image_id = str(services[service] or "")
            if not SERVICE_NAME.match(str(service)) or IMMUTABLE_IMAGE_ID.match(image_id) is None:
                raise MigrateError("PINNED_OVERRIDE_INVALID", "service or image id is not safely pinned")
            ref = "mega2-active/%s/%s:current" % (project, service)
            lines.append("  %s:" % service)
            lines.append("    image: %s" % ref)
            lines.append("    x-mega2-image-id: %s" % image_id)
            lines.append("    pull_policy: never")
        text = "\n".join(lines) + "\n"
        if ":latest" in text or text.count("pull_policy: never") != len(names):
            raise MigrateError("PULL_POLICY_REQUIRED",
                               "pinned-images-override.yml must set pull_policy: never and must not name :latest")
        path = _atomic_private_write(root / PINNED_OVERRIDE_NAME, text)
        return {"path": str(path), "text": text}
    finally:
        if not locked:
            release_dual_locks(handles)


def verify_cutover_artifacts(authority_root, document, *, generation=None):
    """The signed authority and the pinned override must both exist for this generation."""
    root = Path(authority_root)
    document = document or {}
    wanted = mf.current_generation(document) if generation is None else int(generation)
    destination = root / SOURCE_AUTHORITY_ANCHOR
    try:
        if destination.is_symlink() or (destination.stat().st_mode & 0o777) != 0o600:
            raise ValueError("not a 0600 regular file")
        signed = json.loads(destination.read_text(encoding="utf-8"))
        payload = {key: signed[key] for key in ("schema", "deployment_id", "generation", "project", "authority_root")}
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        public = bytes.fromhex(str(signed["pubkey"]))
        signature = bytes.fromhex(str(signed["signature"]))
        if not ed25519.verify(public, AUTHORITY_SIGNING_DOMAIN + body, signature):
            raise ValueError("the signature does not verify")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise MigrateError("CUTOVER_ARTIFACTS_REQUIRED",
                           "the re-signed target authority is missing or invalid: %s" % exc) from exc
    expected = {
        "deployment_id": str(document.get("deployment_id") or ""),
        "project": str(document.get("project") or ""),
        "generation": wanted,
        "authority_root": str(root.resolve()),
    }
    for field, value in expected.items():
        if payload[field] != value:
            raise MigrateError("CUTOVER_ARTIFACTS_REQUIRED",
                               "the signed target authority names another %s" % field)
    override = root / PINNED_OVERRIDE_NAME
    try:
        if override.is_symlink() or (override.stat().st_mode & 0o777) != 0o600:
            raise ValueError("not a 0600 regular file")
        text = override.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise MigrateError("CUTOVER_ARTIFACTS_REQUIRED",
                           "the pinned image override is missing or invalid: %s" % exc) from exc
    pinned = text.count("    image: mega2-active/%s/" % expected["project"])
    if not pinned or text.count("pull_policy: never") != pinned or ":latest" in text:
        raise MigrateError("CUTOVER_ARTIFACTS_REQUIRED", "the pinned image override does not pin this project")
    return {"authority": str(destination), "override": str(override), "generation": wanted,
            "pubkey_sha256": ed25519.public_key_fingerprint(public)}


def commit_cutover_committed(manifest_path, *, dir_sync=None, seed=None, services=None):
    """AC3: syncing cutover_committed makes generation exactly one greater than before the commit.

    `cutover_committed` admits ordinary writers, so the signed authority and the
    pinned override of the new generation are published and verified first. An
    interruption leaves COMMITTED and the retry signs the same generation again;
    a repeat call never bumps the generation.
    """
    path = Path(manifest_path)
    root = path.parent
    handles = acquire_dual_locks(root, path)
    try:
        document = mf.load_manifest(path) or {}
        state = str(document.get("challenge_state") or "")
        if state not in (COMMITTED_STATE, CUTOVER_COMMITTED_STATE):
            raise MigrateError("CUTOVER_COMMITTED_REQUIRES_COMMITTED",
                               "cutover_committed is written only after COMMITTED, not from %s" % (state or "clean"))
        reentry = state == CUTOVER_COMMITTED_STATE
        if not reentry and (seed is None or not services):
            raise MigrateError("CUTOVER_ARTIFACTS_REQUIRED",
                               "cutover_committed needs the target signing seed and the immutable service images")
        if mf.pending_sync(path):
            mf.complete_pending_sync(path, dir_sync=dir_sync)
            document = mf.load_manifest(path) or {}
        before = mf.current_generation(document)
        intended = before if reentry else before + 1

        def publish_artifacts():
            if services:
                write_pinned_images_override(
                    root, project=str(document.get("project") or ""), services=services, locked=True)
            authority = None
            if seed is not None:
                authority = resign_after_committing(path, root, seed=seed, locked=True, generation=intended)
            return authority, verify_cutover_artifacts(root, document, generation=intended)

        if reentry:
            resync = None
            mf.sync_manifest_durable(path, resync, dir_sync=dir_sync)
            loaded = mf.load_manifest(path) or {}
            if mf.current_generation(loaded) != before:
                raise MigrateError("GENERATION_BUMP", "cutover_committed reentry must not bump generation")
            authority, artifacts = publish_artifacts()
            result = {"reentry": True, "generation": before, "bumped": 0, "artifacts": artifacts}
            if authority is not None:
                result["authority"] = authority
            return result
        authority, artifacts = publish_artifacts()
        staged = copy.deepcopy(document)
        staged["manifest_version"] = staged.get("manifest_version", mf.MANIFEST_VERSION)
        staged["challenge_state"] = CUTOVER_COMMITTED_STATE
        staged["generation"] = intended
        staged["active_grant"] = None
        mf.sync_manifest_durable(path, staged, dir_sync=dir_sync)
        if mf.pending_sync(path):
            raise MigrateError("COMMITTED_SYNC_PENDING", "cutover_committed was not durably synced")
        loaded = mf.load_manifest(path) or {}
        generation = mf.current_generation(loaded)
        if str(loaded.get("challenge_state") or "") != CUTOVER_COMMITTED_STATE:
            raise MigrateError("COMMITTED_SYNC_PENDING", "cutover_committed did not land in the manifest")
        if generation != intended:
            raise MigrateError("GENERATION_BUMP",
                               "cutover_committed generation %s is not %s" % (generation, intended))
        return {"reentry": False, "generation": generation, "previous": before, "bumped": 1,
                "authority": authority, "artifacts": artifacts}
    finally:
        release_dual_locks(handles)


def open_production_nginx(manifest_path, starter, *, locked=False):
    """Serialize the final durable check and starter through the dual locks."""
    path = Path(manifest_path)
    root = path.parent
    handles = None if locked else acquire_dual_locks(root, path)
    try:
        document = mf.load_manifest(path) or {}
        state = str(document.get("challenge_state") or "")
        if state != CUTOVER_COMMITTED_STATE or mf.pending_sync(path):
            raise MigrateError("NGINX_BEFORE_COMMITTED",
                               "production nginx opens only after cutover_committed is durable")
        verify_cutover_artifacts(root, document)
        if starter is None:
            raise MigrateError("NGINX_STARTER_REQUIRED", "production nginx needs a starter")
        return {"opened": True, "nginx": starter()}
    finally:
        if not locked:
            release_dual_locks(handles)


def seal_source_migrated_out(source_manifest, *, dir_sync=None):
    """Verify an already durable migrated-out record without overwriting newer state."""
    path = Path(source_manifest)
    root = path.parent
    handles = acquire_dual_locks(root, path)
    try:
        document = mf.load_manifest(path) or {}
        if str(document.get("challenge_state") or "") != "migrated-out":
            raise MigrateError("SOURCE_NOT_MIGRATED_OUT",
                               "the source stays migrated-out after cutover")
        if mf.pending_sync(path):
            mf.complete_pending_sync(path, dir_sync=dir_sync)
            document = mf.load_manifest(path) or {}
        if str(document.get("challenge_state") or "") != "migrated-out":
            raise MigrateError("SOURCE_NOT_MIGRATED_OUT", "the source left migrated-out")
        return {"challenge_state": "migrated-out", "generation": mf.current_generation(document),
                "authority_tx_id": int(document.get("authority_tx_id") or 0)}
    finally:
        release_dual_locks(handles)



def _docker_tag_run(docker, argv):
    runner = getattr(docker, "run", None)
    if not callable(runner):
        raise MigrateError("DOCKER_RUN_REQUIRED", "project pin needs a docker run() client")
    result = runner(*argv)
    if isinstance(result, (tuple, list)) and len(result) >= 3:
        return int(result[0]), str(result[1] or ""), str(result[2] or "")
    if isinstance(result, dict):
        return int(result.get("returncode", result.get("rc", 1))), str(result.get("stdout") or ""), str(result.get("stderr") or "")
    if isinstance(result, int):
        return result, "", ""
    return (0 if result else 1), "", ""


def pin_project_current(docker, *, project, services):
    """Validate the whole mapping, then tag only project :current references."""
    project = str(project or "")
    if not SERVICE_NAME.match(project):
        raise MigrateError("PINNED_OVERRIDE_INVALID", "project name is not a safe identifier")
    if not isinstance(services, dict) or not services:
        raise MigrateError("PINNED_OVERRIDE_INVALID", "project pin needs at least one service")
    operations = []
    for service in sorted(services):
        image_id = services[service]
        if not SERVICE_NAME.match(str(service)):
            raise MigrateError("PINNED_OVERRIDE_INVALID", "service name is not a safe identifier")
        if ":latest" in str(image_id or ""):
            raise MigrateError("LATEST_TAG_MUTATED", "a project pin must not use the shared :latest tag")
        if IMMUTABLE_IMAGE_ID.match(str(image_id or "")) is None:
            raise MigrateError("PINNED_OVERRIDE_INVALID", "service image id is not immutable content")
        target = "mega2-active/%s/%s:current" % (project, service)
        operations.append((str(image_id), target))
    pinned = []
    for image_id, target in operations:
        rc, _stdout, stderr = _docker_tag_run(docker, ["tag", image_id, target])
        if rc != 0:
            code = "PIN_PERMISSION_DENIED" if ("permission" in stderr.lower() or "denied" in stderr.lower()) else "ACTIVE_TAG_FAILED"
            error = MigrateError(code, "cannot set %s: %s" % (target, stderr.strip()))
            error.completed = list(pinned)
            raise error
        pinned.append(target)
    return {"pinned": pinned, "latest": []}


def start_production_outbox(manifest_path, starter, *, probe=None, locked=False, dir_sync=None):
    """Start the worker after durable COMMITTED and record it only once it is observed.

    `probe()` answers whether this project's worker is running. The intent that
    is persisted before a start says only that one may have happened, so a retry
    asks the probe: a running worker is adopted, an absent one is started.
    """
    path = Path(manifest_path)
    handles = None if locked else acquire_dual_locks(path.parent, path)
    try:
        document = mf.load_manifest(path) or {}
        state = str(document.get("challenge_state") or "")
        if state not in (COMMITTED_STATE, CUTOVER_COMMITTED_STATE) or mf.pending_sync(path):
            raise MigrateError("OUTBOX_BEFORE_COMMITTED", "production outbox starts only after COMMITTED is durable")
        if document.get("outbox_active"):
            return {"started": False, "idempotent": True, "worker": "outbox_worker"}
        if starter is None:
            raise MigrateError("OUTBOX_STARTER_REQUIRED", "production outbox needs a starter")
        if probe is None:
            raise MigrateError("OUTBOX_PROBE_REQUIRED", "production outbox needs a running-worker probe")
        if not document.get("outbox_intent"):
            intent = copy.deepcopy(document)
            intent["manifest_version"] = intent.get("manifest_version", mf.MANIFEST_VERSION)
            intent["outbox_intent"] = True
            mf.sync_manifest_durable(path, intent, dir_sync=dir_sync)
            document = mf.load_manifest(path) or {}
        started_now = probe() is not True
        worker = starter() if started_now else "outbox_worker"
        if started_now and probe() is not True:
            raise MigrateError("OUTBOX_WORKER_NOT_RUNNING",
                               "the outbox worker is not running after its start; retry the import")
        staged = copy.deepcopy(document)
        staged["manifest_version"] = staged.get("manifest_version", mf.MANIFEST_VERSION)
        staged["outbox_active"] = True
        staged["outbox_intent"] = False
        mf.sync_manifest_durable(path, staged, dir_sync=dir_sync)
        if mf.pending_sync(path):
            raise MigrateError("COMMITTED_SYNC_PENDING", "outbox activation was not durably synced")
        return {"started": started_now, "idempotent": not started_now, "worker": worker}
    finally:
        if not locked:
            release_dual_locks(handles)


def _passphrase_from_options(options, drivers):
    drivers = dict(drivers or {})
    if drivers.get("passphrase") is not None:
        return drivers["passphrase"]
    if (options or {}).get("passphrase_file") or (options or {}).get("passphrase_fd") is not None:
        return resolve_export_passphrase(options)["passphrase"]
    raise MigrateError("CUTOVER_PASSPHRASE_REQUIRED", "cutover needs --passphrase-file or --passphrase-fd")


def export_cutover_bundle(options, envelope, *, drivers=None):
    """Authenticate and inspect a cutover bundle through the production exporter."""
    header = envelope.get("header") or {}
    if str(header.get("bundle_kind") or "") != CUTOVER_BUNDLE_KIND:
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "cutover export needs a cutover bundle")
    passphrase = _passphrase_from_options(options, drivers)
    verified_header, plaintext = stream_decrypt_with_payload_mac(envelope, passphrase=passphrase)
    return {
        "ok": True,
        "bundle_kind": CUTOVER_BUNDLE_KIND,
        "header": verified_header,
        "payload_sha256": hashlib.sha256(plaintext).hexdigest(),
        "payload_bytes": len(plaintext),
    }


CUTOVER_SOURCE_PLAN_KEYS = ("preflight", "freeze", "dump", "identity_pg", "payload", "stage1", "stage2",
                            "stage3", "out_dir")


def _tar_cutover_payload(path, members):
    """Write `(name, file)` pairs into one tar with fixed metadata."""
    names = set()
    with tarfile.open(str(path), mode="w") as archive:
        for name, source in members:
            if name in names:
                raise MigrateError("ARCHIVE_TAR_UNSAFE", "duplicate cutover member %s" % name)
            names.add(name)
            with open(str(source), "rb") as handle:
                info = tarfile.TarInfo(name)
                info.size = os.fstat(handle.fileno()).st_size
                info.mode = EXPORT_MEMBER_MODE
                archive.addfile(info, handle)
    return sorted(names)


def run_cutover_export(options, *, drivers):
    """One source freeze through to a sealed cutover bundle.

    Order: read-only preflight, Phase 1 (locks, anchors, REVOKE, stop, renames),
    drain and dumps, identity and seal, Stages 1 to 3, then the bundle. Every
    refusal that needs no write comes first. A later failure leaves the recorded
    freeze in place; `migrate unfreeze` is its way back.
    """
    plan = dict(drivers["source_freeze"])
    missing = [key for key in CUTOVER_SOURCE_PLAN_KEYS if plan.get(key) is None]
    if missing:
        raise MigrateError("CUTOVER_EXPORT_DRIVERS_REQUIRED",
                           "a source freeze needs its drivers: %s" % ", ".join(missing))
    passphrase = _passphrase_from_options(options, drivers)
    freeze = dict(plan["freeze"])
    root, manifest_path, tx_id = freeze["authority_root"], freeze["manifest_path"], freeze["tx_id"]
    grant_key = grant_public_view(root)
    bundle = Path(plan["out_dir"]) / ("cutover-%s.json" % tx_id)
    if not bundle.parent.is_dir() or os.path.lexists(str(bundle)):
        raise MigrateError("CUTOVER_EXPORT_DESTINATION", "%s must be new, in an existing directory" % bundle)
    checked = migrate_export_preflight(**plan["preflight"])
    class_a = checked.get("class_a")
    try:
        supplied = freeze.get("freeze_manifest")
        if supplied is not None and supplied != checked["freeze_manifest"]:
            raise MigrateError(
                "PREIMAGE_DRIFT", "the supplied freeze_manifest is not the one this preflight just measured",
            )
        freeze["freeze_manifest"] = checked["freeze_manifest"]
        check_phase1_dump_plan(**dict(
            plan["dump"], lock_state=(checked["freeze_manifest"].get("external_pg") or {}).get("lock_state") or {},
        ))
        # One project lock from the first freeze write to the published bundle:
        # `migrate unfreeze` must never run between two of these stages.
        with _freeze_lock_scope(root, freeze["project"], freeze["docker"]) as held, export_plaintext_guard() as workdir:
            frozen = run_phase1_freeze(**dict(freeze, held_lock=held, class_a_preflight=class_a))
            document = frozen["state"]
            dumped = phase1_disable_and_dump(**dict(
                plan["dump"], lock_state=document["external_pg_lock_state"], services=document["services"],
                out_dir=os.path.join(workdir, "dumps"), work_root=os.path.join(workdir, "pgdata"),
            ))
            write_pre_freeze_state(root, document)
            dumps = [item for part in ("external", "embedded") for item in (dumped[part] or {}).get("dumps") or ()]
            sealed = export_identity_and_seal(
                pg=plan["identity_pg"], managed_dbs=[item["database"] for item in dumps], renamed=frozen["renamed"],
                identity_path=os.path.join(workdir, EXPORT_IDENTITY_MEMBER), dump_result={"dumps": dumps},
                authority_root=root, document=document,
            )
            document = read_pre_freeze_state(root)
            stages = deliver_stages(
                authority_root=root, document=document, stage1=lambda: plan["stage1"](document),
                stage2=lambda: plan["stage2"](document), dir_sync=freeze.get("dir_sync"),
            )
            if not stages["ok"]:
                raise MigrateError(stages["code"], "the source freeze failed at %s" % stages["failed_stage"])
            proof = run_stage3(authority_root=root, document=document, **plan["stage3"](document))
            members = [(EXPORT_IDENTITY_MEMBER, sealed["identity"]["path"])]
            members += [("db/%s.dump" % item["database"], item["dump"]) for item in dumps]
            members += list(plan["payload"](document))
            payload = os.path.join(workdir, "payload.tar")
            names = _tar_cutover_payload(payload, members)
            ciphertext = os.path.join(workdir, "ciphertext.bin")
            source = mf.load_manifest(manifest_path)
            envelope = seal_bundle_to_file(
                plaintext_path=payload, ciphertext_path=ciphertext, passphrase=passphrase,
                master_salt=secrets.token_bytes(MASTER_SALT_BYTES), enc_salt=secrets.token_bytes(ENC_SALT_BYTES),
                header_fields={
                    "bundle_kind": CUTOVER_BUNDLE_KIND, "project": source["project"],
                    "source_deployment_id": source["deployment_id"], "source_generation": mf.current_generation(source),
                    "freeze_seq": document["freeze_seq"], "physical_identity_member": EXPORT_IDENTITY_MEMBER,
                    "source_grant_pubkey_pem": grant_key["source_grant_pubkey_pem"],
                    "source_grant_key_sha256": grant_key["source_grant_key_sha256"],
                },
            )
            # Recorded before the archive is public: authorize-cutover accepts only this digest.
            document = read_pre_freeze_state(root)
            document["exported_bundle"] = {
                "name": bundle.name, "final_snapshot_sha256": envelope["final_snapshot_sha256"],
            }
            write_pre_freeze_state(root, document)
            staged = bundle.with_name(".%s.tmp" % bundle.name)
            try:
                write_bundle_archive(staged, {
                    "header": envelope["header"], "raw_ciphertext": Path(ciphertext).read_bytes(),
                })
                with open(str(staged), "rb") as handle:
                    os.fsync(handle.fileno())
                os.link(str(staged), str(bundle))
            finally:
                if staged.exists():
                    staged.unlink()
            mf.fsync_dir(bundle.parent)
    finally:
        # Phase 1 releases the fstab lock it took over; this covers every exit before that.
        _release_class_a_lock(class_a)
    return {
        "ok": True, "bundle_kind": CUTOVER_BUNDLE_KIND, "bundle": str(bundle), "tx_id": tx_id,
        "freeze_seq": document["freeze_seq"], "members": names, "stage3": proof,
        "final_snapshot_sha256": envelope["final_snapshot_sha256"],
    }


def cutover_export_command(options, *, drivers=None, out=None, err=None):
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        archive = (options or {}).get("archive")
        if not archive and (drivers or {}).get("source_freeze") is not None:
            print(json.dumps(run_cutover_export(options, drivers=drivers), sort_keys=True, default=str), file=out)
            return 0
        if not archive or not Path(str(archive)).is_file():
            raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "migrate export --intent=cutover needs a cutover bundle")
        envelope = read_cutover_archive(archive)
        exporter = (drivers or {}).get("export_cutover") or export_cutover_bundle
        result = exporter(options, envelope, drivers=drivers)
        print(json.dumps(result, sort_keys=True, default=str), file=out)
        return 0
    except (MigrateError, mf.AuthorityError, mf.ManifestSyncError) as exc:
        print(json.dumps(_cli_refusal(exc).as_dict()), file=err)
        return 2


def _load_grant_receipt(receipt):
    if isinstance(receipt, dict):
        return receipt
    if receipt in (None, ""):
        return None
    path = Path(str(receipt))
    if not path.is_file():
        raise MigrateError(CUTOVER_GRANT_REQUIRED_CODE, "authorize-cutover needs a signed grant receipt")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError(CUTOVER_GRANT_REQUIRED_CODE, "grant receipt is unreadable: %s" % exc) from exc
    if not isinstance(loaded, dict):
        raise MigrateError(CUTOVER_GRANT_REQUIRED_CODE, "authorize-cutover needs a signed grant receipt")
    return loaded


def _grant_for_verification(receipt):
    """Accept both the ten-field grant and the production receipt envelope."""
    if (receipt or {}).get("source_grant_pubkey_pem"):
        verify_grant_receipt(receipt)
        keep = tuple(CUTOVER_GRANT_FIELDS) + tuple(GRANT_RECEIPT_PRODUCTION_KEYS)
        return {key: receipt[key] for key in keep if key in receipt}
    return receipt


def assert_local_grant_source(manifest_path, verified, receipt=None):
    """The frozen local source must be the same deployment, generation and snapshot."""
    document = mf.load_manifest(manifest_path) or {}
    if str(document.get("deployment_id") or "") != str(verified.get("source_deployment_id") or ""):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "receipt source deployment does not match the frozen source")
    if int(document.get("generation") or 0) != int(verified.get("source_generation") or 0):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "receipt source generation does not match the frozen source")
    recorded_snapshot = document.get("final_snapshot_sha256") or document.get("frozen_final_snapshot_sha256")
    if recorded_snapshot and str(recorded_snapshot) != str(verified.get("final_snapshot_sha256") or ""):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "receipt snapshot does not match the frozen source")
    pinned = document.get("source_grant_key_sha256")
    if pinned and str(pinned) != grant_public_fingerprint(receipt or verified):
        raise MigrateError("GRANT_SOURCE_MISMATCH", "receipt issuing key does not match the frozen source")
    return {"deployment_id": document.get("deployment_id"), "generation": mf.current_generation(document)}


GRANT_REQUEST_SCHEMA = "mega2.cutover-grant-request.v1"
GRANT_REQUEST_FIELDS = ("target_id", "target_challenge", "revoke_commit", "bundle")


def grant_request_inputs(request, manifest_path, authority_root, *, now=None):
    """Turn an operator's grant request into the ten payload fields and the bundle identity.

    The request names the target (`prepare-target` prints its id, challenge and
    revoke commit) and the sealed cutover bundle. Every source field is read
    from the frozen manifest and the bundle digest is recomputed.
    """
    extra = sorted(set(request) - set(GRANT_REQUEST_FIELDS) - {"schema", "grant_tx_id"})
    missing = [key for key in GRANT_REQUEST_FIELDS if not isinstance(request.get(key), str) or not request[key]]
    if extra or missing:
        raise MigrateError(
            CUTOVER_GRANT_REQUIRED_CODE, "grant request fields are wrong: missing=%s unknown=%s" % (missing, extra),
        )
    envelope = read_cutover_archive(request["bundle"])
    header = envelope["header"]
    try:
        digest = final_snapshot_sha256(
            canonical_header_bytes(header), bytes.fromhex(header["master_salt_hex"]),
            bytes.fromhex(header["enc_salt_hex"]), envelope["raw_ciphertext"],
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise MigrateError(CUTOVER_BUNDLE_REQUIRED_CODE, "the cutover bundle header is unusable") from exc
    if digest != header.get("final_snapshot_sha256"):
        raise MigrateError("GRANT_SNAPSHOT_MISMATCH", "the bundle does not match its own final_snapshot_sha256")
    document = mf.load_manifest(manifest_path) or {}
    freeze_seq = document.get("freeze_seq")
    if freeze_seq is None:
        freeze_seq = (document.get("freeze_intent") or {}).get("freeze_seq")
    binding = "|".join([request["target_id"], request["target_challenge"], request["revoke_commit"], digest])
    fields = {
        "source_deployment_id": document.get("deployment_id"),
        "source_generation": mf.current_generation(document),
        "grant_tx_id": request.get("grant_tx_id")
        or "grant-%s" % hashlib.sha256(binding.encode("utf-8")).hexdigest()[:32],
        "target_id": request["target_id"],
        "target_challenge": request["target_challenge"],
        "revoke_commit": request["revoke_commit"],
        "freeze_seq": freeze_seq,
        "final_snapshot_sha256": digest,
    }
    if not document.get("active_grant") and not os.path.lexists(str(grant_receipt_path(authority_root))):
        fields["issued_at_utc"] = grant_timestamp(now=now)
        fields["expires_at_utc"] = grant_timestamp(GRANT_TTL_SECONDS, now=now)
    return fields, {
        "bundle_kind": header.get("bundle_kind"), "final_snapshot_sha256": digest, "source": dict(header),
    }


def _frozen_pg_session(authority_root, drivers):
    """The external PostgreSQL session of the recorded freeze, or `None` for bundled PGDATA."""
    if drivers.get("frozen_pg") is not None:
        return drivers["frozen_pg"]
    if not freeze_state_path(authority_root).is_file():
        return None
    lock_state = read_pre_freeze_state(authority_root).get("external_pg_lock_state") or {}
    dsn = resolve_revoke_pg_dsn(drivers.get("env"))
    if lock_state.get("no_external_pg") is True or not dsn:
        return None
    return PsqlPg(dsn, database=str(lock_state.get("maintenance_db") or "postgres"))


def authorize_cutover_command(options, *, drivers=None, out=None, err=None):
    """Issue the source grant from a grant request, or replay an already signed receipt."""
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        if (options or {}).get("dry_run"):
            raise MigrateError("DRY_RUN_UNSUPPORTED", "authorize-cutover does not support --dry-run")
        drivers = dict(drivers or {})
        supplied = drivers.get("grant_receipt")
        if supplied is None:
            supplied = (options or {}).get("grant_receipt")
        receipt = _load_grant_receipt(supplied)
        if not receipt:
            raise MigrateError(CUTOVER_GRANT_REQUIRED_CODE,
                               "authorize-cutover needs a grant request or a signed grant receipt")
        issuing = receipt.get("schema") == GRANT_REQUEST_SCHEMA
        if not issuing:
            verified = verify_cutover_grant(_grant_for_verification(receipt), now=drivers.get("now"))
        manifest_path = drivers.get("manifest_path")
        if not manifest_path:
            root = resolve_revoke_authority_root(drivers.get("project") or resolve_export_project(drivers))
            manifest_path = root / mf.MANIFEST_NAME
        authority_root = Path(str(drivers.get("authority_root") or Path(str(manifest_path)).parent))
        document = mf.load_manifest(manifest_path) if Path(str(manifest_path)).is_file() else None
        if not document:
            raise MigrateError("CUTOVER_MANIFEST_REQUIRED", "authorize-cutover needs the frozen source manifest")
        docker = drivers.get("docker") or mf.DockerClient()
        project = document.get("project")
        cold_proof = drivers.get("cold_proof") or frozen_layer_proof(
            authority_root, frozen_pg=_frozen_pg_session(authority_root, drivers),
            statvfs=drivers.get("statvfs") or os.statvfs,
        )
        source_paths = drivers.get("source_paths")
        if issuing:
            fields, bundle = grant_request_inputs(receipt, manifest_path, authority_root, now=drivers.get("now"))
            issued = authorize_cutover(
                manifest_path=manifest_path, authority_root=authority_root, tx_id=fields["grant_tx_id"],
                payload_fields=fields, bundle=bundle, docker=docker, cold_proof=cold_proof,
                now=drivers.get("now"), lock_env=drivers.get("lock_env"), dir_sync=drivers.get("dir_sync"),
                source_paths=source_paths, mapping_capture=drivers.get("mapping_capture"),
            )
            print(json.dumps({
                "ok": True, "grant_tx_id": issued["receipt"]["grant_tx_id"], "idempotent": issued["idempotent"],
                "receipt_path": str(grant_receipt_path(authority_root)),
                "receipt_sha256": issued["receipt"]["receipt_sha256"],
                "challenge_state": mf.load_manifest(manifest_path)["challenge_state"],
            }, sort_keys=True), file=out)
            return 0
        # Authority is inspected read-only before the first lock file exists.
        grant_authority(manifest_path, authority_root, docker=docker, project=project)
        assert_local_grant_source(manifest_path, verified, _grant_for_verification(receipt))
        locks = upd.lock_all_state_roots(project, env=drivers.get("lock_env"), extra_roots=[authority_root])
        try:
            grant_authority(manifest_path, authority_root, docker=docker, project=project)
            document = mf.load_manifest(manifest_path)
            assert_local_grant_source(manifest_path, verified, _grant_for_verification(receipt))
            _refuse_recorded_grant_conflict(document.get("active_grant"), None, verified)
            recheck_cold_freeze(authority_root, document, cold_proof=cold_proof)
            require_pre_authorization_proofs(authority_root, document)
            require_source_mapping_proofs(
                authority_root, capture=drivers.get("mapping_capture"), source_paths=source_paths,
            )
            committed = commit_active_grant(manifest_path, verified, dir_sync=drivers.get("dir_sync"))
        finally:
            upd.release_all_state_roots(locks)
        print(json.dumps({"ok": True, "grant_tx_id": verified["grant_tx_id"],
                          "challenge_state": committed["challenge_state"]}, sort_keys=True), file=out)
        return 0
    except (MigrateError, upd.LockError, mf.AuthorityError) as exc:
        error = exc if isinstance(exc, MigrateError) else MigrateError(exc.code, exc.message)
        print(json.dumps(error.as_dict()), file=err)
        return 2


def cutover_command(options, *, drivers=None, out=None, err=None):
    err = err or sys.stderr
    print(json.dumps(MigrateError("MIGRATE_ENTRY_UNWIRED",
                                  "standalone migrate cutover is not one of the three DL-154 entries").as_dict()), file=err)
    return 2



DEFAULT_DISPATCH = {
    "migrate unfreeze": unfreeze_command,
    "migrate export": export_command,
    "migrate export drill": export_command,
    "migrate unfreeze revoke-receipt": revoke_unfreeze_command,
    "migrate import drill": drill_import_command,
    "migrate drill-cleanup": drill_cleanup_command,
    "migrate prepare-target": prepare_target_command,
    "migrate revoke-cutover": revoke_cutover_command,
    "migrate import cutover": cutover_import_command,
    "migrate export cutover": cutover_export_command,
    "migrate authorize-cutover": authorize_cutover_command,
    "migrate cutover": cutover_command,
}


register_manifest_ops()


if __name__ == "__main__":
    sys.exit(main())
