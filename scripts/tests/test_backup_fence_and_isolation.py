"""DL-19: canonical backup preflight, prepared fence state and atomic staging."""
import copy
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deploy_local.py import app
from deploy_local.py import backup_restore as br
from deploy_local.py import manifest as mf
from tests.test_authority_guards_and_repair import FakeDocker as AuthorityDocker


CANONICAL_FIELDS = (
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
SQL_CREATEROLE = "SELECT rolcreaterole AS ok FROM pg_roles WHERE rolname = current_user"
SQL_SIGNAL = (
    "SELECT CASE WHEN current_setting('server_version_num')::int >= 160000 "
    "THEN pg_has_role(current_user, 'pg_signal_backend', 'USAGE') "
    "ELSE pg_has_role(current_user, 'pg_signal_backend', 'MEMBER') END AS ok"
)
SQL_REVOKE = (
    "SELECT d.datname, (pg_get_userbyid(d.datdba) = current_user) AS ok "
    "FROM pg_database d WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
SQL_SHARED = (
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
SQL_SESSIONS = (
    "SELECT DISTINCT a.usename, a.datname FROM pg_stat_activity a "
    "JOIN pg_roles r ON r.rolname = ANY(%s) AND pg_has_role(a.usename, r.rolname, 'USAGE') "
    "WHERE a.datname IS NOT NULL AND NOT (a.datname = ANY(%s)) "
    "AND NOT (EXISTS (SELECT 1 FROM pg_roles su WHERE su.rolname = a.usename AND su.rolsuper) "
    "AND NOT (a.usename = ANY(%s))) ORDER BY a.usename, a.datname"
)
SQL_TARGET_CONNECT = (
    "SELECT d.datname, pg_get_userbyid(d.datdba) AS owner, "
    "CASE WHEN a.grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END AS grantee, "
    "a.privilege_type AS privilege "
    "FROM pg_database d "
    "LEFT JOIN LATERAL aclexplode(COALESCE(d.datacl, acldefault('d', d.datdba))) a ON true "
    "WHERE d.datname = ANY(%s) ORDER BY d.datname, grantee, privilege"
)
SQL_ROLE_PRIVS = (
    "SELECT r.rolname AS role, r.rolsuper, r.rolinherit, r.rolcreaterole, r.rolcreatedb, "
    "r.rolcanlogin, r.rolreplication, r.rolbypassrls, r.rolconnlimit FROM pg_roles r "
    "WHERE r.rolname = ANY(%s) OR r.rolname = current_user ORDER BY r.rolname"
)
SQL_DB_GUCS = (
    "SELECT d.datname, COALESCE(s.setconfig, ARRAY[]::text[]) AS gucs FROM pg_database d "
    "LEFT JOIN pg_db_role_setting s ON s.setdatabase = d.oid AND s.setrole = 0 "
    "WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
SQL_DB_CONNLIMIT = (
    "SELECT d.datname, d.datconnlimit AS connlimit FROM pg_database d "
    "WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
SQL_DEFAULT_ACL = (
    "SELECT pg_get_userbyid(a.defaclrole) AS role, n.nspname AS schema_name, "
    "a.defaclobjtype AS objtype, a.defaclacl AS acl FROM pg_default_acl a "
    "LEFT JOIN pg_namespace n ON n.oid = a.defaclnamespace "
    "WHERE pg_get_userbyid(a.defaclrole) = ANY(%s) OR pg_get_userbyid(a.defaclrole) = current_user "
    "ORDER BY role, schema_name, objtype"
)
SQL_MEMBERSHIPS = (
    "SELECT r.rolname AS role, m2.rolname AS member, m.admin_option AS admin_option, "
    "CASE WHEN current_setting('server_version_num')::int >= 160000 THEN m.inherit_option "
    "ELSE m2.rolinherit END AS inherit_option FROM pg_auth_members m "
    "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles m2 ON m2.oid = m.member "
    "WHERE r.rolname = ANY(%s) OR m2.rolname = ANY(%s) ORDER BY role, member"
)
SQL_DB_PREIMAGE = (
    "SELECT d.datname, d.datacl AS acl, "
    "COALESCE((SELECT jsonb_agg(jsonb_build_object('role', CASE WHEN s.setrole = 0 THEN 'ALL' "
    "ELSE pg_get_userbyid(s.setrole) END, 'settings', s.setconfig, 'setdatabase', s.setdatabase) "
    "ORDER BY s.setdatabase, s.setrole) "
    "FROM pg_db_role_setting s WHERE s.setdatabase = d.oid OR s.setdatabase = 0), '[]'::jsonb) AS settings "
    "FROM pg_database d WHERE d.datname = ANY(%s) ORDER BY d.datname"
)
SQL_ROLE_PREIMAGE = (
    "SELECT r.rolname AS role, r.rolconnlimit AS connlimit FROM pg_roles r "
    "WHERE r.rolname = ANY(%s) OR r.rolname = current_user ORDER BY r.rolname"
)
SQL_OBJECT_PREIMAGE = (
    "SELECT current_database() AS datname, current_user AS role, n.nspname AS schema_name, "
    "c.relname AS table_name, c.relkind AS kind, n.nspacl AS schema_acl, c.relacl AS table_acl "
    "FROM pg_namespace n LEFT JOIN pg_class c ON c.relnamespace = n.oid AND c.relkind IN ('r','p','v','m','f','S') "
    "WHERE n.nspname <> 'information_schema' AND n.nspname !~ '^pg_' "
    "ORDER BY n.nspname, c.relname NULLS FIRST"
)
SQL_IDENTITY = "SELECT current_user AS role, current_database() AS datname"


def normalized(sql):
    return " ".join(sql.split())


def manifest_doc(root, **overrides):
    document = {
        "schema_version": 1,
        "project": "mega2",
        "deployment_id": "dep-0001",
        "authority_root": str(root),
        "generation": 1,
        "authority_tx_id": 0,
        "challenge_state": "clean",
        "active_grant": None,
        "pinned_images": {},
    }
    document.update(overrides)
    return document


def write_manifest(root, **overrides):
    path = Path(root) / "deployment-manifest.json"
    path.write_text(json.dumps(manifest_doc(root, **overrides)), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def container_doc(service, image_id="sha256:aaa", running=True, policy="unless-stopped", retries=3,
                  container_name=None):
    name = container_name or service
    return {
        "Name": "/" + name,
        "Id": "cid-" + name,
        "Image": image_id,
        "Config": {
            "Image": "mega2:" + service,
            "Labels": {br.COMPOSE_SERVICE_LABEL: service},
        },
        "RepoDigests": ["mega2@sha256:" + ("c" * 64)],
        "State": {"Status": "running" if running else "exited", "Running": running},
        "HostConfig": {"RestartPolicy": {"Name": policy, "MaximumRetryCount": retries}},
        "rollback_tag": "mega2-rollback/mega2/%s:tx-1" % service,
        "rendered_compose_sha256": "d" * 64,
    }


def _role_privs(limit):
    return {
        "rolsuper": False,
        "rolinherit": True,
        "rolcreaterole": False,
        "rolcreatedb": False,
        "rolcanlogin": True,
        "rolreplication": False,
        "rolbypassrls": False,
        "rolconnlimit": limit,
    }


def external_lock_state(databases=("project",), roles=("mega2_app",)):
    expected = set(roles) | {"admin"}
    acl = {db: ["admin=CTc/admin", "mega2_app=C/admin"] for db in databases}
    settings = {db: [] for db in databases}
    return {
        "topology": "external",
        "mechanism": "revoke_connect",
        "lock_phase": "unmodified",
        "apply_order": list(databases),
        "managed_roles": list(roles),
        "control_role": "admin",
        "orig_managed_db_acl": acl,
        "orig_managed_db_settings": settings,
        "orig_datacl": {db: list(acl[db]) for db in databases},
        "orig_schema_table_acl": {
            db: [{"datname": db, "schema_name": "public", "table_name": None,
                  "kind": None, "schema_acl": ["admin=U/admin"], "table_acl": None}]
            for db in databases
        },
        "orig_role_privs": {role: _role_privs(-1 if role == "admin" else 10) for role in expected},
        "orig_db_gucs": {db: [] for db in databases},
        "orig_connlimit": {db: -1 for db in databases},
        "orig_default_acl": {role: [] for role in expected},
        "orig_role_memberships": [
            {"role": "mega2_app", "member": "admin", "admin_option": True, "inherit_option": False}
        ],
        "orig_db_settings": {db: [] for db in databases},
        "orig_role_connlimits": {role: (-1 if role == "admin" else 10) for role in expected},
    }


def backup_fixture(tx_id, containers, lock, **kwargs):
    """Supply the full prepared preimage alongside the test driver's ACL evidence."""
    if not lock.get("apply_order"):
        state = br.internal_pg_lock_state()
    else:
        state = external_lock_state(lock["apply_order"], lock.get("roles", ("mega2_app",)))
        for key in ("maintenance_db", "roles", "preimage", "revoked", "statements", "orig_managed_db_acl", "acl_only"):
            if key in lock:
                state[key] = lock[key]
        state["orig_datacl"] = copy.deepcopy(state["orig_managed_db_acl"])
        state.setdefault("preimage", state["orig_datacl"])
    return br.fence_state_document(tx_id, containers, state, **kwargs)


def prepared_document():
    return br.fence_state_document(
        "tx-1",
        [container_doc("mega2"), container_doc("rustfs", image_id="sha256:bbb")],
        external_lock_state(),
        expected_services=["mega2", "rustfs", "megaui-next"],
        created_at="2026-12-26T00:00:00Z",
        service_metadata={
            "megaui-next": {
                "rendered_compose_sha256": "e" * 64,
                "repo_digests": [],
            }
        },
    )


class FakeDocker(AuthorityDocker):
    """Create matching daemon anchors and a private local authority record."""

    def __init__(self, authority_root, deployment="dep-0001"):
        super().__init__()
        project = "mega2"
        name = "mega2-auth-" + project
        labels = mf.expected_labels(project, deployment, str(authority_root))
        self.volumes[name] = {"Name": name, "Labels": labels}
        self.add_container(name, labels=labels, mounts=[{
            "Type": "volume", "Name": name, "Destination": "/var/run/mega2-authority-pin", "RW": False,
        }])
        self.add_image("nginx:stable-alpine")
        private = tempfile.TemporaryDirectory()
        unittest.addModuleCleanup(private.cleanup)
        old = os.environ.get("MEGA2_LOCAL_AUTHORITY_DIR")
        if old is None:
            unittest.addModuleCleanup(os.environ.pop, "MEGA2_LOCAL_AUTHORITY_DIR", None)
        else:
            unittest.addModuleCleanup(os.environ.__setitem__, "MEGA2_LOCAL_AUTHORITY_DIR", old)
        os.environ["MEGA2_LOCAL_AUTHORITY_DIR"] = private.name
        mf.establish_local_authority_record(deployment, project, str(authority_root), self)
        self.calls.clear()


def attach_authority(docker, root, deployment="dep-0001"):
    """Route daemon authority and project lock operations to the shared fake."""
    authority = FakeDocker(root, deployment)
    original = docker.run

    def run(argv, **kwargs):
        if kwargs or "curl" in argv or argv[-1] == getattr(getattr(docker, "rustfs", None), "name", None):
            return original(argv, **kwargs)
        if (argv[:3] == ["inspect", "--type", "container"]
                or argv[:2] in (["volume", "inspect"], ["volume", "ls"])
                or argv[0] in ("images", "info")
                or argv[:2] == ["image", "ls"]
                or argv[:2] == ["image", "inspect"] and argv[-1] in authority.images
                or argv[0] == "run" and ("--entrypoint" in argv and ("--rm" in argv or "mega2-lock-mega2" in argv))
                or argv[0] == "rm" and authority.find_container(argv[-1])
                or argv[0] == "ps" and (deployment == "dep-0001" or not any("compose.service=" in str(arg) for arg in argv) and "--format" not in argv)):
            return authority.run(*argv)
        return original(argv)

    docker.run = run


class MissingAnchorDocker:
    """Read-only Docker driver that reports no authority anchors."""

    def __init__(self):
        self.calls = []

    def run(self, *argv):
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            argv = tuple(argv[0])
        argv = tuple(str(part) for part in argv)
        self.calls.append(list(argv))
        if argv[:1] in (("images",), ("ps",)):
            return 0, "", ""
        return 1, "", "No such object: %s" % " ".join(argv)


class FakePg:
    """Resolve only exact, independently transcribed catalog SQL statements.

    Unknown, corrupted, or substring-only lookalike SQL fails immediately. The
    rows are computed from role, membership, ACL, dependency and session state,
    rather than returned by matching a substring in the query text.
    """

    def __init__(self):
        self.queries = []
        self.reads = []
        self.executed = []
        self.current_user = "admin"
        self.connected_database = "postgres"
        self.server_version_num = 180000
        self.roles = {
            "admin": {
                "rolcreaterole": True, "rolsuper": False, "rolinherit": True,
                "rolcreatedb": False, "rolcanlogin": True, "rolreplication": False,
                "rolbypassrls": False, "signal_usage": True, "signal_member": True, "connlimit": -1,
            },
            "mega2_app": {
                "rolcreaterole": False, "rolsuper": False, "rolinherit": True,
                "rolcreatedb": False, "rolcanlogin": True, "rolreplication": False,
                "rolbypassrls": False, "signal_usage": False, "signal_member": False, "connlimit": 10,
            },
            "other_project_app": {
                "rolcreaterole": False, "rolsuper": False, "rolinherit": True,
                "rolcreatedb": False, "rolcanlogin": True, "rolreplication": False,
                "rolbypassrls": False, "signal_usage": False, "signal_member": False, "connlimit": 10,
            },
            "owner_b": {
                "rolcreaterole": False, "rolsuper": False, "rolinherit": True,
                "rolcreatedb": False, "rolcanlogin": True, "rolreplication": False,
                "rolbypassrls": False, "signal_usage": False, "signal_member": False, "connlimit": -1,
            },
        }
        self.memberships = [
            {"role": "mega2_app", "member": "admin", "admin_option": True, "inherit_option": False}
        ]
        self.databases = {
            "project": self._database("admin", include_admin_grant=True),
            "postgres": self._database("admin", include_admin_grant=True),
            "unrelated": self._database("owner_b", include_admin_grant=False),
        }
        self.sessions = []
        self.dependencies = []

    @staticmethod
    def _database(owner, include_admin_grant):
        acl = []
        if include_admin_grant:
            acl.append({"grantee": "admin", "privilege_type": "CONNECT", "is_grantable": True})
        return {
            "owner": owner,
            "acl": acl,
            "acl_preimage": [owner + "=CTc/" + owner],
            "settings": [],
            "gucs": [],
            "connlimit": -1,
            "default_acl": [],
            "objects": [{"schema_name": "public", "table_name": None, "kind": None,
                         "schema_acl": [owner + "=U/" + owner], "table_acl": None}],
        }

    def add_database(self, name, owner="owner_b", admin_grant=False):
        self.databases[name] = self._database(owner, admin_grant)

    def _grant_usage(self, edge):
        """Mirror pg_has_role(member, role, 'USAGE') for the pinned server version."""
        if self.server_version_num >= 160000:
            return edge.get("inherit_option") is True
        return self.roles.get(edge["member"], {}).get("rolinherit") is True

    def _outside_memberships(self, managed_roles):
        rows = []
        managed = set(managed_roles)
        covered = set()
        for edge in self.memberships:
            parent = edge["role"]
            member = edge["member"]
            usage = self._grant_usage(edge)
            if (
                member == self.current_user
                and parent in managed
                and edge["admin_option"] is True
                and not usage
            ):
                covered.add(parent)
            if parent in managed and member not in managed:
                allowed_admin = (
                    member == self.current_user
                    and edge["admin_option"] is True
                    and not usage
                )
                if not allowed_admin:
                    rows.append({"role": parent, "member": member, "kind": "membership"})
            if member in managed and parent not in managed:
                rows.append({"role": member, "member": parent, "kind": "reverse_membership"})
        for role in managed:
            if role not in covered:
                rows.append({"role": role, "member": self.current_user, "kind": "admin_coverage"})
        if self.current_user in managed:
            rows.append({"role": self.current_user, "member": self.current_user, "kind": "control_overlap"})
        return rows

    def _session_has_managed_role(self, user, managed_roles):
        if user in managed_roles:
            return True
        # PostgreSQL pg_has_role(..., 'USAGE') is true for every superuser.
        if self.roles.get(user, {}).get("rolsuper") is True:
            return True
        seen = set()
        pending = [user]
        while pending:
            member = pending.pop()
            if member in seen:
                continue
            seen.add(member)
            for edge in self.memberships:
                # Only an effective USAGE grant lets a session act as the role;
                # a NOINHERIT/ADMIN OPTION membership alone does not.
                if edge["member"] == member and self._grant_usage(edge):
                    if edge["role"] in managed_roles:
                        return True
                    pending.append(edge["role"])
        return False

    def query(self, sql, params=()):
        self.queries.append((sql, tuple(params)))
        return self._answer(self.connected_database, sql, params)

    def read(self, database, sql, params=()):
        self.reads.append((database, sql, tuple(params)))
        return self._answer(database, sql, params)

    def _answer(self, connected_db, sql, params):
        query = normalized(sql)
        if query == normalized(SQL_IDENTITY):
            return [{"role": self.current_user, "datname": connected_db}]
        if query == normalized(SQL_CREATEROLE):
            return [{"ok": self.roles[self.current_user]["rolcreaterole"]}]
        if query == normalized(SQL_SIGNAL):
            role = self.roles[self.current_user]
            if self.server_version_num >= 160000:
                ok = role.get("signal_usage", False)
            else:
                ok = role.get("signal_member", False)
            return [{"ok": ok}]
        if query == normalized(SQL_REVOKE):
            managed_dbs = params[0]
            rows = []
            for db in managed_dbs:
                record = self.databases.get(db)
                if record is None:
                    continue
                rows.append({"datname": db, "ok": record["owner"] == self.current_user})
            return rows
        if query == normalized(SQL_SHARED):
            managed_roles, managed_dbs = params
            rows = self._outside_memberships(managed_roles)
            for db, record in self.databases.items():
                if db in managed_dbs:
                    continue
                for item in record["acl"]:
                    if item["grantee"] in managed_roles:
                        rows.append({"role": item["grantee"], "member": db, "kind": "database_acl"})
                if record["owner"] in managed_roles:
                    rows.append({"role": record["owner"], "member": db, "kind": "database_owner"})
            for edge in self.dependencies:
                if edge["db"] not in managed_dbs and edge["role"] in managed_roles:
                    rows.append({"role": edge["role"], "member": edge["db"], "kind": "pg_shdepend"})
            return rows
        if query == normalized(SQL_SESSIONS):
            managed_roles, managed_dbs, _managed_again = params
            rows = []
            for row in self.sessions:
                if row["db"] in managed_dbs:
                    continue
                if not self._session_has_managed_role(row["user"], managed_roles):
                    continue
                role = self.roles.get(row["user"], {})
                if role.get("rolsuper") is True and row["user"] not in managed_roles:
                    continue
                rows.append({"usename": row["user"], "datname": row["db"]})
            return rows
        if query == normalized(SQL_TARGET_CONNECT):
            rows = []
            for db in params[0]:
                record = self.databases.get(db)
                if record is None:
                    continue
                grants = [dict(item) for item in record["acl"]]
                if record.get("acl_preimage") is None:
                    names = {item["grantee"] for item in grants}
                    if "PUBLIC" not in names:
                        grants.append({"grantee": "PUBLIC", "privilege_type": "CONNECT"})
                    if record["owner"] not in names:
                        grants.append({"grantee": record["owner"], "privilege_type": "CONNECT"})
                if not grants:
                    rows.append({"datname": db, "owner": record["owner"], "grantee": None, "privilege": None})
                    continue
                for item in grants:
                    rows.append({
                        "datname": db,
                        "owner": record["owner"],
                        "grantee": item["grantee"],
                        "privilege": item["privilege_type"],
                    })
            return rows
        if query == normalized(SQL_ROLE_PRIVS):
            roles = set(params[0]) | {self.current_user}
            rows = []
            for role in sorted(roles):
                if role not in self.roles:
                    continue
                record = self.roles[role]
                rows.append({
                    "role": role,
                    "rolsuper": record["rolsuper"],
                    "rolinherit": record["rolinherit"],
                    "rolcreaterole": record["rolcreaterole"],
                    "rolcreatedb": record.get("rolcreatedb", False),
                    "rolcanlogin": record.get("rolcanlogin", True),
                    "rolreplication": record.get("rolreplication", False),
                    "rolbypassrls": record.get("rolbypassrls", False),
                    "rolconnlimit": record["connlimit"],
                })
            return rows
        if query == normalized(SQL_DB_GUCS):
            return [
                {"datname": db, "gucs": copy.deepcopy(self.databases[db].get("gucs", []))}
                for db in params[0] if db in self.databases
            ]
        if query == normalized(SQL_DB_CONNLIMIT):
            return [
                {"datname": db, "connlimit": self.databases[db].get("connlimit", -1)}
                for db in params[0] if db in self.databases
            ]
        if query == normalized(SQL_DEFAULT_ACL):
            roles = set(params[0]) | {self.current_user}
            rows = []
            for record in self.databases.values():
                for item in record.get("default_acl", []):
                    if item.get("role") in roles:
                        rows.append(copy.deepcopy(item))
            return rows
        if query == normalized(SQL_MEMBERSHIPS):
            managed = set(params[0]) | set(params[1])
            rows = []
            for edge in self.memberships:
                if edge["role"] in managed or edge["member"] in managed:
                    inherit = edge.get("inherit_option")
                    if self.server_version_num < 160000:
                        inherit = self.roles.get(edge["member"], {}).get("rolinherit")
                    rows.append({
                        "role": edge["role"],
                        "member": edge["member"],
                        "admin_option": edge["admin_option"],
                        "inherit_option": inherit,
                    })
            return rows
        if query == normalized(SQL_DB_PREIMAGE):
            rows = []
            for db in params[0]:
                if db not in self.databases:
                    continue
                record = self.databases[db]
                rows.append({"datname": db, "acl": copy.deepcopy(record["acl_preimage"]),
                             "settings": copy.deepcopy(record["settings"])})
            return rows
        if query == normalized(SQL_ROLE_PREIMAGE):
            roles = set(params[0]) | {self.current_user}
            return [{"role": role, "connlimit": self.roles[role]["connlimit"]}
                    for role in sorted(roles) if role in self.roles]
        if query == normalized(SQL_OBJECT_PREIMAGE):
            if connected_db not in self.databases:
                return []
            return [dict(row, datname=connected_db) for row in copy.deepcopy(self.databases[connected_db]["objects"])]
        raise AssertionError("unrecognized or corrupted catalog SQL: " + sql)

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        raise AssertionError("read-only preflight attempted SQL execution")


def successful_pg():
    pg = FakePg()
    # A valid non-inheriting admin membership with ADMIN OPTION must not be
    # mistaken for cross-project sharing.
    assert pg.memberships[0]["admin_option"] is True
    # The administrator's own maintenance session is legitimate, and must not
    # be read as a managed role session on an unrelated database.
    pg.sessions.append({"user": "admin", "db": "postgres"})
    return pg


class BackupAuthorityAndPreflightTests(unittest.TestCase):
    def test_dl19_blocked_state_makes_zero_docker_and_pg_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp, challenge_state="cutover-frozen")
            docker = FakeDocker(tmp)
            pg = successful_pg()
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(manifest, pg, ["project"], ["mega2_app"], "postgres",
                                       authority_root=tmp, docker=docker)
            self.assertEqual(caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(docker.calls, [])
            self.assertEqual(pg.queries, [])
            self.assertEqual(pg.executed, [])

    def test_dl19_authority_is_indexed_by_backup_operation(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            report = br.canonical_preflight(manifest, successful_pg(), ["project"], ["mega2_app"],
                                            "postgres", authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(report["authority"]["op"], "backup")
            self.assertEqual(mf.OP_MATRIX["backup"], {"states": mf.WRITE_AUTHORITY_STATES, "grant": "none"})
            self.assertTrue(report["authority"]["read_only"])

    def test_dl19_invalid_manifest_state_is_wrapped_as_backup_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp, challenge_state="invalid-state")
            with self.assertRaises(br.BackupError) as caught:
                br.preflight_gate(manifest, authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(caught.exception.code, "MANIFEST_CORRUPT")

    def test_dl19_preflight_requires_createrole(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = successful_pg()
            pg.roles["admin"]["rolcreaterole"] = False
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(write_manifest(tmp), pg, ["project"], ["mega2_app"], "postgres",
                                       authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_NO_CREATEROLE")
            self.assertEqual(pg.executed, [])

    def test_dl19_preflight_requires_signal_backend(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = successful_pg()
            pg.roles["admin"]["signal_usage"] = False
            pg.roles["admin"]["signal_member"] = False
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(write_manifest(tmp), pg, ["project"], ["mega2_app"], "postgres",
                                       authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_NO_SIGNAL_BACKEND")

    def test_dl19_revoke_authority_is_checked_per_target_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = successful_pg()
            pg.add_database("other", owner="owner_b", admin_grant=False)
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(write_manifest(tmp), pg, ["project", "other"], ["mega2_app"],
                                       "postgres", authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_REVOKE_CONNECT_UNAVAILABLE")
            # A grantable CONNECT ACL does not confer REVOKE. Only ownership does.
            pg.databases["other"]["acl"].append(
                {"grantee": "admin", "privilege_type": "CONNECT", "is_grantable": True}
            )
            refused = br.external_pg_preflight(pg, ["project", "other"], ["mega2_app"], "postgres")
            self.assertFalse(refused["ok"])
            revoke = next(check for check in refused["checks"] if check["name"] == "revoke_connect")
            self.assertEqual(revoke["code"], "EXTERNAL_PG_REVOKE_CONNECT_UNAVAILABLE")
            pg.databases["other"]["owner"] = "admin"
            report = br.external_pg_preflight(pg, ["project", "other"], ["mega2_app"], "postgres")
            self.assertTrue(report["ok"])

    def test_dl19_non_shared_roles_reject_outside_membership(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = successful_pg()
            pg.memberships.append({"role": "mega2_app", "member": "other_project_app",
                                   "admin_option": False, "inherit_option": True})
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(write_manifest(tmp), pg, ["project"], ["mega2_app"], "postgres",
                                       authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_SHARED_ROLE")

    def test_dl19_non_shared_roles_reject_reverse_inherited_membership(self):
        pg = successful_pg()
        pg.memberships.append({"role": "other_project_app", "member": "mega2_app",
                               "admin_option": False, "inherit_option": True})
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        shared = next(check for check in report["checks"] if check["name"] == "non_shared_roles")
        self.assertFalse(shared["ok"])
        self.assertEqual(shared["rows"][0]["kind"], "reverse_membership")

    def test_dl19_non_shared_roles_detect_dormant_database_acl(self):
        pg = successful_pg()
        pg.databases["unrelated"]["acl"].append(
            {"grantee": "mega2_app", "privilege_type": "CONNECT", "is_grantable": False}
        )
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        shared = next(check for check in report["checks"] if check["name"] == "non_shared_roles")
        self.assertFalse(shared["ok"])
        self.assertEqual(shared["rows"], [{"role": "mega2_app", "member": "unrelated", "kind": "database_acl"}])

    def test_dl19_non_shared_roles_detect_dormant_pg_shdepend(self):
        pg = successful_pg()
        pg.dependencies.append({"role": "mega2_app", "db": "unrelated"})
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        shared = next(check for check in report["checks"] if check["name"] == "non_shared_roles")
        self.assertFalse(shared["ok"])
        self.assertEqual(shared["rows"], [{"role": "mega2_app", "member": "unrelated", "kind": "pg_shdepend"}])

    def test_dl19_role_sessions_on_unrelated_database_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            pg = successful_pg()
            pg.sessions.append({"user": "mega2_app", "db": "unrelated"})
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(write_manifest(tmp), pg, ["project"], ["mega2_app"], "postgres",
                                       authority_root=tmp, docker=FakeDocker(tmp))
            self.assertEqual(caught.exception.code, "EXTERNAL_PG_ROLE_SESSION_OUTSIDE")
            session_check = next(check for check in pg.queries if normalized(check[0]) == normalized(SQL_SESSIONS))
            self.assertEqual(session_check[1], (["mega2_app"], ["project"], ["mega2_app"]))

    def test_dl19_empty_managed_scopes_and_maintenance_overlap_are_refused(self):
        pg = successful_pg()
        cases = (
            ([], ["mega2_app"], "postgres", "EXTERNAL_PG_DBS_EMPTY"),
            (["project"], [], "postgres", "EXTERNAL_PG_ROLES_EMPTY"),
            (["project", "project"], ["mega2_app"], "postgres", "EXTERNAL_PG_DBS_EMPTY"),
            (["postgres"], ["mega2_app"], "postgres", "EXTERNAL_PG_MAINTENANCE_SCOPE"),
        )
        for databases, roles, maintenance, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(br.BackupError) as caught:
                    br.external_pg_preflight(pg, databases, roles, maintenance)
                self.assertEqual(caught.exception.code, code)
        self.assertEqual(pg.queries, [])
        self.assertEqual(pg.executed, [])

    def test_dl19_fake_pg_rejects_corrupted_sql_and_pins_catalog_contract(self):
        self.assertEqual(br.REVOKE_CONNECT_SQL, SQL_REVOKE)
        self.assertEqual(br.SHARED_ROLE_SQL, SQL_SHARED)
        self.assertEqual(br.ROLE_SESSION_SQL, SQL_SESSIONS)
        self.assertEqual(br.TARGET_CONNECT_SQL, SQL_TARGET_CONNECT)
        self.assertEqual(br.ROLE_PRIVS_SQL, SQL_ROLE_PRIVS)
        self.assertEqual(br.DB_GUC_SQL, SQL_DB_GUCS)
        self.assertEqual(br.DB_CONNLIMIT_SQL, SQL_DB_CONNLIMIT)
        self.assertEqual(br.DEFAULT_ACL_SQL, SQL_DEFAULT_ACL)
        self.assertEqual(br.MEMBERSHIP_SQL, SQL_MEMBERSHIPS)
        self.assertEqual(br.DB_PREIMAGE_SQL, SQL_DB_PREIMAGE)
        self.assertEqual(br.SCHEMA_TABLE_ACL_SQL, SQL_OBJECT_PREIMAGE)
        self.assertIn("database_owner", br.SHARED_ROLE_SQL)
        self.assertIn("d.datdba", br.SHARED_ROLE_SQL)
        self.assertEqual(br.EXTERNAL_PG_CHECKS[1][1], SQL_SIGNAL)
        self.assertIn("pg_has_role(m2.oid, r.oid, 'USAGE')", br.SHARED_ROLE_SQL)
        self.assertNotIn("m2.rolinherit", br.SHARED_ROLE_SQL)
        self.assertNotIn("is_grantable", br.REVOKE_CONNECT_SQL)
        self.assertNotIn("m.rolname AS member", br.SHARED_ROLE_SQL)
        self.assertIn("m2.rolname AS member", br.SHARED_ROLE_SQL)
        self.assertIn("d.datdba", br.REVOKE_CONNECT_SQL)
        self.assertNotIn("pg_database_owner", br.REVOKE_CONNECT_SQL)
        with self.assertRaises(br.BackupError) as caught:
            br._query(successful_pg(), "SELECT rolsuper FROM pg_database WHERE datname = ANY(%s)", (["project"],))
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_CATALOG_UNREADABLE")

    def test_dl19_success_captures_full_preimage_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            docker = FakeDocker(tmp)
            pg = successful_pg()
            report = br.canonical_preflight(write_manifest(tmp), pg, ["project"], ["mega2_app"],
                                            "postgres", authority_root=tmp, docker=docker)
            lock = report["external_pg_lock_state"]
            self.assertTrue(report["ok"])
            self.assertFalse(report["committed"])
            self.assertEqual(lock["topology"], "external")
            self.assertEqual(lock["lock_phase"], "unmodified")
            self.assertEqual(lock["apply_order"], ["project"])
            for field in br.EXTERNAL_PG_PREIMAGE_FIELDS:
                self.assertIn(field, lock)
                self.assertIsNotNone(lock[field])
            self.assertEqual(lock["managed_roles"], ["mega2_app"])
            self.assertEqual(lock["control_role"], "admin")
            self.assertEqual(set(lock["orig_role_connlimits"]), {"admin", "mega2_app"})
            self.assertEqual(lock["orig_datacl"], lock["orig_managed_db_acl"])
            self.assertEqual(lock["orig_db_settings"], lock["orig_managed_db_settings"])
            self.assertEqual(lock["orig_role_connlimits"]["mega2_app"], 10)
            self.assertEqual(pg.executed, [])
            self.assertTrue(pg.queries)
            for sql, _params in pg.queries:
                self.assertTrue(sql.lstrip().upper().startswith(("SELECT", "WITH")), sql)
            self.assertTrue(docker.calls)
            self.assertTrue(all(call[0] in ("images", "inspect", "ps") or call[:2] in (("volume", "inspect"), ("volume", "ls"), ("image", "ls")) for call in docker.calls))
            self.assertFalse((Path(tmp) / br.FENCE_STATE_NAME).exists())

    def test_dl19_internal_pg_is_explicit_and_needs_no_external_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = br.canonical_preflight(write_manifest(tmp), None, [], [], None,
                                            authority_root=tmp, docker=FakeDocker(tmp), external_pg=False)
            self.assertEqual(report["external_pg_lock_state"]["topology"], "internal")
            self.assertEqual(report["external_pg_lock_state"]["apply_order"], [])
            self.assertFalse(report["committed"])

    def test_dl19_external_preimage_missing_or_wrong_database_is_refused(self):
        pg = successful_pg()
        del pg.databases["project"]
        with self.assertRaises(br.BackupError) as caught:
            br.capture_external_pg_preimage(pg, ["project"], ["mega2_app"])
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")
        pg = successful_pg()
        pg.databases["project"]["acl_preimage"] = []
        with self.assertRaises(br.BackupError) as caught_empty:
            br.capture_external_pg_preimage(pg, ["project"], ["mega2_app"])
        self.assertEqual(caught_empty.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")


class BackupFenceStateTests(unittest.TestCase):
    def test_dl19_snapshot_is_literal_canonical_schema_with_absent_service(self):
        self.assertEqual(br.SERVICE_SNAPSHOT_FIELDS, CANONICAL_FIELDS)
        self.assertEqual(mf.SNAPSHOT_FIELDS, CANONICAL_FIELDS)
        document = prepared_document()
        self.assertEqual(len(document["services"]), 3)
        for service, snapshot in document["services"].items():
            self.assertEqual(set(snapshot), set(CANONICAL_FIELDS), service)
            self.assertEqual(len(snapshot), 11)
            self.assertEqual(mf.snapshot_baseline(snapshot)["service"], service)
        live = document["services"]["mega2"]
        self.assertEqual(live["max_retry_count"], 3)
        self.assertEqual(live["restart_policy"], "unless-stopped")
        self.assertTrue(live["existed"])
        absent = document["services"]["megaui-next"]
        self.assertFalse(absent["existed"])
        self.assertFalse(absent["was_running"])
        self.assertEqual(absent["rollback_tag"], "")
        self.assertEqual(document["absent_services"], ["megaui-next"])

    def test_dl19_direct_snapshot_feeds_crash_reentry_reader(self):
        raw = container_doc("mega2")
        del raw["rollback_tag"]
        del raw["rendered_compose_sha256"]
        missing_digests = copy.deepcopy(raw)
        del missing_digests["RepoDigests"]
        with self.assertRaises(br.BackupError) as caught_digests:
            br.service_snapshot(missing_digests)
        self.assertEqual(caught_digests.exception.code, "SERVICE_SNAPSHOT_INCOMPLETE")
        snapshot = br.service_snapshot(raw)
        baseline = mf.snapshot_baseline(snapshot)
        self.assertEqual(baseline["max_retry_count"], 3)
        self.assertEqual(baseline["restart_policy"], "unless-stopped")
        self.assertTrue(baseline["was_running"])

    def test_dl19_stub_container_and_missing_retry_count_are_rejected(self):
        for raw in ({"Name": "/mega2"}, {"Name": "/mega2", "Id": "cid", "State": {}, "Config": {}, "HostConfig": {}}):
            with self.subTest(raw=raw):
                with self.assertRaises(br.BackupError) as caught:
                    br.service_snapshot(raw)
                self.assertEqual(caught.exception.code, "SERVICE_SNAPSHOT_INCOMPLETE")
        raw = container_doc("mega2")
        del raw["HostConfig"]["RestartPolicy"]["MaximumRetryCount"]
        with self.assertRaises(br.BackupError):
            br.service_snapshot(raw)

    def test_dl19_complete_prepared_transaction_is_validated_before_persistence(self):
        document = prepared_document()
        self.assertEqual(document["phase"], "prepared")
        self.assertEqual(document["rollback_compose"], "rollback-compose-tx-1.yml")
        for field in ("phase", "tx_id", "rollback_compose"):
            broken = copy.deepcopy(document)
            del broken[field]
            with self.subTest(field=field), self.assertRaises(br.BackupError):
                br.validate_fence_state(broken)
        raw = container_doc("mega2")
        del raw["rollback_tag"]
        with self.assertRaises(br.BackupError) as caught:
            br.fence_state_document("tx-no-tag", [raw], external_lock_state())
        self.assertEqual(caught.exception.code, "SERVICE_SNAPSHOT_INCOMPLETE")

    def test_dl19_validate_fence_requires_eleven_fields_and_lock_state(self):
        document = prepared_document()
        missing_field = copy.deepcopy(document)
        del missing_field["services"]["mega2"]["max_retry_count"]
        with self.assertRaises(br.BackupError) as caught_field:
            br.validate_fence_state(missing_field)
        self.assertEqual(caught_field.exception.code, "SERVICE_SNAPSHOT_INCOMPLETE")
        self.assertIn("canonical 11 fields", caught_field.exception.message)
        missing_lock = copy.deepcopy(document)
        del missing_lock["external_pg_lock_state"]
        with self.assertRaises(br.BackupError) as caught_lock:
            br.validate_fence_state(missing_lock)
        self.assertEqual(caught_lock.exception.code, "FENCE_STATE_LOCK_MISSING")
        for field in ("apply_order",) + br.EXTERNAL_PG_PREIMAGE_FIELDS:
            broken = copy.deepcopy(document)
            broken["external_pg_lock_state"][field] = None
            with self.subTest(field=field), self.assertRaises(br.BackupError) as caught_preimage:
                br.validate_fence_state(broken)
            expected = "FENCE_STATE_LOCK_INVALID" if field == "apply_order" else "FENCE_STATE_LOCK_MISSING"
            self.assertEqual(caught_preimage.exception.code, expected)
        missing_role = copy.deepcopy(document)
        del missing_role["external_pg_lock_state"]["orig_role_connlimits"]["mega2_app"]
        with self.assertRaises(br.BackupError) as caught_role:
            br.validate_fence_state(missing_role)
        self.assertEqual(caught_role.exception.code, "FENCE_STATE_LOCK_MISSING")

    def test_dl19_external_lock_state_rejects_empty_required_maps(self):
        for field in br.EXTERNAL_PG_PREIMAGE_FIELDS:
            if field == "orig_role_memberships":
                continue
            document = prepared_document()
            document["external_pg_lock_state"][field] = {}
            with self.subTest(field=field), self.assertRaises(br.BackupError) as caught:
                br.validate_fence_state(document)
            self.assertEqual(caught.exception.code, "FENCE_STATE_LOCK_MISSING")

    def test_dl19_fence_round_trip_uses_0600_inside_0700(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = br.write_fence_state(tmp, prepared_document())
            stored = br.read_fence_state(tmp)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(Path(tmp)).st_mode), 0o700)
            self.assertEqual(stored["external_pg_lock_state"]["orig_managed_db_acl"]["project"],
                             ["admin=CTc/admin", "mega2_app=C/admin"])
            self.assertEqual(stored["services"]["mega2"]["image_id"], "sha256:aaa")
            self.assertEqual(stored["op"], "backup")

    def test_dl19_staging_never_truncates_hardlinked_sentinel_and_rejects_0644(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentinel = root / "unrelated-sentinel"
            sentinel.write_text("do-not-destroy\n", encoding="utf-8")
            legacy_tmp = root / "backup-fence-state.json.tmp"
            os.link(str(sentinel), str(legacy_tmp))
            path = br.write_fence_state(root, prepared_document())
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "do-not-destroy\n")
            self.assertEqual(legacy_tmp.read_text(encoding="utf-8"), "do-not-destroy\n")
            self.assertNotEqual(os.stat(path).st_ino, os.stat(sentinel).st_ino)
            other = root / "other"
            other.mkdir()
            with self.assertRaises(br.BackupError) as caught:
                br.write_fence_state(other, prepared_document(), mode=0o644)
            self.assertEqual(caught.exception.code, "UNSAFE_FILE_MODE")
            self.assertFalse((other / br.FENCE_STATE_NAME).exists())

    def test_dl19_parent_sync_failure_leaves_reconcilable_pending_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            calls = []

            def fail_once(_parent):
                calls.append("sync")
                if len(calls) == 1:
                    raise OSError("injected parent sync failure")

            with self.assertRaises(br.BackupError) as caught:
                br.write_fence_state(tmp, prepared_document(), fsync_parent=fail_once)
            self.assertEqual(caught.exception.code, "FENCE_STATE_SYNC_PENDING")
            self.assertTrue(br.fence_sync_pending(tmp))
            self.assertTrue(br.fence_state_path(tmp).is_file())
            self.assertEqual(br.mode_of(br.fence_state_path(tmp)), 0o600)
            with self.assertRaises(br.BackupError) as pending_read:
                br.read_fence_state(tmp)
            self.assertEqual(pending_read.exception.code, "FENCE_STATE_SYNC_PENDING")
            with self.assertRaises(br.BackupError):
                br.write_fence_state(tmp, prepared_document())
            self.assertTrue(br.complete_pending_fence_sync(tmp))
            self.assertFalse(br.fence_sync_pending(tmp))
            self.assertFalse(br.complete_pending_fence_sync(tmp))
            self.assertEqual(br.read_fence_state(tmp)["tx_id"], "tx-1")


class BackupCliGateTests(unittest.TestCase):
    def invoke(self, args):
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = app.cli_main(args, stage=18, unlocked=(), environ={}, stdout=stdout, stderr=stderr)
        return rc, stdout.getvalue(), json.loads(stderr.getvalue())["error"]["code"]

    def test_dl19_closed_backup_gates_preserve_dl42_grammar(self):
        cases = (
            (["backup", "frobnicate"], 2, "UNKNOWN_SUBCOMMAND"),
            (["backup", "--dry-run"], 78, "BACKUP_NOT_YET_ENABLED"),
            (["--non-interactive", "backup", "/nonexistent"], 78, "BACKUP_NOT_YET_ENABLED"),
            (["--non-interactive", "backup", "verify", "/nonexistent"], 78,
             "BACKUP_VERIFY_NOT_YET_ENABLED"),
        )
        for args, expected_rc, expected_code in cases:
            with self.subTest(args=args):
                rc, stdout, code = self.invoke(args)
                self.assertEqual(rc, expected_rc)
                self.assertEqual(stdout, "")
                self.assertEqual(code, expected_code)

    def test_dl19_non_interactive_test_precheck_never_imports_cwd_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "PLANTED_TEST_RUNNER_IMPORTED"
            (root / "test_runner.py").write_text(
                "from pathlib import Path\nPath(%r).write_text('executed')\n" % str(marker),
                encoding="utf-8",
            )
            previous = os.getcwd()
            stderr = io.StringIO()
            try:
                os.chdir(str(root))
                rc = app.precheck_dry_run_parent(
                    ["--non-interactive", "test", "--mode=read-only", "--dry-run"],
                    None,
                    explicit_dry=True,
                    environ={},
                    stderr=stderr,
                )
            finally:
                os.chdir(previous)
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "UNKNOWN_SUBCOMMAND")
            self.assertFalse(marker.exists())

    def test_dl19_duplicate_archive_positional_is_refused(self):
        rc, stdout, code = self.invoke(
            ["--non-interactive", "backup", "/tmp/a.tar.gz", "/tmp/b.tar.gz"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(stdout, "")
        self.assertEqual(code, "UNKNOWN_SUBCOMMAND")
        self.assertNotEqual(code, "BACKUP_NOT_YET_ENABLED")


class BackupR3ContractTests(unittest.TestCase):
    def test_dl19_compose_service_label_not_container_name(self):
        containers = [
            container_doc("mega2", container_name="mega2-mega2-1"),
            container_doc("rustfs", container_name="mega2-rustfs", image_id="sha256:bbb"),
        ]
        document = br.fence_state_document(
            "tx-1", containers, external_lock_state(),
            expected_services=["mega2", "rustfs"], created_at="2026-12-26T00:00:00Z",
        )
        self.assertEqual(set(document["services"]), {"mega2", "rustfs"})
        self.assertTrue(document["services"]["mega2"]["existed"])
        self.assertEqual(document["services"]["mega2"]["cid"], "cid-mega2-mega2-1")
        self.assertTrue(document["services"]["rustfs"]["existed"])
        self.assertEqual(document["absent_services"], [])
        unlabeled = container_doc("mega2")
        del unlabeled["Config"]["Labels"]
        with self.assertRaises(br.BackupError) as caught:
            br.service_snapshot(unlabeled)
        self.assertEqual(caught.exception.code, "SERVICE_SNAPSHOT_INCOMPLETE")
        self.assertIn(br.COMPOSE_SERVICE_LABEL, caught.exception.message)

    def test_dl19_legacy_schema0_and_claim_intent_are_admitted_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "deployment-manifest.json"
            docker = MissingAnchorDocker()
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(
                    missing, None, [], [], None, authority_root=root, external_pg=False
                )
            self.assertEqual(caught.exception.code, "AUTHORITY_CONFLICT")
            with self.assertRaises(br.BackupError) as omitted:
                br.canonical_preflight(
                    missing, None, [], [], None, authority_root=root, external_pg=False, project="mega2"
                )
            self.assertEqual(omitted.exception.code, "DOCKER_DRIVER_REQUIRED")

            def check_uncommitted(expected_state):
                before = {path.name: path.read_bytes() for path in root.iterdir()}
                result = br.canonical_preflight(
                    missing, None, [], [], None, authority_root=root, docker=docker,
                    external_pg=False, project="mega2",
                    environ={"MEGA2_LOCAL_AUTHORITY_DIR": str(root / "local-authority")},
                )
                self.assertEqual(result["authority"]["state"], expected_state)
                self.assertTrue(result["authority"]["allowed"])
                self.assertFalse(result["committed"])
                self.assertEqual({path.name: path.read_bytes() for path in root.iterdir()}, before)

            self.assertEqual(list(root.iterdir()), [])
            check_uncommitted("first_claim")
            compose = root / "deploy-local.compose.yml"
            compose.write_text("name: mega2\nservices: {}\n", encoding="utf-8")
            check_uncommitted("adopt_legacy")
            compose.unlink()
            scope = {
                "authority_schema": 0,
                "project": "mega2",
                "authority_root": str(root),
                "binds": [],
            }
            (root / ".mega2-scope.json").write_text(json.dumps(scope), encoding="utf-8")
            check_uncommitted("adopt_schema0")
            (root / ".mega2-scope.json").unlink()
            intent = {
                "project": "mega2",
                "authority_root": str(root),
                "phase": "claiming",
                "deployment_id": "dep-legacy",
            }
            (root / ".claim-intent.json").write_text(json.dumps(intent), encoding="utf-8")
            check_uncommitted("resume_claim_intent")
            self.assertFalse(missing.exists())

    def test_dl19_signal_usage_is_version_gated_and_admin_coverage_is_required(self):
        pg = successful_pg()
        pg.server_version_num = 180000
        pg.roles["admin"]["signal_usage"] = False
        pg.roles["admin"]["signal_member"] = True
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        signal = next(check for check in report["checks"] if check["name"] == "signal_backend")
        self.assertFalse(signal["ok"])
        pg.server_version_num = 150000
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        signal = next(check for check in report["checks"] if check["name"] == "signal_backend")
        self.assertTrue(signal["ok"])
        pg = successful_pg()
        pg.memberships.clear()
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        shared = next(check for check in report["checks"] if check["name"] == "non_shared_roles")
        self.assertFalse(shared["ok"])
        self.assertEqual(shared["rows"][0]["kind"], "admin_coverage")

    def test_dl19_per_grant_inheritance_not_role_default(self):
        pg = successful_pg()
        pg.server_version_num = 180000
        pg.roles["admin"]["rolinherit"] = True
        pg.memberships = [{
            "role": "mega2_app", "member": "admin", "admin_option": True, "inherit_option": False,
        }]
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertTrue(report["ok"])
        pg.roles["admin"]["rolinherit"] = False
        pg.memberships = [{
            "role": "mega2_app", "member": "admin", "admin_option": True, "inherit_option": True,
        }]
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        shared = next(check for check in report["checks"] if check["name"] == "non_shared_roles")
        self.assertFalse(shared["ok"])
        self.assertTrue(any(row["kind"] in ("membership", "admin_coverage") for row in shared["rows"]))
        pg.server_version_num = 150000
        pg.roles["admin"]["rolinherit"] = False
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertTrue(report["ok"])

    def test_dl19_preimage_keeps_null_acl_and_setting_scope_per_database(self):
        pg = successful_pg()
        pg.databases["project"]["acl_preimage"] = None
        pg.databases["project"]["settings"] = [
            {"role": "mega2_app", "settings": ["work_mem=4MB"], "setdatabase": 0},
            {"role": "mega2_app", "settings": ["work_mem=8MB"], "setdatabase": 16384},
        ]
        pg.add_database("second", owner="admin", admin_grant=True)
        state = br.capture_external_pg_preimage(pg, ["project", "second"], ["mega2_app"])
        self.assertIsNone(state["orig_managed_db_acl"]["project"])
        scopes = [row["setdatabase"] for row in state["orig_managed_db_settings"]["project"]]
        self.assertEqual(scopes, [0, 16384])
        self.assertEqual({row[0] for row in pg.reads if "pg_namespace" in row[1]}, {"project", "second"})
        self.assertTrue(all(item[0] != "postgres" or "pg_namespace" not in item[1] for item in pg.reads))
        stuck = successful_pg()

        def wrong_db(database, sql, params=()):
            return stuck._answer("postgres", sql, params)

        stuck.read = wrong_db
        with self.assertRaises(br.BackupError) as caught:
            br.capture_external_pg_preimage(stuck, ["project"], ["mega2_app"])
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")

    def test_dl19_malformed_preimage_rows_and_filename_tx_id_are_refused(self):
        pg = successful_pg()
        pg.databases["project"]["objects"] = [{}]
        with self.assertRaises(br.BackupError) as caught:
            br.capture_external_pg_preimage(pg, ["project"], ["mega2_app"])
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")
        document = prepared_document()
        document["external_pg_lock_state"]["orig_schema_table_acl"]["project"] = [None]
        with self.assertRaises(br.BackupError) as caught_none:
            br.validate_fence_state(document)
        self.assertEqual(caught_none.exception.code, "FENCE_STATE_LOCK_MISSING")
        pg = successful_pg()
        del pg.roles["mega2_app"]
        with self.assertRaises(br.BackupError) as caught_role:
            br.capture_external_pg_preimage(pg, ["project"], ["mega2_app"])
        self.assertEqual(caught_role.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")
        pg = successful_pg()
        del pg.roles["admin"]
        with self.assertRaises(br.BackupError) as caught_admin:
            br.capture_external_pg_preimage(pg, ["project"], ["mega2_app"])
        self.assertEqual(caught_admin.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")
        document = prepared_document()
        document["external_pg_lock_state"]["lock_phase"] = "revoked"
        with self.assertRaises(br.BackupError) as caught_phase:
            br.validate_fence_state(document)
        self.assertEqual(caught_phase.exception.code, "FENCE_STATE_LOCK_INVALID")
        document = prepared_document()
        document["external_pg_lock_state"]["orig_managed_db_acl"]["extra"] = ["admin=CTc/admin"]
        with self.assertRaises(br.BackupError) as caught_order:
            br.validate_fence_state(document)
        self.assertEqual(caught_order.exception.code, "FENCE_STATE_LOCK_MISSING")
        with self.assertRaises(br.BackupError) as caught_tx:
            br.fence_state_document("../../x/y", [container_doc("mega2")], external_lock_state())
        self.assertEqual(caught_tx.exception.code, "FENCE_STATE_TX_INVALID")

    def test_dl19_pre_replace_marker_failure_is_retryable(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.fsync
            calls = {"n": 0}

            def boom(fd):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("marker sync failed")
                return real(fd)

            os.fsync = boom
            try:
                with self.assertRaises(OSError):
                    br.write_fence_state(tmp, prepared_document())
            finally:
                os.fsync = real
            self.assertFalse(br.fence_sync_pending(tmp))
            self.assertFalse(br.fence_state_path(tmp).exists())
            self.assertFalse(br.complete_pending_fence_sync(tmp))
            path = br.write_fence_state(tmp, prepared_document())
            self.assertTrue(path.is_file())
            self.assertEqual(br.read_fence_state(tmp)["tx_id"], "tx-1")

    def test_dl19_orphan_marker_without_a_fence_is_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            os.chmod(root, 0o700)
            marker = br.fence_sync_marker(br.fence_state_path(root))
            marker.write_bytes(b"pending\n")
            os.chmod(marker, 0o600)
            self.assertFalse(br.complete_pending_fence_sync(root))
            self.assertFalse(marker.exists())
            self.assertFalse(br.fence_state_path(root).exists())

    def test_dl19_fence_write_fsyncs_and_refuses_a_symlink_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real"
            real_dir.mkdir()
            os.chmod(real_dir, 0o700)
            linked = root / "linked"
            os.symlink(real_dir, linked)
            with self.assertRaises(br.BackupError) as caught:
                br.write_fence_state(linked, prepared_document())
            self.assertEqual(caught.exception.code, "UNSAFE_PATH")
            self.assertFalse((real_dir / br.FENCE_STATE_NAME).exists())
            syncs = {"file": 0, "parent": 0}
            real = os.fsync

            def count(fd):
                syncs["file"] += 1
                return real(fd)

            def parent(_path):
                syncs["parent"] += 1

            os.fsync = count
            try:
                br.write_fence_state(real_dir, prepared_document(), fsync_parent=parent)
            finally:
                os.fsync = real
            self.assertGreaterEqual(syncs["file"], 2)
            self.assertGreaterEqual(syncs["parent"], 1)

    def test_dl19_script_mode_loads_the_manifest_sibling(self):
        path = Path(br.__file__).resolve()
        script = (
            "import importlib.util, sys\n"
            "path = %r\n"
            "spec = importlib.util.spec_from_file_location('dl19_script', path)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules['dl19_script'] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "mod.__package__ = None\n"
            "mod._manifest_module()\n"
            "print('OK')\n"
        ) % str(path)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-I", "-B", "-c", script],
            check=False, capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK", proc.stdout)


    def test_dl19_missing_acl_columns_are_not_null_evidence(self):
        pg = successful_pg()
        pg.databases["project"]["objects"] = [{"schema_name": "public", "table_name": "orders", "kind": "r"}]
        with self.assertRaises(br.BackupError) as caught:
            br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_PREIMAGE_INCOMPLETE")
        # An explicit SQL NULL is valid evidence and must keep passing.
        pg2 = successful_pg()
        pg2.databases["project"]["objects"] = [
            {"schema_name": "public", "table_name": "orders", "schema_acl": None, "table_acl": None}
        ]
        report = br.external_pg_preflight(pg2, ["project"], ["mega2_app"], "postgres")
        self.assertTrue(report["ok"])
        self.assertIsNone(report["external_pg_lock_state"]["orig_schema_table_acl"]["project"][0]["table_acl"])

    def test_dl19_maintenance_identity_must_match_the_connection(self):
        pg = successful_pg()
        pg.connected_database = "project"
        with self.assertRaises(br.BackupError) as caught:
            br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertEqual(caught.exception.code, "EXTERNAL_PG_MAINTENANCE_SCOPE")

    def test_dl19_closing_sample_detects_a_new_unrelated_session(self):
        pg = successful_pg()
        original = pg.read

        def read(db, sql, params=()):
            if not any(row["db"] == "unrelated" for row in pg.sessions):
                pg.sessions.append({"user": "mega2_app", "db": "unrelated"})
            return original(db, sql, params)

        pg.read = read
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        self.assertFalse(report["ok"])
        self.assertNotIn("external_pg_lock_state", report)
        self.assertIn(
            "EXTERNAL_PG_ROLE_SESSION_OUTSIDE", {check["code"] for check in report["checks"] if not check["ok"]}
        )
        # The same session present at entry is rejected by the first sample too.
        pg2 = successful_pg()
        pg2.sessions.append({"user": "mega2_app", "db": "unrelated"})
        report2 = br.external_pg_preflight(pg2, ["project"], ["mega2_app"], "postgres")
        self.assertFalse(report2["ok"])

    def test_dl19_absent_service_cannot_claim_running_or_live_identity(self):
        document = prepared_document()
        document["services"]["megaui-next"].update(was_running=True, cid="cid-old")
        with self.assertRaises(br.BackupError):
            br.validate_fence_state(document)
        document2 = prepared_document()
        document2["services"]["megaui-next"].update(restart_policy="unless-stopped")
        with self.assertRaises(br.BackupError):
            br.validate_fence_state(document2)
        clean = prepared_document()
        self.assertFalse(clean["services"]["megaui-next"]["was_running"])
        self.assertIs(br.validate_fence_state(clean), clean)

    def test_dl19_wider_authority_root_mode_is_refused_not_narrowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wide"
            root.mkdir()
            os.chmod(root, 0o755)
            with self.assertRaises(br.BackupError) as caught:
                br.write_fence_state(root, prepared_document())
            self.assertEqual(caught.exception.code, "FENCE_STATE_UNSAFE_DIR")
            self.assertEqual(stat.S_IMODE(root.stat().st_mode), 0o755)
            self.assertFalse((root / br.FENCE_STATE_NAME).exists())

    def test_dl19_canonical_preflight_requires_docker_before_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = write_manifest(tmp)
            with self.assertRaises(br.BackupError) as caught:
                br.canonical_preflight(
                    manifest, successful_pg(), ["project"], ["mega2_app"], "postgres",
                    authority_root=tmp,
                )
            self.assertEqual(caught.exception.code, "DOCKER_DRIVER_REQUIRED")
            blocked = write_manifest(tmp, challenge_state="cutover-frozen")
            docker = FakeDocker(tmp)
            pg = successful_pg()
            with self.assertRaises(br.BackupError) as blocked_caught:
                br.canonical_preflight(
                    blocked, pg, ["project"], ["mega2_app"], "postgres",
                    authority_root=tmp,
                )
            self.assertEqual(blocked_caught.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertEqual(docker.calls, [])
            self.assertEqual(pg.queries, [])

    def test_dl19_target_acl_rejects_unexpected_connect_and_missing_control_grant(self):
        pg = successful_pg()
        pg.databases["project"]["acl"].append(
            {"grantee": "other_project_app", "privilege_type": "CONNECT", "is_grantable": False}
        )
        pg.databases["project"]["acl_preimage"].append("other_project_app=c/admin")
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        target = next(check for check in report["checks"] if check["name"] == "target_connect")
        self.assertFalse(report["ok"])
        self.assertFalse(target["ok"])
        self.assertEqual(target["code"], "EXTERNAL_PG_TARGET_CONNECT_INVALID")
        pg = successful_pg()
        pg.databases["project"]["acl"] = []
        report = br.external_pg_preflight(
            pg, ["project"], ["mega2_app"], "postgres", control_roles=["admin", "exporter"]
        )
        target = next(check for check in report["checks"] if check["name"] == "target_connect")
        self.assertFalse(target["ok"])
        self.assertEqual(target["code"], "EXTERNAL_PG_TARGET_CONNECT_INVALID")

    def test_dl19_dormant_unrelated_database_owner_is_sharing(self):
        pg = successful_pg()
        pg.databases["unrelated"]["owner"] = "mega2_app"
        pg.databases["unrelated"]["acl"] = []
        pg.databases["unrelated"]["acl_preimage"] = []
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        shared = next(check for check in report["checks"] if check["name"] == "non_shared_roles")
        self.assertFalse(shared["ok"])
        self.assertEqual(shared["rows"], [{"role": "mega2_app", "member": "unrelated", "kind": "database_owner"}])

    def test_dl19_read_fence_refuses_pending_marker_and_0644(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = br.write_fence_state(tmp, prepared_document())
            os.chmod(path, 0o644)
            with self.assertRaises(br.BackupError) as mode_caught:
                br.read_fence_state(tmp)
            self.assertEqual(mode_caught.exception.code, "FENCE_STATE_CORRUPT")
            os.chmod(path, 0o600)
            marker = Path(tmp) / mf.PENDING_SYNC_NAME
            marker.write_text("pending\n", encoding="utf-8")
            os.chmod(marker, 0o600)
            with self.assertRaises(br.BackupError) as pending_caught:
                br.read_fence_state(tmp)
            self.assertEqual(pending_caught.exception.code, "FENCE_STATE_SYNC_PENDING")

    def test_dl19_prepare_backup_fence_rechecks_authority_under_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            manifest = write_manifest(tmp)
            document = prepared_document()
            with self.assertRaises(br.BackupError) as missing:
                br.prepare_backup_fence(manifest, tmp, document)
            self.assertEqual(missing.exception.code, "DOCKER_DRIVER_REQUIRED")
            self.assertFalse(br.fence_state_path(tmp).exists())
            path = br.prepare_backup_fence(manifest, tmp, document, docker=FakeDocker(tmp))
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(br.read_fence_state(tmp)["tx_id"], "tx-1")
            self.assertTrue((Path(tmp) / ".lock").is_file())
        with tempfile.TemporaryDirectory() as tmp:
            os.chmod(tmp, 0o700)
            blocked = write_manifest(tmp, challenge_state="cutover-frozen")
            with self.assertRaises(br.BackupError) as refused:
                br.prepare_backup_fence(blocked, tmp, prepared_document(), docker=FakeDocker(tmp))
            self.assertEqual(refused.exception.code, "AUTHORITY_STATE_BLOCKED")
            self.assertFalse(br.fence_state_path(tmp).exists())

    def test_dl19_superuser_session_on_unrelated_database_is_excluded(self):
        pg = successful_pg()
        pg.roles["owner_b"]["rolsuper"] = True
        pg.sessions.append({"user": "owner_b", "db": "unrelated"})
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        session = next(check for check in report["checks"] if check["name"] == "role_sessions")
        self.assertTrue(session["ok"])
        self.assertTrue(report["ok"])
        pg.roles["mega2_app"]["rolsuper"] = True
        pg.sessions.append({"user": "mega2_app", "db": "unrelated"})
        report = br.external_pg_preflight(pg, ["project"], ["mega2_app"], "postgres")
        session = next(check for check in report["checks"] if check["name"] == "role_sessions")
        self.assertFalse(session["ok"])
        self.assertEqual(session["code"], "EXTERNAL_PG_ROLE_SESSION_OUTSIDE")



class StopDocker:
    """Mutable Docker double for pre-stop pins and the recorded-CID barrier.

    The signature matches ``manifest.DockerClient.run(self, *args)``.
    """

    def __init__(self, containers, tags=None):
        self.containers = {name: copy.deepcopy(doc) for name, doc in containers.items()}
        self.tags = dict(tags or {})
        self.calls = []
        self.image_lookup_errors = {}
        self.tag_failures = set()
        self.stop_keeps_running = set()
        self.stop_keeps_policy = set()
        self.restart_on_final_inspect = set()
        self.final_inspect_ids = {}
        self.inspect_counts = {}

    def _by_id(self, cid):
        for doc in self.containers.values():
            if str(doc.get("Id") or "") == str(cid):
                return doc
        return None

    def run(self, *argv):
        if len(argv) == 1 and isinstance(argv[0], (list, tuple)):
            raise AssertionError("docker driver must receive separate arguments, not one list")
        argv = [str(part) for part in argv]
        self.calls.append(list(argv))
        if argv[:2] == ["image", "ls"]:
            return 0, "\n".join(sorted(self.tags)) + ("\n" if self.tags else ""), ""
        if argv[:2] == ["image", "inspect"]:
            tag = argv[2]
            if tag in self.image_lookup_errors:
                return 1, "", self.image_lookup_errors[tag]
            if tag in self.tags:
                return 0, json.dumps([{"Id": self.tags[tag]}]), ""
            return 1, "", "Error: No such image: %s" % tag
        if argv[:2] == ["image", "rm"]:
            self.tags.pop(argv[2], None)
            return 0, "", ""
        if argv[0] == "inspect" and len(argv) == 2:
            cid = argv[1]
            self.inspect_counts[cid] = self.inspect_counts.get(cid, 0) + 1
            doc = self._by_id(cid)
            if doc is None:
                return 1, "", "no such container"
            payload = copy.deepcopy(doc)
            if self.inspect_counts[cid] >= 3 and cid in self.restart_on_final_inspect:
                payload["State"]["Running"] = True
                payload["State"]["Status"] = "running"
            if self.inspect_counts[cid] >= 3 and cid in self.final_inspect_ids:
                payload["Id"] = self.final_inspect_ids[cid]
            return 0, json.dumps([payload]), ""
        if argv[0] == "tag":
            if argv[2] in self.tag_failures:
                return 1, "", "tag failed"
            self.tags[argv[2]] = argv[1]
            return 0, "", ""
        if argv[0] == "update":
            doc = self._by_id(argv[-1])
            if doc is None:
                return 1, "", "no such container"
            if doc.get("Id") not in self.stop_keeps_policy and argv[-1] not in self.stop_keeps_policy:
                doc["HostConfig"]["RestartPolicy"]["Name"] = "no"
            return 0, "", ""
        if argv[0] == "stop":
            doc = self._by_id(argv[-1])
            if doc is None:
                return 1, "", "no such container"
            if argv[-1] not in self.stop_keeps_running:
                doc["State"]["Running"] = False
                doc["State"]["Status"] = "exited"
            return 0, "", ""
        return 1, "", "unsupported command: %s" % " ".join(argv)

    def mutations(self):
        return [call for call in self.calls if call[0] in ("tag", "update", "stop")]


class D129FenceAndBarrierTests(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_obj.cleanup)
        self.root = Path(self.tmp_obj.name)
        self.document = prepared_document()
        self.docker = StopDocker({
            "mega2": container_doc("mega2"),
            "rustfs": container_doc("rustfs", image_id="sha256:bbb"),
        })

    def _publish(self):
        return br.write_fence_state_exclusive(self.root, self.document)

    def _pin(self):
        self._publish()
        return br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)

    def test_dl129_exclusive_publication_and_project_scoped_residuals(self):
        path = br.write_fence_state_exclusive(self.root, self.document)
        self.assertTrue(path.is_file())
        with self.assertRaises(br.BackupError) as caught:
            br.write_fence_state_exclusive(self.root, self.document)
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        with self.assertRaises(br.BackupError) as residual:
            br.refuse_residual_backup_artifacts(self.root, docker=self.docker, project="mega2")
        self.assertEqual(residual.exception.code, "RESIDUAL_FENCE_STATE")
        path.unlink()
        os.symlink(self.root / "missing-target", path)
        with self.assertRaises(br.BackupError) as dangling:
            br.write_fence_state_exclusive(self.root, self.document)
        self.assertEqual(dangling.exception.code, "RESIDUAL_FENCE_STATE")
        path.unlink()
        (self.root / "update-fence-state.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(br.BackupError):
            br.refuse_residual_backup_artifacts(self.root, docker=self.docker, project="mega2")
        (self.root / "update-fence-state.json").unlink()
        other = StopDocker({}, tags={"mega2-rollback/beta/mega2:t": "sha256:b"})
        self.assertEqual(br.refuse_residual_backup_artifacts(self.root, docker=other, project="alpha"), {"residual": []})
        mine = StopDocker({}, tags={"mega2-rollback/alpha/mega2:t": "sha256:a"})
        with self.assertRaises(br.BackupError) as scoped:
            br.refuse_residual_backup_artifacts(self.root, docker=mine, project="alpha")
        self.assertEqual(scoped.exception.code, "RESIDUAL_FENCE_STATE")

    def test_dl129_prepare_pre_stop_tags_by_id_then_publishes_compose(self):
        self._publish()
        result = br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        self.assertEqual(sorted(result["tags"]), ["mega2", "rustfs"])
        self.assertEqual(result["tags"]["mega2"], "mega2-rollback/mega2/mega2:tx-1")
        compose = Path(result["rollback_compose"])
        self.assertTrue(compose.is_file())
        self.assertEqual(br.mode_of(compose), 0o600)
        text = compose.read_bytes()
        self.assertIn(b"image: mega2-rollback/mega2/mega2:tx-1", text)
        self.assertIn(b"pull_policy: never", text)
        self.assertNotIn(b":latest", text)
        self.assertFalse([call for call in self.docker.calls if call[0] in ("update", "stop")])
        self.assertTrue(all(call[1].startswith("sha256:") for call in self.docker.calls if call[0] == "tag"))
        compose.write_bytes(b"services: {}\n")
        os.chmod(compose, 0o600)
        with self.assertRaises(br.BackupError) as drift:
            br.write_rollback_compose(self.root, self.document)
        self.assertEqual(drift.exception.code, "FENCE_COMPOSE_DRIFT")

    def test_dl129_planned_tag_mismatch_refuses_before_tagging(self):
        document = copy.deepcopy(self.document)
        document["services"]["mega2"]["rollback_tag"] = "mega2-rollback/other/mega2:tx-1"
        br.write_fence_state_exclusive(self.root, document)
        with self.assertRaises(br.BackupError) as caught:
            br.prepare_pre_stop(self.docker, document, project="mega2", authority_root=self.root)
        self.assertEqual(caught.exception.code, "FENCE_STATE_TX_INVALID")
        self.assertEqual(self.docker.mutations(), [])

    def test_dl129_inconclusive_image_lookup_never_reassigns_a_tag(self):
        self._publish()
        self.docker.tags["mega2-rollback/mega2/mega2:tx-1"] = "sha256:other"
        self.docker.image_lookup_errors["mega2-rollback/mega2/mega2:tx-1"] = "docker context not found"
        with self.assertRaises(br.BackupError) as caught:
            br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_LOOKUP_FAILED")
        self.assertEqual(self.docker.mutations(), [])
        self.assertEqual(self.docker.tags["mega2-rollback/mega2/mega2:tx-1"], "sha256:other")

    def test_dl129_live_container_image_mismatch_stops_all_mutation(self):
        self._publish()
        self.docker.containers["rustfs"]["Image"] = "sha256:other"
        with self.assertRaises(br.BackupError) as caught:
            br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        self.assertEqual(caught.exception.code, "ROLLBACK_IMAGE_MISMATCH")
        self.assertEqual(self.docker.mutations(), [])
        self.assertEqual(self.docker.tags, {})

    def test_dl129_pending_or_public_fence_blocks_the_barrier(self):
        self._pin()
        os.chmod(br.fence_state_path(self.root), 0o644)
        with self.assertRaises(br.BackupError) as caught:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(caught.exception.code, "FENCE_STATE_CORRUPT")
        self.assertEqual([call for call in self.docker.calls if call[0] in ("update", "stop")], [])
        os.chmod(br.fence_state_path(self.root), 0o600)
        br.fence_sync_marker(br.fence_state_path(self.root)).write_text("pending\n", encoding="utf-8")
        with self.assertRaises(br.BackupError) as pending:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(pending.exception.code, "FENCE_STATE_SYNC_PENDING")
        self.assertEqual([call for call in self.docker.calls if call[0] in ("update", "stop")], [])

    def test_dl129_recorded_cid_barrier_and_id_mismatch(self):
        self._pin()
        with self.assertRaises(br.BackupError) as mismatch:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-other", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(mismatch.exception.code, "BACKUP_BARRIER_ID_MISMATCH")
        self.assertEqual([call for call in self.docker.calls if call[0] in ("update", "stop")], [])
        result = br.close_stop_barrier(
            self.docker, ["mega2", "rustfs"],
            recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
            fence_state=self.document, authority_root=self.root,
        )
        self.assertEqual(result["open"], [])
        self.assertTrue(all(result["locked"].values()))
        for name in ("mega2", "rustfs"):
            doc = self.docker.containers[name]
            self.assertFalse(doc["State"]["Running"])
            self.assertEqual(doc["State"]["Status"], "exited")
            self.assertEqual(doc["HostConfig"]["RestartPolicy"]["Name"], "no")
        self.assertTrue(all(call[-1].startswith("cid-") for call in self.docker.calls if call[0] in ("update", "stop")))
        self.assertGreaterEqual(len([call for call in self.docker.calls if call[0] == "inspect"]), 4)

    def test_dl129_prepare_backup_fence_refuses_residual_before_publication(self):
        manifest = write_manifest(self.root)
        (self.root / "update-fence-state.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(br.BackupError) as caught:
            br.prepare_backup_fence(manifest, self.root, self.document, docker=FakeDocker(self.root))
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertFalse(br.fence_state_path(self.root).exists())
        (self.root / "update-fence-state.json").unlink()
        path = br.prepare_backup_fence(manifest, self.root, self.document, docker=FakeDocker(self.root))
        self.assertTrue(path.is_file())
        with self.assertRaises(br.BackupError):
            br.prepare_backup_fence(manifest, self.root, self.document, docker=FakeDocker(self.root))

    def test_dl129_real_docker_client_uses_variadic_arguments(self):
        shim_dir = self.root / "bin"
        shim_dir.mkdir()
        log = self.root / "docker-argv.log"
        shim = shim_dir / "docker"
        shim.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >> '" + str(log) + "'\n"
            "if [ \"$1\" = image ] && [ \"$2\" = ls ]; then exit 0; fi\n"
            "if [ \"$1\" = images ] || [ \"$1\" = ps ] || [ \"$2\" = ls ]; then exit 0; fi\n"
            "if [ \"$1\" = inspect ] && [ \"$4\" = mega2-auth-mega2 ]; then\n"
            "  printf '%s\\n' '[{\"Id\":\"" + ("a" * 64) + "\",\"Config\":{\"Labels\":{"
            "\"com.mega2.deployment_id\":\"dep-0001\","
            "\"com.mega2.authority_root\":\"" + str(self.root) + "\","
            "\"com.mega2.project\":\"mega2\","
            "\"com.mega2.authority_schema\":\"1\"}},"
            "\"State\":{\"Running\":true},"
            "\"Name\":\"/mega2-auth-mega2\",\"HostConfig\":{\"RestartPolicy\":{\"Name\":\"always\"}},\"Mounts\":[{\"Type\":\"volume\",\"Name\":\"mega2-auth-mega2\",\"Destination\":\"/var/run/mega2-authority-pin\",\"RW\":false}]}]'\n"
            "  exit 0\n"
            "fi\n"
            "if [ \"$1\" = volume ] && [ \"$2\" = inspect ]; then\n"
            "  printf '%s\\n' '[{\"Name\":\"mega2-auth-mega2\",\"Labels\":{"
            "\"com.mega2.deployment_id\":\"dep-0001\","
            "\"com.mega2.authority_root\":\"" + str(self.root) + "\","
            "\"com.mega2.project\":\"mega2\","
            "\"com.mega2.authority_schema\":\"1\"}}]'\n"
            "  exit 0\n"
            "fi\n"
            "echo unsupported >&2\n"
            "exit 1\n",
            encoding="utf-8",
        )
        os.chmod(shim, 0o700)
        manifest = write_manifest(self.root)
        FakeDocker(self.root)
        old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(shim_dir) + os.pathsep + old_path
        try:
            path = br.prepare_backup_fence(
                manifest, self.root, self.document, docker=mf.DockerClient(), project="mega2",
            )
        finally:
            os.environ["PATH"] = old_path
        self.assertTrue(path.is_file())
        logged = log.read_text(encoding="utf-8")
        self.assertIn("image ls --format {{.Repository}}:{{.Tag}}", logged)
        self.assertNotIn("['image'", logged)

    def test_dl129_parent_sync_failure_keeps_pending_marker(self):
        def fail_sync(_parent):
            raise OSError("sync failed")
        with self.assertRaises(br.BackupError) as caught:
            br.write_fence_state_exclusive(self.root, self.document, fsync_parent=fail_sync)
        self.assertEqual(caught.exception.code, "FENCE_STATE_SYNC_PENDING")
        self.assertTrue(br.fence_state_path(self.root).is_file())
        self.assertTrue(br.fence_sync_pending(self.root))
        with self.assertRaises(br.BackupError) as pending:
            br.read_fence_state(self.root)
        self.assertEqual(pending.exception.code, "FENCE_STATE_SYNC_PENDING")
        marker = br.fence_sync_marker(br.fence_state_path(self.root))
        br.fence_state_path(self.root).unlink()
        self.assertTrue(marker.exists())
        with self.assertRaises(br.BackupError) as absent:
            br.write_fence_state_exclusive(self.root, self.document)
        self.assertEqual(absent.exception.code, "FENCE_STATE_SYNC_PENDING")

    def test_dl129_image_ls_failure_is_not_a_clean_residual_scan(self):
        class BrokenList(StopDocker):
            def run(self, *argv):
                argv = [str(part) for part in argv]
                if argv[:2] == ["image", "ls"]:
                    return 1, "", "unsupported API version"
                return StopDocker.run(self, *argv)
        with self.assertRaises(br.BackupError) as caught:
            br.refuse_residual_backup_artifacts(self.root, docker=BrokenList({}), project="mega2")
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")

    def test_dl129_barrier_refuses_partial_names_and_missing_rollback_assets(self):
        self._publish()
        with self.assertRaises(br.BackupError) as missing:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(missing.exception.code, "ROLLBACK_NOT_FIXED")
        self.assertEqual([call for call in self.docker.calls if call[0] in ("update", "stop")], [])
        self.assertTrue(self.docker.containers["rustfs"]["State"]["Running"])
        br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        with self.assertRaises(br.BackupError) as partial:
            br.close_stop_barrier(
                self.docker, ["mega2"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(partial.exception.code, "BACKUP_BARRIER_OPEN")
        self.assertTrue(self.docker.containers["rustfs"]["State"]["Running"])
        with self.assertRaises(br.BackupError) as omitted:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
            )
        self.assertEqual(omitted.exception.code, "FENCE_STATE_MISSING")

    def test_dl129_barrier_open_when_container_stays_running_or_restarts(self):
        self._pin()
        self.docker.stop_keeps_running.add("cid-rustfs")
        with self.assertRaises(br.BackupError) as running:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(running.exception.code, "BACKUP_BARRIER_OPEN")
        self.docker.stop_keeps_running.clear()
        self.docker.containers["rustfs"]["State"]["Running"] = True
        self.docker.containers["rustfs"]["State"]["Status"] = "running"
        self.docker.containers["mega2"]["State"]["Running"] = True
        self.docker.containers["mega2"]["State"]["Status"] = "running"
        self.docker.containers["mega2"]["HostConfig"]["RestartPolicy"]["Name"] = "unless-stopped"
        self.docker.containers["rustfs"]["HostConfig"]["RestartPolicy"]["Name"] = "unless-stopped"
        self.docker.stop_keeps_policy.add("cid-mega2")
        with self.assertRaises(br.BackupError) as policy:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(policy.exception.code, "BACKUP_BARRIER_OPEN")
        self.docker.stop_keeps_policy.clear()
        self.docker.inspect_counts.clear()
        self.docker.restart_on_final_inspect.add("cid-mega2")
        with self.assertRaises(br.BackupError) as restarted:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(restarted.exception.code, "BACKUP_BARRIER_OPEN")

    def test_dl129_final_inspect_id_mismatch_is_refused(self):
        self._pin()
        self.docker.final_inspect_ids["cid-mega2"] = "cid-other"
        with self.assertRaises(br.BackupError) as caught:
            br.close_stop_barrier(
                self.docker, ["mega2", "rustfs"],
                recorded_ids={"mega2": "cid-mega2", "rustfs": "cid-rustfs"},
                fence_state=self.document, authority_root=self.root,
            )
        self.assertEqual(caught.exception.code, "BACKUP_BARRIER_ID_MISMATCH")

    def test_dl129_tag_failure_and_occupied_tag_leave_no_partial_pin(self):
        self._publish()
        self.docker.tag_failures.add("mega2-rollback/mega2/rustfs:tx-1")
        with self.assertRaises(br.BackupError) as failed:
            br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        self.assertEqual(failed.exception.code, "ROLLBACK_TAG_FAILED")
        self.assertNotIn("mega2-rollback/mega2/mega2:tx-1", self.docker.tags)
        self.docker.tag_failures.clear()
        self.docker.tags["mega2-rollback/mega2/rustfs:tx-1"] = "sha256:other"
        with self.assertRaises(br.BackupError) as occupied:
            br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        self.assertEqual(occupied.exception.code, "ROLLBACK_TAG_OCCUPIED")
        self.assertNotIn("mega2-rollback/mega2/mega2:tx-1", self.docker.tags)

    def test_dl129_same_transaction_retag_is_accepted(self):
        self._pin()
        again = br.prepare_pre_stop(self.docker, self.document, project="mega2", authority_root=self.root)
        self.assertEqual(again["tags"]["mega2"], "mega2-rollback/mega2/mega2:tx-1")
        self.assertEqual(self.docker.tags["mega2-rollback/mega2/rustfs:tx-1"], "sha256:bbb")

    def test_dl129_rollback_compose_rejects_crlf_and_symlink(self):
        self._pin()
        compose = self.root / "rollback-compose-tx-1.yml"
        raw = compose.read_bytes()
        compose.write_bytes(raw.replace(b"\n", b"\r\n"))
        os.chmod(compose, 0o600)
        with self.assertRaises(br.BackupError) as crlf:
            br.write_rollback_compose(self.root, self.document)
        self.assertEqual(crlf.exception.code, "FENCE_COMPOSE_DRIFT")
        compose.unlink()
        target = self.root / "compose-copy.yml"
        target.write_bytes(raw)
        os.chmod(target, 0o600)
        compose.symlink_to(target)
        with self.assertRaises(br.BackupError) as linked:
            br.write_rollback_compose(self.root, self.document)
        self.assertEqual(linked.exception.code, "FENCE_COMPOSE_DRIFT")

    def test_dl129_link_race_refuses_without_overwrite(self):
        path = br.fence_state_path(self.root)
        original = br.os.link

        def race(src, dst):
            Path(dst).write_text("raced\n", encoding="utf-8")
            return original(src, dst)

        br.os.link = race
        try:
            with self.assertRaises(br.BackupError) as caught:
                br.write_fence_state_exclusive(self.root, self.document)
        finally:
            br.os.link = original
        self.assertEqual(caught.exception.code, "RESIDUAL_FENCE_STATE")
        self.assertEqual(path.read_text(encoding="utf-8"), "raced\n")

    def test_dl129_backup_cli_stays_closed(self):
        self.assertTrue(br.BACKUP_CLI_OPEN)
        stdout = io.StringIO()
        stderr = io.StringIO()
        rc = app.cli_main(["--non-interactive", "backup", "/nonexistent"], stage=129, unlocked=(), environ={}, stdout=stdout, stderr=stderr)
        self.assertEqual(rc, 78)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "BACKUP_NOT_YET_ENABLED")
        self.assertIsNone(br.gate_refusal_code("backup"))


if __name__ == "__main__":
    unittest.main()
