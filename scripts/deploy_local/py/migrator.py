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
from contextlib import contextmanager
from pathlib import Path
import shutil

try:
    from . import backup_restore as br
    from . import manifest as mf
    from . import platform_probe as probe
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import backup_restore as br
    import manifest as mf
    import platform_probe as probe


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

MIGRATE_EXPORT_CLI_OPEN = False
MIGRATE_UNFREEZE_CLI_OPEN = False
MIGRATE_REVOKE_RECEIPT_CLI_OPEN = False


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
    return {
        "migrate export": MIGRATE_EXPORT_CLI_OPEN,
        "migrate unfreeze": MIGRATE_UNFREEZE_CLI_OPEN,
        "migrate unfreeze revoke-receipt": MIGRATE_REVOKE_RECEIPT_CLI_OPEN,
    }


def migrate_gate_refusal_code(entry):
    """Refusal code for a `migrate` entry that is still closed, else ``None``."""
    if entry == "migrate export":
        return None if MIGRATE_EXPORT_CLI_OPEN else "MIGRATE_EXPORT_NOT_YET_ENABLED"
    if entry == "migrate unfreeze":
        return None if MIGRATE_UNFREEZE_CLI_OPEN else "MIGRATE_UNFREEZE_NOT_YET_ENABLED"
    if entry == "migrate unfreeze revoke-receipt":
        return None if MIGRATE_REVOKE_RECEIPT_CLI_OPEN else "MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED"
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
    """Every privilege letter granted to `role`, across repeated ACL entries."""
    letters = []
    for entry in datacl or ():
        grantee, _, privileges = str(entry).partition("=")
        if len(grantee) >= 2 and grantee[0] == '"' and grantee[-1] == '"':
            grantee = grantee[1:-1].replace('""', '"')
        if grantee == role:
            letters.append(privileges.split("/")[0])
    return "".join(letters)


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
        if not depends or depends[0].get("shared") is None:
            raise MigrateError(
                "BACKUP_CONSISTENCY_UNPROVABLE",
                "unrelated database %s ownership read-back returned no row" % unrelated_db,
            )
        shared = int(depends[0].get("shared"))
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
            rows = pg.query(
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
        gucs = _require_complete_rows(pg.query(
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
        schema_acl = _require_complete_rows(pg.query(
            "SELECT n.nspname AS schema, c.relname AS relation, c.relacl AS acl "
            "FROM pg_namespace n JOIN pg_class c ON c.relnamespace = n.oid "
            "WHERE n.nspname <> 'pg_catalog' AND %s = %s",
            (db, db),
        ), [], "schema acl")
        default_acl = _require_complete_rows(pg.query(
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
        return list(business_targets)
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
    authority = migrate_export_authority(manifest_path, authority_root)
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
    trace = assert_preflight_left_no_trace(authority_root, statements)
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
    """Parse the `migrate` command line into command, intent and receipt."""
    options = {"command": None, "intent": None, "revoke_receipt": None}
    pending = list(argv)
    if not pending:
        raise MigrateError("MISSING_SUBCOMMAND", "migrate needs export or unfreeze")
    command = pending.pop(0)
    if command not in ("export", "unfreeze"):
        raise MigrateError("UNKNOWN_MIGRATE_COMMAND", "unknown migrate command %r" % command)
    options["command"] = command
    while pending:
        token = pending.pop(0)
        if token.startswith("--intent="):
            options["intent"] = token.split("=", 1)[1]
            continue
        if token == "--intent":
            if not pending:
                raise MigrateError("MISSING_VALUE", "--intent needs a value")
            options["intent"] = pending.pop(0)
            continue
        if token == "--revoke-receipt":
            if not pending:
                raise MigrateError("MISSING_VALUE", "--revoke-receipt needs a receipt path")
            options["revoke_receipt"] = pending.pop(0)
            continue
        if token.startswith("-"):
            raise MigrateError("UNKNOWN_ARGUMENT", "unknown migrate argument %r" % token)
        raise MigrateError("UNRESOLVED_ARGUMENT", "unexpected argument %r" % token)
    if command == "export" and options["intent"] not in ("cutover", "drill"):
        raise MigrateError("MIGRATE_EXPORT_INTENT", "migrate export needs --intent=cutover or --intent=drill")
    if command == "unfreeze" and options["intent"] is not None:
        raise MigrateError("UNKNOWN_ARGUMENT", "migrate unfreeze takes no --intent")
    return options


def migrate_cli(argv, *, out=None, err=None, drivers=None, dispatch=None):
    """`deploy-local.sh migrate ...` entry. Returns the process exit code.

    A closed entry refuses with `MIGRATE_EXPORT_NOT_YET_ENABLED`,
    `MIGRATE_UNFREEZE_NOT_YET_ENABLED` or
    `MIGRATE_REVOKE_RECEIPT_NOT_YET_ENABLED` before any driver is touched.
    """
    out = out or sys.stdout
    err = err or sys.stderr
    try:
        options = parse_migrate_args(argv)
    except MigrateError as exc:
        print(json.dumps(exc.as_dict()), file=err)
        return 2
    if options["command"] == "export":
        entry = "migrate export"
    elif options["revoke_receipt"] is not None:
        entry = "migrate unfreeze revoke-receipt"
    else:
        entry = "migrate unfreeze"
    code = migrate_gate_refusal_code(entry)
    if code:
        print(json.dumps(MigrateError(code, "%s is not open in this snapshot" % entry).as_dict()), file=err)
        return 2
    handlers = DEFAULT_DISPATCH if dispatch is None else dispatch
    handler = handlers.get(entry)
    if handler is None:
        print(json.dumps(MigrateError("MIGRATE_ENTRY_UNWIRED", "%s has no handler yet" % entry).as_dict()), file=err)
        return 2
    return handler(options, drivers=drivers, out=out, err=err)


DEFAULT_DISPATCH = {}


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
        elif char.isascii() and (char.isalnum() or char in "_.:"):
            escaped.append(char)
        else:
            escaped.append("\\x%02x" % ord(char))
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


def _marker_allowed(name, project):
    if str(name).startswith(FROZEN_MARKER_PREFIX):
        return True
    if str(name).startswith(OWNER_MARKER_PREFIX):
        return bool(project) and str(name) == OWNER_MARKER_PREFIX + str(project)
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
            if name in allowed or _marker_allowed(name, project):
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
    tokens = [token.strip() for token in str(values.get("Options") or "").split(",") if token.strip()]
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


def class_a_precheck(freeze_manifest, *, system, host=None, fstab_path=None, unit_name=None, branch="fstab",
                     lstat=os.lstat, listdir=os.listdir, layers=None, extra_roots=None, reader=None):
    """AC6: the whole Class A preflight; every refusal carries `STORAGE_FENCE_UNPROVABLE`."""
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
            base_proof = darwin_class_a_precheck(
                freeze_manifest, host=host, fstab_path=fstab_path or "/private/etc/fstab",
            )
            groups = list((freeze_manifest.get("mount_groups") or {}).keys())
            fstab_proof = darwin_fstab_precheck(
                host,
                fstab_path=fstab_path or "/private/etc/fstab",
                mounts=groups,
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


def _close_quietly(fd):
    if fd is None:
        return
    try:
        os.close(fd)
    except OSError:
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
                          lstat=os.lstat, open_fn=os.open, fstat=os.fstat, flock=fcntl.flock):
    """Volume, vifs, existence and the held lock. The lock is released on refusal."""
    volume = darwin_etc_volume_precheck(host, etc_path=etc_path, mounts=mounts)
    busy = darwin_vifs_precheck(host)
    existence = probe_fstab_existence(fstab_path, lstat=lstat)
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
    try:
        pending = int(rows[0].get("pending"))
    except (TypeError, ValueError) as exc:
        raise MigrateError(
            "BACKUP_CONSISTENCY_UNPROVABLE", "prepared-transaction count is not an integer",
        ) from exc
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
    """The standard 11-field service snapshot, pinned to the image id."""
    snapshot = br.service_snapshot(raw)
    policy = (raw.get("HostConfig") or {}).get("RestartPolicy") or {}
    image_id = str(raw.get("Image") or snapshot.get("image_id") or "")
    if existed and (not image_id or image_id.endswith(":latest")):
        raise MigrateError("SHARED_LATEST_MUTATION", "freeze snapshot for %s has no immutable image id" % service)
    digest = str(rendered_compose_sha256 or "")
    if existed and len(digest) != 64:
        raise MigrateError("FREEZE_SERVICE_INCOMPLETE", "service %s lacks rendered_compose_sha256" % service)
    entry = {
        "service": service or snapshot["name"],
        "existed": bool(existed),
        "cid": str(raw.get("Id") or snapshot.get("id") or ""),
        "image_ref": snapshot["image"],
        "image_id": image_id,
        "repo_digests": _image_repo_digests(docker, image_id) if existed else [],
        "rollback_tag": rollback_tag,
        "rendered_compose_sha256": digest,
        "was_running": bool(snapshot["running"]),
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
    if not path.is_file():
        raise MigrateError("FREEZE_STATE_MISSING", "no %s under the authority root" % FREEZE_STATE_NAME)
    return validate_pre_freeze_state(json.loads(path.read_text(encoding="utf-8")))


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
    state["lock_phase"] = "revoked"
    state["revoked"] = True
    state["roles"] = roles
    state["control_roles"] = controls
    return state


def quarantine_path_for(mount, src, tx_id):
    return str(Path(str(mount)) / (".mega2-frozen-%s-%s" % (tx_id, Path(str(src)).name)))


def capture_tree_modes(root):
    """Keep the stop-window record bounded to the root and first-level entries."""
    root = Path(str(root))
    modes = {".": stat.S_IMODE(os.lstat(root).st_mode)}
    for path in sorted(root.iterdir(), key=lambda item: item.name):
        modes[path.name] = stat.S_IMODE(os.lstat(path).st_mode)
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
            planned.append({"mount": mount, "src": src, "frozen": target})
    if not planned:
        raise MigrateError("FREEZE_RENAME_FAILED", "phase 1 has no bind to rename")
    return planned


def freeze_phase1_renames(freeze_manifest, tx_id, *, planned=None):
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
            "owner_markers": sorted(path.name for path in Path(target).glob(".mega2-owner-*")),
        })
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
        }
        if existence.get("existed"):
            for key in ("dev", "ino", "mode", "size"):
                if key not in existence:
                    raise MigrateError("FREEZE_RECOVERY_INCOMPLETE", "Darwin fstab proof lacks %s" % key)
                fstab[key] = existence.get(key)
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
            "fstab": {"path": str(fstab_path or "/etc/fstab"), "units": units},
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
    try:
        lock_fd = os.open(str(root / ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        mf._verify_lock_container(docker, handle.cid, handle.token, expected_name=handle.name)
        yield handle
    finally:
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
):
    """Class A, locks, adoption, durable records, CID barrier, then renames."""
    docker = DockerCallAdapter(docker)
    controls = list(
        control_roles if control_roles is not None
        else (freeze_manifest.get("external_pg") or {}).get("control_roles") or ()
    )
    _freeze_scope_ok(freeze_manifest, managed_roles, controls)
    validate_freeze_manifest(freeze_manifest)
    assert_mount_group_coverage(freeze_manifest)
    host_system = system or platform.system()
    with _freeze_lock_scope(authority_root, project, docker):
        resume = _same_tx_resume(authority_root, tx_id)
        if resume is None:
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
        adopted_now = False
        if resume is None and authority_info.get("state") != "v1_ready":
            authority_info = _adopt_before_prepared(manifest_path, authority_info, docker)
            adopted_now = True
        authority_doc = authority_info.get("manifest") or mf.load_manifest(manifest_path)
        if resume is None and adopted_now and authority_doc is not None:
            freeze_manifest = dict(freeze_manifest)
            freeze_manifest["project"] = authority_doc.get("project")
            freeze_manifest["deployment_id"] = authority_doc.get("deployment_id")
            freeze_manifest["generation"] = authority_doc.get("generation")
        if resume is None:
            _bind_freeze_preflight(freeze_manifest, authority_doc, freeze_seq)
        elif authority_doc is not None and authority_doc.get("challenge_state") not in ("cutover-frozen", "clean"):
            raise MigrateError("AUTHORITY_STATE_BLOCKED", "anchor-pending resume found an unexpected challenge state")
        managed_dbs = list((freeze_manifest.get("external_pg") or {}).get("managed_dbs") or ())
        lock_state = (freeze_manifest.get("external_pg") or {}).get("lock_state") or {}
        if resume is None and lock_state.get("no_external_pg") is not True:
            assert_no_managed_prepared_xacts(pg, managed_dbs)
        class_a = None
        if resume is None:
            class_a = class_a_precheck(
                freeze_manifest,
                system=host_system,
                host=host,
                fstab_path=fstab_path,
                unit_name=unit_name,
                branch=branch,
                listdir=listdir,
                layers=layers,
                extra_roots=extra_roots,
            )
        try:
            if resume is not None:
                document = resume
                anchors = write_authority_anchors(
                    manifest_path, authority_root, document,
                    tx_id=tx_id, freeze_seq=freeze_seq, mega2_root=mega2_root,
                    dir_sync=dir_sync, authority_info=authority_info, docker=docker,
                )
            else:
                reconcile_freeze_inventory(docker, project, freeze_manifest, containers)
                services = {}
                expected_ids = {}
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
                    expected_ids[service] = services[service]["cid"]
                records = recovery_records_from_class_a(class_a, system=host_system, fstab_path=fstab_path)
                document = build_pre_freeze_state(
                    tx_id=tx_id, project=project, freeze_seq=freeze_seq, services=services,
                    freeze_manifest=freeze_manifest,
                    fstab=records["fstab"], systemd=records["systemd"], lvm=records["lvm"],
                )
                document["planned_renames"] = plan_phase1_renames(freeze_manifest, tx_id)
                document["tree_modes"] = {
                    item["src"]: capture_tree_modes(item["src"]) for item in document["planned_renames"]
                }
                document["rollback_compose"] = br.rollback_compose_path(authority_root, tx_id).name
                document["deployment_id"] = (authority_doc or {}).get("deployment_id")
                document["generation"] = (authority_doc or {}).get("generation")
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
            expected_ids = {
                name: document["services"][name]["cid"] for name in present
            }
            try:
                barrier = br.close_stop_barrier(docker, present, expected_ids=expected_ids)
            except br.BackupError as exc:
                raise MigrateError(exc.code, getattr(exc, "message", str(exc))) from exc
            document["barrier"] = barrier["fields"]
            _persist(authority_root, document, "stopped")
            renamed = freeze_phase1_renames(freeze_manifest, tx_id, planned=document["planned_renames"])
            document["renamed"] = renamed["renamed"]
            _persist(authority_root, document, "phase1")
        except Exception:
            if class_a is not None:
                _release_class_a_lock(class_a)
            raise
        if class_a is not None:
            _release_class_a_lock(class_a)
    return {
        "tx_id": tx_id,
        "class_a": class_a,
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


def external_pg_dump_argv(image, out_dir, database, export_role, *, socket_dir="/run/postgresql"):
    """The least-privilege `pg_dump -Fc` argv for one managed database."""
    return [
        "run", "--rm", "--network", "none",
        "-v", "%s:%s:ro" % (socket_dir, "/run/postgresql"),
        "-v", "%s:/export:rw" % out_dir,
        "--entrypoint", "pg_dump", image,
        "-Fc", "-h", "/run/postgresql", "-U", export_role,
        "-d", database, "-f", "/export/%s.dump" % database,
    ]


def dump_external_managed_pg(docker, image, out_dir, databases, export_role, *,
                             socket_dir="/run/postgresql"):
    """AC5: isolated `pg_dump -Fc` as `export_role` over every enabled database."""
    if not databases:
        raise MigrateError("PG_EXPORT_FAILED", "no enabled database was selected for the export")
    if export_role in ("", "postgres"):
        raise MigrateError("PG_EXPORT_FAILED", "export_role must be a dedicated least-privilege role")
    br.ensure_private_dir(out_dir)
    dumps = []
    for database in databases:
        argv = external_pg_dump_argv(image, out_dir, database, export_role, socket_dir=socket_dir)
        if br._network_mode(argv) != "none":
            raise MigrateError("EXPORT_NOT_ISOLATED", "the external pg_dump must run with --network none")
        rc, out, err = docker.run(argv)
        if rc != 0:
            raise MigrateError("PG_EXPORT_FAILED", "pg_dump failed for %s: %s" % (database, err.strip()))
        dumps.append({
            "database": database,
            "dump": str(Path(str(out_dir)) / ("%s.dump" % database)),
            "role": export_role,
        })
    return {"databases": list(databases), "dumps": dumps, "format": "custom", "role": export_role,
            "network": "none"}


def frozen_pgdata_export_argv(image, copy_dir, socket_dir, out_dir, database, user="postgres"):
    """`pg_dump -Fc` against the isolated `0700` copy of the frozen `PGDATA`."""
    return [
        "run", "--rm", "--network", "none",
        "-v", "%s:/var/lib/postgresql/data:ro" % copy_dir,
        "-v", "%s:/run/postgresql:rw" % socket_dir,
        "-v", "%s:/export:rw" % out_dir,
        "--entrypoint", "pg_dump", image,
        "-Fc", "-h", "/run/postgresql", "-U", user,
        "-d", database, "-f", "/export/%s.dump" % database,
    ]


def control_data_state(docker, image, copy_dir):
    """AC7: exactly one `Database cluster state:` field equal to `shut down`."""
    argv = [
        "run", "--rm", "--network", "none",
        "-v", "%s:/var/lib/postgresql/data:ro" % copy_dir,
        "--entrypoint", "pg_controldata", image, "/var/lib/postgresql/data",
    ]
    rc, out, err = docker.run(argv)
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
    """AC6-AC8: dump the embedded `PGDATA` from its `0700` frozen copy."""
    src, work = _disjoint_paths(pgdata, work_root)
    copy_dir = work / "pgdata-copy"
    socket_dir = work / "socket"
    out_dir = work / "export"
    before = tree_digest(src)
    copy = br.frozen_pgdata_copy(src, copy_dir)
    br.ensure_private_dir(socket_dir)
    br.ensure_private_dir(out_dir)
    control = control_data_state(docker, image, copy_dir)
    dumps = []
    for database in databases:
        argv = frozen_pgdata_export_argv(image, copy_dir, socket_dir, out_dir, database, user=user)
        if br._network_mode(argv) != "none":
            raise MigrateError("EXPORT_NOT_ISOLATED", "the embedded pg_dump must run with --network none")
        rc, out, err = docker.run(argv)
        if rc != 0:
            raise MigrateError("PG_EXPORT_FAILED", "pg_dump failed for %s: %s" % (database, err.strip()))
        dumps.append({"database": database, "dump": str(out_dir / ("%s.dump" % database))})
    after = tree_digest(src)
    if before != after:
        raise MigrateError("PGDATA_MUTATED", "the source PGDATA changed during the frozen export")
    shutil.rmtree(str(copy_dir), ignore_errors=True)
    shutil.rmtree(str(socket_dir), ignore_errors=True)
    return {
        "copy": copy,
        "dumps": dumps,
        "control": control,
        "network": "none",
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


def _require_stop_barrier(docker, lock_state):
    """AC2: any still-running container needs a completed stop barrier first."""
    containers = getattr(docker, "containers", None) or {}
    running = []
    for name, doc in containers.items():
        state = doc.get("State") or {}
        if state.get("Running"):
            running.append(name)
    if not running:
        return None
    proof = (lock_state or {}).get("barrier") or {}
    fields = proof.get("fields") if isinstance(proof, dict) else None
    if not fields:
        raise MigrateError(
            "STOP_BARRIER_OPEN",
            "containers %s are still running; the stop barrier must close before the drain" % ",".join(sorted(running)),
        )
    for name in running:
        entry = fields.get(name) or {}
        if entry.get("running") is not False or entry.get("restart_policy") != "no" or entry.get("status") != "exited":
            raise MigrateError("STOP_BARRIER_OPEN", "stop barrier for %s is not proven" % name)
    return proof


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


def phase1_disable_and_dump(*, pg, lock_state, managed_dbs, managed_roles, docker=None, image=None,
                            out_dir=None, databases=(), export_role="mega2_export", unrelated_db=None,
                            maintenance_db=None, pgdata=None, work_root=None, embedded_databases=()):
    """DL-74: scope proof, one REVOKE per database, scoped drain, 2PC recheck, dumps."""
    _validate_freeze_scope(managed_dbs, managed_roles, lock_state, unrelated_db=unrelated_db, maintenance_db=maintenance_db)
    _require_stop_barrier(docker, lock_state)
    lock_state = lock_managed_pg_for_freeze(pg, lock_state, managed_roles)
    statements = list(lock_state.get("statements") or ())
    drained = br.drain_external_pg_sessions(pg, managed_dbs, managed_roles, maintenance_db=maintenance_db)
    statements.append(br.DRAIN_SQL)
    _verify_terminated(pg, drained, managed_dbs, managed_roles)
    prepared = assert_no_managed_prepared_xacts(pg, managed_dbs, phase="migrate-phase1")
    external = None
    if databases and docker is not None:
        external = dump_external_managed_pg(docker, image, out_dir, databases, export_role)
    embedded = None
    if pgdata and docker is not None:
        embedded = frozen_pgdata_dump(docker, image, pgdata, work_root, embedded_databases)
    unrelated = None
    if unrelated_db:
        unrelated = assert_unrelated_database_untouched(pg, unrelated_db, statements)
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
    """AC1: one connection per database; the binding is never the connection's DB."""
    control = pg.query(br.PG_CONTROL_SQL, ())
    system_identifier = control[0].get("system_identifier") if control else None
    databases = {}
    for database in managed_dbs:
        if hasattr(pg, "use"):
            pg.use(database, None)
        rows = pg.query(br.PHYSICAL_IDENTITY_SQL, (database,))
        if not rows:
            raise MigrateError("PG_IDENTITY_METADATA_MISSING", "no catalog row for database %s" % database)
        row = rows[0]
        binding = int(row.get("binding_triggers") or 0) > 0
        entry = {
            "datname": database,
            "oid": int(row["oid"]),
            "system_identifier": row.get("system_identifier") or system_identifier,
            "mst2_metadata_namespace": int(row.get("metadata_namespaces") or 0) > 0,
            "mst2_metadata_family_identity": binding,
            "has_mst2_physical_identity_binding": binding,
            "qualified_metadata_family": qualified_metadata_family_entry(database, row["oid"], binding),
        }
        databases[database] = entry
    document = {
        "schema": br.PG_IDENTITY_SCHEMA,
        "captured_at": br.utc_now(),
        "system_identifier": system_identifier,
        "has_mst2_physical_identity_binding": any(
            entry["has_mst2_physical_identity_binding"] for entry in databases.values()
        ),
        "databases": databases,
    }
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


def seal_frozen_groups(renamed, *, chmod=os.chmod, authority_root=None, document=None):
    """AC2: after the dump lands, remove every write bit without following links.

    Original modes are recorded before the first chmod. When `authority_root`
    and `document` are supplied, they are persisted into the freeze state so a
    retry never mistakes sealed modes for originals.
    """
    sealed = []
    modes = {}
    for entry in renamed:
        root = entry["frozen"] if isinstance(entry, dict) else str(entry)
        root = str(root)
        if os.path.islink(root):
            raise MigrateError("FREEZE_SEAL_SYMLINK", "frozen group root is a symlink: %s" % root)
        modes[root] = capture_tree_modes(root)
        paths = [Path(root)] + list(_walk_no_follow(root))
        for path in paths:
            info = os.lstat(str(path))
            if stat.S_ISLNK(info.st_mode):
                continue
            chmod(str(path), stat.S_IMODE(info.st_mode) & ~0o222)
        sealed.append(root)
    writable = 0
    for root in sealed:
        for path in [Path(root)] + list(_walk_no_follow(root)):
            info = os.lstat(str(path))
            if not stat.S_ISLNK(info.st_mode) and stat.S_IMODE(info.st_mode) & 0o222:
                writable += 1
    if authority_root is not None and document is not None:
        updated = dict(document)
        updated["seal_modes"] = modes
        updated["sealed_groups"] = sealed
        write_pre_freeze_state(authority_root, updated)
    return {"sealed": sealed, "modes": modes, "writable": writable}


def export_identity_and_seal(*, pg, managed_dbs, renamed, identity_path, chmod=os.chmod,
                             dump_result=None, authority_root=None, document=None):
    """DL-144: require completed dumps, write the identity, then seal every group."""
    if not renamed:
        raise MigrateError("FREEZE_SEAL_EMPTY", "no frozen group was recorded to seal")
    if dump_result is not None:
        for item in dump_result.get("dumps") or []:
            dump = Path(str(item.get("dump")))
            if not dump.is_file() or dump.stat().st_size == 0:
                raise MigrateError(
                    "PG_EXPORT_FAILED",
                    "dump for %s is missing or empty" % item.get("database"),
                )
    document_id = collect_freeze_pg_identity(pg, managed_dbs)
    path = write_freeze_pg_identity(identity_path, document_id)
    seal = seal_frozen_groups(renamed, chmod=chmod, authority_root=authority_root, document=document)
    return {"identity": {"path": str(path), "document": document_id}, "seal": seal}

if __name__ == "__main__":
    sys.exit(main())
