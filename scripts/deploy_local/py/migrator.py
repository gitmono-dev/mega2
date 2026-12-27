"""Migrate export freeze and unfreeze state machine.

Every host, Docker and PostgreSQL interaction is routed through injected
drivers so the whole freeze sequence can be exercised offline: a driver only
has to answer ``run(argv) -> (returncode, stdout, stderr)`` for the host and
``query(sql, params)`` / ``execute(sql, params)`` for PostgreSQL. The module
never opens a socket, spawns a container or writes outside the authority root
it is handed.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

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


def migrate_export_authority(manifest_path, authority_root=None):
    """Canonical (2): the operation-indexed, read-only write authority check.

    `inspect_local_write_authority(manifest, "migrate_export", read_only=True)`
    refuses a frozen or pending state before a single query is issued, so a
    second `migrate export` can never re-enter an existing freeze.
    """
    info = mf.inspect_local_write_authority(
        manifest_path, MIGRATE_EXPORT_OP, read_only=True, authority_root=authority_root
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


if __name__ == "__main__":
    sys.exit(main())
